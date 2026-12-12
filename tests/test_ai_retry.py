"""Transient AI failures retry only the current question, never submission."""
import json
import tempfile
import unittest
import threading
from unittest.mock import Mock, patch

import requests

from ai.client import AIClient, AIConfig
from ai.runner import AnswerRunner, report_path
from AIMoocMain.exam_api import ExamError
from tests.test_ai import FakeClock, question


def response(status=200, content=None):
    result = Mock(status_code=status)
    result.json.return_value = {"choices": [{"finish_reason": "stop", "message": {
        "content": content if content is not None else
        '{"answer":"A","confidence":0.95,"explanation":"ok"}'}}]}
    return result


class QuestionRetryTests(unittest.TestCase):
    def test_cancel_preserves_unusable_generated_answer_before_guess(self):
        cancel = threading.Event()
        self.api.paper.return_value['questions'] = [question()]

        def generate(*args, **kwargs):
            cancel.set()
            return response(content='{"answer":null,"explanation":"uncertain"}')

        self.session.post.side_effect = generate
        runner = AnswerRunner(self.api, self.ai, self.temp.name, auto_submit=True,
                              cancel_event=cancel, clock_factory=FakeClock)
        report = runner.run_paper({'id': 'ci', 'courseId': 'c'}, {'id': 'exam'}, 3)
        self.assertEqual(report['status'], 'paused')
        self.assertEqual(report['answers'][0]['explanation'], 'uncertain')
        self.assertEqual(self.session.post.call_count, 1)
        self.api.submit.assert_not_called()

    def test_cancel_during_ai_failure_saves_paused_report(self):
        cancel = threading.Event()

        def fail(*args, **kwargs):
            cancel.set()
            return response(status=401)

        self.session.post.side_effect = fail
        runner = AnswerRunner(self.api, self.ai, self.temp.name, auto_submit=True,
                              cancel_event=cancel, clock_factory=FakeClock)
        report = runner.run_paper({'id': 'ci', 'courseId': 'c'}, {'id': 'exam'}, 3)
        self.assertEqual(report['status'], 'paused')
        self.assertTrue(report['stop_queue'])
        self.api.submit.assert_not_called()

    def test_cancel_during_manual_answer_or_confirmation_stops_queue(self):
        for boundary in ('manual', 'confirmation'):
            with self.subTest(boundary=boundary):
                cancel = threading.Event()
                self.api.paper.return_value['questions'] = [question()]
                self.session.post.return_value = response(content='broken')

                def manual(question, reason):
                    if boundary == 'manual':
                        cancel.set()
                    return 'A'

                def confirm(*args):
                    cancel.set()
                    return False

                confirmation = Mock(side_effect=confirm)
                runner = AnswerRunner(self.api, self.ai, self.temp.name, auto_submit=True,
                    cancel_event=cancel, clock_factory=FakeClock, manual_answer=manual,
                    confirm_submit=confirmation)
                report = runner.run_paper({'id': 'ci', 'courseId': 'c'}, {'id': boundary}, 3)
                self.assertEqual(report['status'], 'paused')
                self.assertTrue(report['stop_queue'])
                self.assertEqual(report['answers'][0]['source'], 'manual')
                self.assertEqual(confirmation.call_count, int(boundary == 'confirmation'))
        self.api.submit.assert_not_called()

    def test_cancel_before_start_saves_paused_report_without_opening_paper(self):
        cancel = threading.Event()
        cancel.set()
        runner = AnswerRunner(self.api, self.ai, self.temp.name, cancel_event=cancel, clock_factory=FakeClock)
        report = runner.run_paper({'id': 'ci', 'courseId': 'c'}, {'id': 'exam'}, 3)
        self.assertEqual(report['status'], 'paused')
        self.assertTrue(report['stop_queue'])
        self.assertEqual(report['message'], '已停止，答案已保存到本地，未向平台提交')
        self.api.paper.assert_not_called()
        self.api.submit.assert_not_called()

    def test_cancel_before_checkpoint_preserves_submitted_report(self):
        course, item = {'id': 'ci', 'courseId': 'c'}, {'id': 'exam'}
        path = report_path(self.temp.name, self.api.user_id, course, 'exam')
        previous = {'status': 'submitted', 'task_id': 'old', 'answers': [{'answer': 'A'}]}
        path.parent.mkdir(parents=True, exist_ok=True)
        for boundary in ('records', 'paper'):
            with self.subTest(boundary=boundary):
                path.write_text(json.dumps(previous), encoding='utf-8')
                cancel = threading.Event()
                method = getattr(self.api, boundary)
                result = method.return_value
                method.side_effect = lambda *args: (cancel.set(), result)[1]
                runner = AnswerRunner(self.api, self.ai, self.temp.name, cancel_event=cancel,
                                      clock_factory=FakeClock)
                report = runner.run_paper(course, item, 3)
                self.assertEqual(report['status'], 'paused')
                self.assertTrue(report['stop_queue'])
                self.assertEqual(json.loads(path.read_text(encoding='utf-8')), previous)
                method.side_effect = None
        self.api.submit.assert_not_called()

    def test_cancel_after_answer_or_at_final_submit_boundary_preserves_answers(self):
        for boundary in ('answer', 'submit'):
            with self.subTest(boundary=boundary):
                cancel = threading.Event()
                self.api.paper.return_value['questions'] = [question()]
                self.session.post.side_effect = lambda *args, **kwargs: (cancel.set() if boundary == 'answer' else None, response())[1]

                def progress(event):
                    if boundary == 'submit' and event.name == '正在交卷':
                        cancel.set()

                runner = AnswerRunner(self.api, self.ai, self.temp.name, auto_submit=True,
                    cancel_event=cancel, on_progress=progress, clock_factory=FakeClock)
                course, item = {'id': 'ci', 'courseId': 'c'}, {'id': boundary}
                report = runner.run_paper(course, item, 3)
                self.assertEqual(report['status'], 'paused')
                self.assertEqual(len(report['answers']), 1)
                self.assertIn('record', report['answers'][0])
                self.assertTrue(report['stop_queue'])
                saved = json.loads(report_path(self.temp.name, self.api.user_id, course, boundary).read_text())
                self.assertEqual(saved, report)
        self.api.submit.assert_not_called()

    def test_retry_wait_cancellation_and_missing_lock_cleanup(self):
        cancel = threading.Event()
        self.session.post.side_effect = [response(content='broken'), response()]
        self.sleep.side_effect = lambda delay: cancel.set()
        course, item = {'id': 'ci', 'courseId': 'c'}, {'id': 'exam'}
        path = report_path(self.temp.name, self.api.user_id, course, 'exam')

        def remove_lock(event):
            if event.name == '准备试卷：exam':
                return
            if event.kind == 'questions' and path.with_suffix('.lock').exists():
                path.with_suffix('.lock').unlink()

        runner = AnswerRunner(self.api, self.ai, self.temp.name, auto_submit=True,
            cancel_event=cancel, on_progress=remove_lock, clock_factory=FakeClock)
        self.assertEqual(runner.run_paper(course, item, 3)['status'], 'paused')
        self.assertEqual(self.session.post.call_count, 1)
        self.assertFalse(path.with_suffix('.lock').exists())
        self.api.submit.assert_not_called()

    def test_parallel_cancel_preserves_all_inflight_generated_answers(self):
        self.api.paper.return_value['questions'] = [question(qid=str(index)) for index in range(3)]

        for value in ('A', None):
            with self.subTest(answer=value):
                cancel = threading.Event()
                barrier = threading.Barrier(2)

                def answer(client, question):
                    barrier.wait(timeout=1)
                    cancel.set()
                    return {'answer': value}

                with patch.object(AIClient, 'answer', answer):
                    runner = AnswerRunner(self.api, self.ai, self.temp.name, auto_submit=True, max_workers=2,
                                          cancel_event=cancel, clock_factory=FakeClock)
                    report = runner.run_paper({'id': 'ci', 'courseId': 'c'}, {'id': str(value)}, 3)
                self.assertEqual(report['status'], 'paused')
                self.assertEqual(len(report['answers']), 2)
                self.assertTrue(all(row['answer'] == value for row in report['answers']))
                self.assertTrue(all(('record' in row) == (value is not None) for row in report['answers']))
        self.api.submit.assert_not_called()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.api = Mock(user_id="user")
        self.api.records.return_value = []
        self.api.verify_submitted.return_value = True
        self.api.paper.return_value = {"questions": [dict(question(qid=str(i)), title=f"题{i}")
                                                     for i in range(3)],
                                       "taskExamRecord": {"id": "task", "status": 0}}
        self.session = Mock()
        self.ai = AIClient(AIConfig("https://example.org/v1", "model", "secret"), self.session)
        self.output = Mock()
        sleep_patch = patch("ai.runner.time.sleep")
        self.sleep = sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def run_paper(self, clock_factory=FakeClock):
        runner = AnswerRunner(self.api, self.ai, self.temp.name, auto_submit=True,
                              output=self.output, clock_factory=clock_factory)
        return runner.run_paper({"id": "ci", "courseId": "c"}, {"id": "exam"}, 3)

    def test_malformed_answer_retries_only_failed_question_and_submits_once(self):
        self.session.post.side_effect = [response(), response(content="broken"), response(), response()]
        report = self.run_paper()
        self.assertEqual(report["status"], "submitted")
        titles = [json.loads(call.kwargs["json"]["messages"][1]["content"])["title"]
                  for call in self.session.post.call_args_list]
        self.assertEqual(titles, ["题0", "题1", "题1", "题2"])
        self.assertEqual(len(report["answers"]), 3)
        self.api.submit.assert_called_once()
        self.assertEqual(len(self.api.submit.call_args.args[0]["taskExamProblemRecordList"]), 3)
        self.assertTrue(any("重试 1/2" in call.args[0] for call in self.output.call_args_list))

    def test_transient_http_and_network_failures_recover(self):
        self.api.paper.return_value["questions"] = [question()]
        for index, failure in enumerate((requests.Timeout("secret"), requests.ConnectionError("secret"),
                        requests.exceptions.ChunkedEncodingError("secret"),
                        response(408), response(429), response(500), response(502), response(503), response(504))):
            with self.subTest(failure=failure):
                self.session.post.reset_mock(side_effect=True)
                self.session.post.side_effect = [failure, response()]
                # Each transport case uses its own paper, without cached answers.
                runner = AnswerRunner(self.api, self.ai, self.temp.name, output=self.output,
                                      clock_factory=FakeClock)
                report = runner.run_paper({"id": "ci", "courseId": "c"}, {"id": f"exam-{index}"}, 3)
                self.assertEqual(report["status"], "preview")
                self.assertEqual(self.session.post.call_count, 2)
                self.assertNotIn("secret", str(self.output.call_args_list))

    def test_persistent_network_failure_stops_after_two_retries(self):
        self.session.post.side_effect = requests.Timeout("secret")
        report = self.run_paper()
        self.assertEqual(report["status"], "ai_error")
        self.assertEqual(self.session.post.call_count, 3)
        self.assertEqual(sum(call.args[0] for call in self.sleep.call_args_list), 3)
        self.assertEqual(len(report["answers"]), 1)
        self.api.submit.assert_not_called()

    def test_persistent_format_failure_keeps_other_answers_and_does_not_submit(self):
        self.session.post.side_effect = [response(content="broken") for _ in range(3)] + [response(), response()]
        report = self.run_paper()
        self.assertEqual(report["status"], "needs_review")
        self.assertEqual(self.session.post.call_count, 5)
        self.assertEqual(len(report["answers"]), 3)
        self.assertIn("重试 2 次", report["answers"][0]["error"])
        self.assertTrue(all("record" in row for row in report["answers"][1:]))
        self.api.submit.assert_not_called()

    def test_configuration_errors_are_not_retried(self):
        for status in (400, 401, 403, 404):
            with self.subTest(status=status):
                self.session.post.reset_mock()
                self.session.post.return_value = response(status)
                self.assertEqual(self.run_paper()["status"], "ai_error")
                self.assertEqual(self.session.post.call_count, 1)
        self.sleep.assert_not_called()
        self.api.submit.assert_not_called()

    def test_low_confidence_answer_is_accepted_without_rerolling(self):
        self.api.paper.return_value["questions"] = [question()]
        self.session.post.return_value = response(content='{"answer":"A","confidence":0.2,"explanation":"uncertain"}')
        self.assertEqual(self.run_paper()["status"], "submitted")
        self.assertEqual(self.session.post.call_count, 1)
        self.sleep.assert_not_called()
        self.api.submit.assert_called_once()

    def test_expired_attempt_stops_before_retry(self):
        self.api.paper.return_value["questions"] = [question()]
        clock = Mock(elapsed=12)
        clock.start.return_value = clock
        self.session.post.side_effect = [response(content="broken"), response()]
        def expire(_):
            clock.check.side_effect = ExamError("时间已用尽")
        self.sleep.side_effect = expire
        self.assertEqual(self.run_paper(lambda *args: clock)["status"], "error")
        self.assertEqual(self.session.post.call_count, 1)
        self.api.submit.assert_not_called()

    def test_serial_retry_respects_provider_retry_after(self):
        self.api.paper.return_value['questions'] = [question()]
        limited = response(429)
        limited.headers = {'Retry-After': '5'}
        self.session.post.side_effect = [limited, response()]
        self.assertEqual(self.run_paper()['status'], 'submitted')
        self.assertEqual(sum(call.args[0] for call in self.sleep.call_args_list), 5)

    def test_exhausted_cooldown_reaches_the_next_question_without_replaying_the_failed_one(self):
        self.api.paper.return_value['questions'] = [question(qid='first'), question(qid='next')]
        now, started = [100.0], []
        replies = []
        for delay in ('1', '2', '300'):
            limited = response(429)
            limited.headers = {'Retry-After': delay}
            replies.append(limited)
        replies.append(response())
        def request(*args, **kwargs):
            started.append(now[0])
            return replies.pop(0)
        self.session.post.side_effect = request
        self.sleep.side_effect = lambda delay: now.__setitem__(0, now[0] + delay)
        with patch('ai.runner.time.monotonic', side_effect=lambda: now[0]):
            runner = AnswerRunner(self.api, self.ai, self.temp.name, clock_factory=FakeClock)
            report = runner.run_paper({'id': 'ci', 'courseId': 'c'}, {'id': 'exam'}, 3)
        self.assertEqual(report['status'], 'ai_error')
        self.assertEqual(started, [100, 101, 103])
        self.assertEqual(runner.service_cooldown_until, 403)
        self.api.submit.assert_not_called()

    def test_long_retry_and_carried_cooldown_notice_deadline_promptly(self):
        for carried in (False, True):
            with self.subTest(carried=carried):
                now = [0.0]
                class Clock(FakeClock):
                    def check(self):
                        if now[0] >= 10:
                            raise ExamError('时间已用尽')
                limited = response(429)
                limited.headers = {'Retry-After': '300'}
                self.session.post.reset_mock(side_effect=True)
                self.session.post.return_value = limited
                self.sleep.side_effect = lambda delay: now.__setitem__(0, now[0] + delay)
                runner = AnswerRunner(self.api, self.ai, self.temp.name)
                if carried:
                    runner.service_cooldown_until = 300
                with patch('ai.runner.time.monotonic', side_effect=lambda: now[0]):
                    with self.assertRaises(ExamError):
                        runner.answer_question({'title': 'test'}, Clock())
                self.assertLessEqual(now[0], 10.25)
                self.assertEqual(runner.service_cooldown_until, 300)
                self.assertEqual(self.session.post.call_count, 0 if carried else 1)


if __name__ == "__main__":
    unittest.main()
