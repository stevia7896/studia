import threading
import unittest
from unittest.mock import Mock, patch

from ai.client import AIError, AIResponseError, AIServiceError, AITransientServiceError
from ChaoxingMain.api import ChaoxingError, WorkUnavailable
from ChaoxingMain.decode import decode_questions_info
from ChaoxingMain.exercise import (
    ChaoxingExerciseRunner,
    encode_answer,
    model_question,
    prompt_title,
    unsupported_reason,
)


def question_block(question_id, type_code, title, options=()):
    items = "".join('<li aria-label="%s"></li>' % text for text in options)
    return ('<div class="singleQuesId" data="%s"><div class="TiMu" data="%s">'
            '<input type="hidden" name="answer%s" value="">'
            '<div class="Zy_TItle"><span>%s</span></div>%s</div></div>'
            % (question_id, type_code, question_id, title, "<ul>%s</ul>" % items if items else ""))


def work_page(*blocks):
    return ('<form id="form1">'
            '<input type="hidden" name="courseId" value="111">'
            '<input type="hidden" name="workId" value="abc">'
            + "".join(blocks) + '</form>')


SINGLE = question_block("q1", "0", "1+1=?", ["A. 1", "B. 2"])
MULTIPLE = question_block("q2", "1", "哪些是偶数？", ["A. 1", "B. 2", "C. 4"])
JUDGEMENT = question_block("q3", "3", "地球是圆的")
COMPLETION = question_block("q4", "2", "中国的首都是____")
SHORTANSWER = question_block("q5", "4", "谈谈你的理解")
UNKNOWN = question_block("q6", "9", "新题型")

ANSWERS = {
    "1+1=?": "B",
    "哪些是偶数？": ["C", "B"],
    "地球是圆的": True,
    "中国的首都是____": ["北京"],
    "谈谈你的理解": "略",
}


class FakeClient:
    def __init__(self, page="", error=None, confirmation=None):
        self.page = page
        self.error = error
        self.confirmation = confirmation
        self.work_calls = []
        self.payloads = []

    def work_page(self, course, job, job_info):
        self.work_calls.append((course, job, job_info))
        if isinstance(self.error, Exception):
            raise self.error
        return self.page

    def submit_work(self, payload):
        self.payloads.append(payload)
        if isinstance(self.confirmation, Exception):
            raise self.confirmation
        return self.confirmation if self.confirmation is not None else {"status": True, "msg": "成功"}


class FakeAI:
    def __init__(self, answers=None, error=None):
        self.answers = answers if answers is not None else dict(ANSWERS)
        self.error = error
        self.asked = []

    def answer(self, question):
        self.asked.append(question)
        if self.error is not None:
            raise self.error
        value = self.answers[question["title"]]
        if isinstance(value, Exception):
            raise value
        return {"answer": value, "explanation": ""}


COURSE = {"title": "高等数学", "courseId": "111", "clazzId": "222", "cpi": "333"}
POINT = {"id": "123", "title": "1.1 函数"}
JOB = {"type": "workid", "jobid": "work-abc", "name": "1.1 章节测验", "enc": "e"}
JOB_INFO = {"knowledgeid": "123", "ktoken": "kt", "cpi": "333"}


def runner(client, ai, **kwargs):
    return ChaoxingExerciseRunner(client, ai, sleep=lambda _: None, **kwargs)


class AnswerEncodingTest(unittest.TestCase):
    def test_contiguous_multiple_choice_letters_are_validated_individually(self):
        question = self.question("1", ["A. 甲", "B. 乙", "C. 丙"], "multiple")
        for answer, expected in (("AC", "AC"), ("abc", "ABC"), (" ca ", "AC")):
            self.assertEqual(encode_answer(question, answer), expected)
        for answer in ("AA", "AD", ""):
            with self.assertRaises(ValueError):
                encode_answer(question, answer)

    def question(self, type_code, options, kind):
        # 复用解码器，避免手写选项结构；页面只需要一道题。
        from ChaoxingMain.decode import decode_questions_info
        page = work_page(question_block("q1", type_code, "题", options))
        question = decode_questions_info(page)["questions"][0]
        self.assertEqual(question["type"], kind)
        return question

    def test_single_returns_option_letter(self):
        question = self.question("0", ["A. 甲", "B. 乙"], "single")
        self.assertEqual(encode_answer(question, "b"), "B")

    def test_multiple_is_sorted_and_deduplicated(self):
        question = self.question("1", ["A. 甲", "B. 乙", "C. 丙"], "multiple")
        self.assertEqual(encode_answer(question, ["C", "A"]), "AC")
        with self.assertRaises(ValueError):
            encode_answer(question, ["A", "A"])

    def test_multiple_accepts_comma_separated_text(self):
        question = self.question("1", ["A. 甲", "B. 乙"], "multiple")
        self.assertEqual(encode_answer(question, "B, A"), "AB")

    def test_judgement_accepts_bool_and_words(self):
        question = self.question("3", [], "judgement")
        self.assertEqual(encode_answer(question, True), "true")
        self.assertEqual(encode_answer(question, False), "false")
        self.assertEqual(encode_answer(question, "正确"), "true")
        self.assertEqual(encode_answer(question, "错误"), "false")
        with self.assertRaises(ValueError):
            encode_answer(question, "也许")

    def test_completion_joins_blanks(self):
        question = self.question("2", [], "completion")
        self.assertEqual(encode_answer(question, ["北京"]), "北京")
        self.assertEqual(encode_answer(question, ["甲", "乙"]), "甲乙")
        with self.assertRaises(ValueError):
            encode_answer(question, ["北京", ""])

    def test_shortanswer_is_stripped(self):
        question = self.question("4", [], "shortanswer")
        self.assertEqual(encode_answer(question, " 答案 "), "答案")
        with self.assertRaises(ValueError):
            encode_answer(question, "   ")

    def test_unknown_option_rejected(self):
        question = self.question("0", ["A. 甲", "B. 乙"], "single")
        with self.assertRaises(ValueError):
            encode_answer(question, "D")

    def test_prompt_title_strips_number_and_score(self):
        self.assertEqual(prompt_title("1.（2.0分）1+1=?"), "1+1=?")
        self.assertEqual(prompt_title("1. 1+1=?（2.0分）"), "1+1=?")


class UnsupportedTest(unittest.TestCase):
    def test_unknown_type(self):
        from ChaoxingMain.decode import decode_questions_info
        question = decode_questions_info(work_page(UNKNOWN))["questions"][0]
        self.assertIn("暂不支持题型", unsupported_reason(question))

    def test_audio_still_needs_human(self):
        from ChaoxingMain.decode import decode_questions_info
        page = work_page(question_block("q1", "0", "听音<audio src='https://x/1.mp3'></audio>", ["A. 甲", "B. 乙"]))
        question = decode_questions_info(page)["questions"][0]
        self.assertIn("音视频", unsupported_reason(question))

    def test_supported_question(self):
        from ChaoxingMain.decode import decode_questions_info
        question = decode_questions_info(work_page(SINGLE))["questions"][0]
        self.assertEqual(unsupported_reason(question), "")


class RunnerTest(unittest.TestCase):
    def test_parallel_homework_uses_bounded_workers_and_one_platform_write(self):
        barrier = threading.Barrier(2)

        class ConcurrentAI(FakeAI):
            def answer(self, question):
                barrier.wait(timeout=1)
                return super().answer(question)

        client, ai = FakeClient(work_page(SINGLE, MULTIPLE)), ConcurrentAI()
        result = runner(client, ai, auto_submit=True, max_workers=2).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result['status'], 'submitted')
        self.assertEqual(len(ai.asked), 2)
        self.assertEqual(len(client.payloads), 1)

    def test_parallel_service_failure_or_cancel_stops_dispatch_and_submission(self):
        for fatal in (True, False):
            cancel = threading.Event()
            barrier = threading.Barrier(2)

            class StoppingAI(FakeAI):
                def answer(self, question):
                    self.asked.append(question)
                    barrier.wait(timeout=1)
                    if fatal:
                        raise AIServiceError('down')
                    cancel.set()
                    return {'answer': 'B'}

            client, ai = FakeClient(work_page(SINGLE, MULTIPLE, JUDGEMENT)), StoppingAI()
            work = runner(client, ai, auto_submit=True, max_workers=2, cancel_event=cancel)
            if fatal:
                with self.assertRaises(AIServiceError):
                    work.run(COURSE, POINT, JOB, JOB_INFO)
            else:
                self.assertEqual(work.run(COURSE, POINT, JOB, JOB_INFO)['status'], 'cancelled')
            self.assertEqual(len(ai.asked), 2)
            self.assertEqual(client.payloads, [])

    def test_parallel_real_ai_owns_and_closes_per_worker_sessions(self):
        from ai.client import AIClient, AIConfig
        ai = AIClient(AIConfig('https://example.org/v1', 'model', 'key'))
        self.addCleanup(ai.session.close)
        barrier = threading.Barrier(2)
        clients = []

        def initialize(worker, config):
            worker.config = config
            worker.session = Mock()
            clients.append(worker)

        def answer(worker, question):
            barrier.wait(timeout=1)
            return {'answer': ANSWERS[question['title']]}

        client = FakeClient(work_page(SINGLE, MULTIPLE))
        with patch.object(AIClient, '__init__', initialize), patch.object(AIClient, 'answer', answer):
            result = runner(client, ai, max_workers=2).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result['status'], 'saved')
        self.assertEqual(len(clients), 2)
        for worker in clients:
            worker.session.close.assert_called_once()

    def test_blank_count_is_forwarded_only_when_present(self):
        question = decode_questions_info(work_page(COMPLETION))["questions"][0]
        self.assertNotIn("blank_count", model_question(question))
        question["blank_count"] = 2
        self.assertEqual(model_question(question)["blank_count"], 2)

    def test_retryable_ai_errors_retry_only_ai_and_preserve_backoff(self):
        for error_type in (AIResponseError, AITransientServiceError):
            with self.subTest(error_type=error_type):
                client, ai, sleep = FakeClient(work_page(SINGLE)), Mock(), Mock()
                error = error_type("稍后重试")
                error.retry_after = 1.5
                ai.answer.side_effect = [error, error, {"answer": "B"}]
                result = ChaoxingExerciseRunner(client, ai, auto_submit=True, sleep=sleep).run(COURSE, POINT, JOB, JOB_INFO)
                self.assertEqual(result["status"], "submitted")
                self.assertEqual(ai.answer.call_count, 3)
                self.assertEqual(sum(call.args[0] for call in sleep.call_args_list), 3.5)
                self.assertTrue(all(call.args[0] <= 0.25 for call in sleep.call_args_list))
                self.assertEqual(len(client.payloads), 1)

    def test_retry_exhaustion_keeps_question_errors_and_raises_service_errors(self):
        for error, attempts in ((AIError("单题错误"), 1), (AIResponseError("格式错误"), 3),
                                (AIServiceError("认证失败"), 1), (AITransientServiceError("暂时不可用"), 3)):
            with self.subTest(error=type(error)):
                client, ai = FakeClient(work_page(SINGLE)), Mock()
                ai.answer.side_effect = error
                task = runner(client, ai)
                if isinstance(error, AIServiceError):
                    with self.assertRaises(type(error)):
                        task.run(COURSE, POINT, JOB, JOB_INFO)
                else:
                    result = task.run(COURSE, POINT, JOB, JOB_INFO)
                    self.assertEqual(result["status"], "error")
                self.assertEqual(ai.answer.call_count, attempts)
                self.assertEqual(client.payloads, [])

    def test_retry_after_is_capped(self):
        ai, sleep = Mock(), Mock()
        error = AITransientServiceError("限流")
        error.retry_after = 999
        ai.answer.side_effect = [error, {"answer": "B"}]
        result = ChaoxingExerciseRunner(FakeClient(work_page(SINGLE)), ai, sleep=sleep).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "saved")
        self.assertEqual(sum(call.args[0] for call in sleep.call_args_list), 300)

    def test_cancellation_and_deadline_interrupt_retry_waits(self):
        questions = decode_questions_info(work_page(SINGLE))["questions"]
        for expired in (False, True):
            with self.subTest(expired=expired):
                client, ai = FakeClient(), Mock()
                ai.answer.side_effect = AITransientServiceError("暂时不可用")
                task = runner(client, ai)
                task.sleep = Mock(side_effect=lambda _: task.cancel_event.set())
                def check():
                    if expired and task.cancel_event.is_set():
                        raise WorkUnavailable("剩余时间已用完")

                checked = Mock(side_effect=check)
                if expired:
                    with self.assertRaisesRegex(WorkUnavailable, "剩余时间"):
                        task._answer_all("测试", questions, check=checked)
                else:
                    self.assertEqual(task._answer_all("测试", questions, check=checked), ({}, {}))
                ai.answer.assert_called_once()
                task.sleep.assert_called_once_with(0.25)
                self.assertGreater(checked.call_count, 2)
                self.assertEqual(client.payloads, [])

    def test_cancellation_during_ai_prevents_encoding_and_saving(self):
        for guess in (False, True):
            with self.subTest(guess=guess):
                client, ai = FakeClient(work_page(SINGLE)), Mock()
                task = runner(client, ai)

                def answer(*args, **kwargs):
                    if guess and not kwargs.get("guess"):
                        return {"answer": None}
                    task.cancel_event.set()
                    return {"answer": "B"}

                ai.answer.side_effect = answer
                with patch("ChaoxingMain.exercise.encode_answer", wraps=encode_answer) as encode:
                    result = task.run(COURSE, POINT, JOB, JOB_INFO)
                self.assertEqual(result["status"], "cancelled")
                self.assertEqual(encode.call_count, int(guess))
                self.assertEqual(client.payloads, [])

    def test_guess_call_can_retry_a_transient_service_error(self):
        client, ai = FakeClient(work_page(SINGLE)), Mock()
        ai.answer.side_effect = [{"answer": None}, AITransientServiceError("稍后"), {"answer": "B"}]
        result = runner(client, ai).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "saved")
        self.assertEqual([call.kwargs.get("guess", False) for call in ai.answer.call_args_list], [False, True, True])

    def test_submits_answered_paper(self):
        client, ai = FakeClient(work_page(SINGLE, MULTIPLE, JUDGEMENT, COMPLETION, SHORTANSWER)), FakeAI()
        result = runner(client, ai, auto_submit=True).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "submitted")
        payload = client.payloads[0]
        self.assertEqual(payload["pyFlag"], "")
        self.assertEqual(payload["answerq1"], "B")
        self.assertEqual(payload["answerq2"], "BC")
        self.assertEqual(payload["answerq3"], "true")
        self.assertEqual(payload["answerq4"], "北京")
        self.assertEqual(payload["answerq5"], "略")
        self.assertEqual(payload["answertypeq1"], "0")
        self.assertEqual(payload["answertypeq5"], "4")
        self.assertEqual(payload["answerwqbid"], "q1,q2,q3,q4,q5,")
        self.assertEqual(payload["courseId"], "111")

    def test_title_scaffolding_is_removed_before_asking_ai(self):
        page = work_page(question_block("q1", "0", "1.（2.0分）1+1=?", ["A. 1", "B. 2"]))
        ai = FakeAI({"1+1=?": "B"})
        runner(FakeClient(page), ai, auto_submit=True).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(ai.asked[0]["title"], "1+1=?")
        self.assertEqual(ai.asked[0]["options"], [{"label": "A", "text": "1"}, {"label": "B", "text": "2"}])

    def test_saves_when_coverage_below_threshold(self):
        page = work_page(SINGLE, MULTIPLE, SHORTANSWER)
        ai = FakeAI({"1+1=?": "B", "哪些是偶数？": AIResponseError("格式错误"), "谈谈你的理解": "略"})
        client = FakeClient(page)
        result = runner(client, ai, auto_submit=True).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "saved")
        self.assertIn("覆盖率 67%", result["message"])
        self.assertEqual(client.payloads[0]["pyFlag"], "1")
        self.assertEqual(client.payloads[0]["answerq2"], "")

    def test_submits_at_coverage_threshold(self):
        page = work_page(SINGLE, MULTIPLE, JUDGEMENT, COMPLETION, SHORTANSWER)
        answers = dict(ANSWERS, **{"谈谈你的理解": AIResponseError("超时")})
        client = FakeClient(page)
        result = runner(client, FakeAI(answers), auto_submit=True, cover_rate=0.8).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(client.payloads[0]["pyFlag"], "")
        self.assertEqual(client.payloads[0]["answerq5"], "")

    def test_unusable_answer_is_asked_again_for_a_best_guess(self):
        class GuessingAI(FakeAI):
            def answer(self, question, guess=False):
                self.asked.append(guess)
                return {"answer": "B" if guess else None, "explanation": ""}

        client, ai = FakeClient(work_page(SINGLE)), GuessingAI()
        result = runner(client, ai, auto_submit=True).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(ai.asked, [False, True])
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(client.payloads[0]["answerq1"], "B")

    def test_saves_only_when_auto_submit_off(self):
        client = FakeClient(work_page(SINGLE))
        result = runner(client, FakeAI({"1+1=?": "B"}), auto_submit=False).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "saved")
        self.assertIn("未交卷", result["message"])
        self.assertEqual(client.payloads[0]["pyFlag"], "1")

    def test_unsupported_question_is_not_asked(self):
        client, ai = FakeClient(work_page(SINGLE, UNKNOWN)), FakeAI()
        result = runner(client, ai, auto_submit=True).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(len(ai.asked), 1)
        self.assertEqual(result["status"], "saved")
        self.assertIn("1 题未作答（暂不支持题型 9）", result["message"])
        self.assertEqual(client.payloads[0]["answerq6"], "")

    def test_text_subtypes_are_answered_as_short_answers(self):
        page = work_page(question_block("n", "5", "名词：熵", ()), question_block("c", "7", "算 2+2", ()))
        client, ai = FakeClient(page), FakeAI({"名词：熵": "无序度的量度", "算 2+2": "4"})
        result = runner(client, ai, auto_submit=True).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "submitted")
        self.assertEqual([q["type"] for q in ai.asked], ["问答题（名词解释）", "问答题（计算题）"])
        self.assertEqual((client.payloads[0]["answern"], client.payloads[0]["answerc"]), ("无序度的量度", "4"))

    def test_platform_rejection_is_error(self):
        client = FakeClient(work_page(SINGLE), confirmation={"status": False, "msg": "作业已提交"})
        result = runner(client, FakeAI(), auto_submit=True).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "error")
        self.assertIn("作业已提交", result["message"])

    def test_http_failure_while_submitting_is_unknown(self):
        client = FakeClient(work_page(SINGLE), confirmation=ChaoxingError("连接中断"))
        result = runner(client, FakeAI(), auto_submit=True).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "submission_unknown")
        self.assertIn("交卷结果未知", result["message"])

    def test_unavailable_work_is_skipped(self):
        client = FakeClient(error=WorkUnavailable("教师未创建完成该测验"))
        result = runner(client, FakeAI()).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "skipped")
        self.assertIn("未创建完成", result["message"])
        self.assertEqual(client.payloads, [])

    def test_encrypted_font_fails_closed(self):
        page = work_page(SINGLE).replace(
            "<form", "<style id=\"cxSecretStyle\">@font-face{src:url('data:application/font-ttf;"
                      "charset=utf-8;base64,bm90LWEtZm9udA==')}</style><form")
        ai = FakeAI()
        result = runner(FakeClient(page), ai, auto_submit=True).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "error")
        self.assertIn("字体", result["message"])
        self.assertEqual(ai.asked, [])

    def test_page_without_questions(self):
        result = runner(FakeClient(work_page()), FakeAI()).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "error")
        self.assertIn("没有读到题目", result["message"])

    def test_no_answers_is_error_and_not_submitted(self):
        client = FakeClient(work_page(UNKNOWN))
        result = runner(client, FakeAI()).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "error")
        self.assertIn("没有生成任何答案", result["message"])
        self.assertEqual(client.payloads, [])

    def test_ai_service_failure_stops_the_run(self):
        client = FakeClient(work_page(SINGLE))
        ai = FakeAI(error=AIServiceError("AI 服务不可用"))
        with self.assertRaises(AIServiceError):
            runner(client, ai, auto_submit=True).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(client.payloads, [])

    def test_cancel_before_answering_submits_nothing(self):
        cancel = threading.Event()
        cancel.set()
        client = FakeClient(work_page(SINGLE))
        result = runner(client, FakeAI(), cancel_event=cancel).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(client.payloads, [])


class ExistingAnswersTest(unittest.TestCase):
    def block(self, qid, kind, control):
        block = question_block(qid, kind, "人工题", ["A. 甲", "B. 乙", "C. 丙"])
        return block.replace('<input type="hidden" name="answer%s" value="">' % qid, control)

    def test_saved_manual_answers_survive_partial_ai_failure_for_every_supported_widget(self):
        page = work_page(
            self.block("s", "0", '<input type="hidden" name="answers" value="B">'),
            self.block("m", "1", '<input type="checkbox" name="answerm" value="A">'
                       '<input type="checkbox" name="answerm" value="C" checked>'
                       '<input type="checkbox" name="answerm" value="B" checked>'),
            self.block("j", "3", '<input type="radio" name="answerj" value="true">'
                       '<input type="radio" name="answerj" value="false" checked>'),
            self.block("f", "2", '<input name="answerf" value="人工填空">'),
            self.block("t", "4", '<textarea name="answert">  人工\n简答 &amp; 内容  </textarea>'),
            SINGLE, MULTIPLE)
        client = FakeClient(page)
        ai = FakeAI({"1+1=?": "B", "哪些是偶数？": AIResponseError("未生成")})
        result = runner(client, ai).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "saved")
        payload = client.payloads[0]
        for key, value in {"answers": "B", "answerm": "BC", "answerj": "false", "answerf": "人工填空",
                           "answert": "  人工\n简答 & 内容  ", "answerq1": "B", "answerq2": ""}.items():
            self.assertEqual(payload[key], value)
        self.assertEqual([q["title"] for q in ai.asked], ["1+1=?"] + ["哪些是偶数？"] * 3)
        self.assertEqual(payload["pyFlag"], "1")

    def test_unchecked_options_are_empty_and_never_mistaken_for_existing_answers(self):
        page = work_page(self.block("q1", "0", '<input type="radio" name="answerq1" value="A">'
                                    '<input type="radio" name="answerq1" value="B">'))
        client, ai = FakeClient(page), FakeAI({"人工题": "B"})
        runner(client, ai).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(len(ai.asked), 1)
        self.assertEqual(client.payloads[0]["answerq1"], "B")

    def test_hidden_value_is_not_cleared_by_an_unchecked_option(self):
        page = work_page(self.block("q1", "0", '<input type="hidden" name="answerq1" value="B">'
                                    '<input type="radio" name="answerq1" value="A">'))
        client, ai = FakeClient(page), FakeAI()
        runner(client, ai).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(ai.asked, [])
        self.assertEqual(client.payloads[0]["answerq1"], "B")

    def test_multiple_choice_ui_spans_preserve_the_hidden_answer(self):
        block = self.block("old", "1", '<input type="hidden" name="answerold" value="BC">')
        block = block.replace('</li>', '<span name="answercheckold" class="num_option_dx"></span></li>')
        client = FakeClient(work_page(block, SINGLE))
        ai = FakeAI({"1+1=?": "B"})
        result = runner(client, ai).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "saved")
        self.assertEqual([q["title"] for q in ai.asked], ["1+1=?"])
        self.assertEqual(client.payloads[0]["answerold"], "BC")
        self.assertEqual(client.payloads[0]["answerq1"], "B")
        self.assertEqual(client.payloads[0]["pyFlag"], "1")

    def test_unrecognised_missing_disabled_or_conflicting_controls_stop_before_ai_and_save(self):
        controls = [
            '<input name="answer_q1" value="B">',
            '<div id="custom-editor">人工内容</div>',
            '<input name="answerq1" value="B" disabled>',
            '<input name="answerq1" value="A"><input name="answerq1" value="B">',
            '<input name="answerq1" value=""><input name="answerq1_1" value="人工填空">',
            '<input name="answerq1" value="B"><input name="answercheckq1" value="A">',
            '<input name="answerq1" value="B"><span name="answerq1_1">未知控件</span>',
        ]
        for control in controls:
            with self.subTest(control=control):
                client, ai = FakeClient(work_page(self.block("q1", "0", control))), FakeAI()
                result = runner(client, ai).run(COURSE, POINT, JOB, JOB_INFO)
                self.assertEqual(result["status"], "error")
                self.assertIn("未保存", result["message"])
                self.assertEqual(client.payloads, [])
                self.assertEqual(ai.asked, [])

    def test_existing_answers_count_towards_the_final_coverage(self):
        page = work_page(self.block("old", "4", '<textarea name="answerold">人工内容</textarea>'), SINGLE)
        client = FakeClient(page)
        result = runner(client, FakeAI(), auto_submit=True, cover_rate=1).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(client.payloads[0]["answerold"], "人工内容")

    def test_unparseable_question_never_causes_a_partial_form_save(self):
        client = FakeClient(work_page(SINGLE, '<div class="singleQuesId" data="other">新页面结构</div>'))
        result = runner(client, FakeAI()).run(COURSE, POINT, JOB, JOB_INFO)
        self.assertEqual(result["status"], "error")
        self.assertEqual(client.payloads, [])


if __name__ == "__main__":
    unittest.main()
