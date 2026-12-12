"""离线考试检查：目录/题型、用户模型接线、真实浏览器保存与交卷。"""
import json
import re
import tempfile
import threading
import time
import unittest
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from ai.client import AIConfig
from base.auth import AuthenticationExpired
from ChaoxingMain.api import ChaoxingApi, ChaoxingError
from ChaoxingMain.exam import (ChaoxingExamRunner, ExamNeedsUser, SUBMIT_PATH, catalog,
                              decode_exam_list, decode_exam_questions, exam_url)
from ChaoxingMain.exercise import encode_answer
from settings import SettingsStore
from web.server import HttpError, NeedsRetry, Studia, STATIC, INTERRUPTED, STATUS_TEXT

COURSE = {"courseId": "111", "clazzId": "222", "cpi": "333", "title": "考试测试课程"}
ENTRY = "/exam-ans/exam/phone/task-exam?taskrefId=900&enc_task=token&courseId=111&classId=222&cpi=333"
MOBILE_ENTRY = "/exam-ans/android/mtaskmsgspecial?taskrefId=900&enc_task=token&courseId=111&clazzId=222"
ITEM = {"id": "exam-900", "exam_id": "900", "name": "期中考试", "_exam_url": "https://mooc1-api.chaoxing.com" + ENTRY}


def exam_list(status="未交", entry=ENTRY):
    return '<ul class="nav"><li data="%s"><p>期中考试</p><span>%s</span><span class="fr">剩余 60 分钟</span></li></ul>' % (escape(entry), status)


def question(qid, kind, title, answer=""):
    options = ""
    if kind in ("0", "1", "3"):
        pairs = [("A", "C"), ("B", "A"), ("C", "B")] if kind != "3" else [("正确", "true"), ("错误", "false")]
        options = "".join('<div class="answerList radioList" name="%s" onclick="pick(this,\'%s\',\'%s\')"><span class="No">%s</span><cc>选项 %s</cc></div>'
                          % (key, qid, kind, label, label) for label, key in pairs)
    if kind == "2":
        controls = "".join('<textarea class="blanktextarea" name="answer%s%d">%s</textarea>' % (qid, i, escape(v))
                           for i, v in enumerate(answer or ["", ""], 1))
    elif kind == "4":
        controls = '<textarea name="answer%s">%s</textarea>' % (qid, escape(answer))
    else:
        controls = '<input id="answer%s" name="answer%s" value="%s">' % (qid, qid, escape(answer))
    return ('<div class="allAnswerList questionWrap singleQuesId ans-cc-exam" data="%s">'
            '<input name="questionId" value="%s"><input name="type%s" value="%s">'
            '<div class="tit"><h3>题型（5.0分）</h3>1.%s</div>%s%s</div>' % (qid, qid, qid, kind, title, controls, options))


class ExamParsingTest(unittest.TestCase):
    def test_grading_and_draft_statuses_preserve_platform_state(self):
        for status in ("已完成", "已提交", "已交卷", "待批阅", "批阅中"):
            with self.subTest(status=status):
                item = decode_exam_list(exam_list(status), COURSE)[0][1]
                self.assertEqual(item["_completion_status"], "submitted")
                self.assertEqual(item["_unavailable"][0], "已提交")
                self.assertIn(status, item["_unavailable"][1])
                self.assertNotIn("_exam_url", item)
        for status in ("正在作答", "考试中", "进行中"):
            with self.subTest(status=status):
                item = decode_exam_list(exam_list(status), COURSE)[0][1]
                self.assertEqual(item["_completion_status"], "draft")
                self.assertNotIn("_unavailable", item)

    def test_unsafe_editors_and_completion_without_blanks_are_unknown(self):
        html = question("101", "4", "文本题")
        for editor in ('<section class="edui-editor"></section>', '<iframe id="ueditor_0"></iframe>',
                       '<div contenteditable="true"></div>',
                       '<textarea name="answer101" style="DISPLAY: none">已有文本</textarea>'):
            for kind in ("2", "4"):
                with self.subTest(editor=editor, kind=kind):
                    body = question("101", kind, "题目")
                    if kind == "4" and editor.startswith("<textarea"):
                        body = body.replace('<textarea name="answer101"></textarea>', editor)
                    else:
                        body = body.replace('<input name="questionId"', editor + '<input name="questionId"', 1)
                    self.assertEqual(decode_exam_questions(body)[0]["type"], "unknown")
        self.assertEqual(decode_exam_questions(html)[0]["type"], "shortanswer")
        no_blanks = html.replace('value="4"', 'value="2"')
        self.assertEqual(decode_exam_questions(no_blanks)[0]["type"], "unknown")

    def test_lazy_images_support_data_original(self):
        for source in ('data-original="/original.png"', 'data-src="/lazy.png" data-original="/original.png"',
                       'src="/src.png" data-src="/lazy.png" data-original="/original.png"'):
            with self.subTest(source=source):
                title = decode_exam_questions(question("101", "0", '图<img %s>' % source))[0]["title"]
                expected = "/src.png" if source.startswith("src=") else "/lazy.png" if source.startswith("data-src=") else "/original.png"
                self.assertIn('<img src="%s">' % expected, title)

    def test_catalog_reads_only_the_list_and_preserves_status(self):
        client = Mock()
        client._request.return_value.text = exam_list()
        entries = catalog(client, COURSE)
        self.assertEqual(entries[0][1]["id"], "exam-900")
        self.assertEqual(entries[0][2], 2)
        self.assertNotIn("_unavailable", entries[0][1])
        client._request.assert_called_once()
        self.assertTrue(client._request.call_args.args[1].endswith("/exam/phone/task-list"))
        for status in ("未开始", "已截止", "已完成", "未知状态"):
            item = decode_exam_list(exam_list(status), COURSE)[0][1]
            self.assertIn("_unavailable", item)
            self.assertEqual(item["_completion_status"] == "submitted", status == "已完成")
        self.assertEqual(decode_exam_list("<p>暂无考试</p>", COURSE), [])

    def test_completed_and_closed_exams_need_no_answering_url(self):
        for status in ("已完成", "已提交", "已交卷", "未开始", "已截止", "未知状态"):
            for entry in ("", "javascript:void(0)", MOBILE_ENTRY.replace("&enc_task=token", ""),
                          "/exam-ans/exam/phone/look?taskrefId=900", "https://[invalid"):
                with self.subTest(status=status, entry=entry):
                    item = decode_exam_list(exam_list(status, entry), COURSE)[0][1]
                    self.assertIn("_unavailable", item)
                    self.assertNotIn("_exam_url", item)
                    self.assertEqual(item["_completion_status"] == "submitted", status in ("已完成", "已提交", "已交卷"))
                    if "taskrefId=900" in entry:
                        self.assertEqual(item["id"], "exam-900")

    def test_official_mobile_entry_and_class_identity(self):
        item = decode_exam_list(exam_list(entry=MOBILE_ENTRY), COURSE)[0][1]
        self.assertEqual(item["_exam_url"], "https://mooc1-api.chaoxing.com" + MOBILE_ENTRY)
        self.assertNotIn("_unavailable", item)
        for entry in (MOBILE_ENTRY.replace("clazzId=222", "clazzId=999"),
                      MOBILE_ENTRY + "&classId=999", MOBILE_ENTRY.replace("&enc_task=token", ""),
                      MOBILE_ENTRY.replace("mtaskmsgspecial", "unrecognized")):
            with self.subTest(entry=entry), self.assertRaises(ChaoxingError):
                decode_exam_list(exam_list(entry=entry), COURSE)

    def test_unknown_lists_wrong_courses_and_external_urls_fail_closed(self):
        for page in ("<html>服务异常</html>", exam_list(entry=ENTRY.replace("111", "999")),
                     exam_list(entry="https://evil.example/exam-ans/exam/a"),
                     exam_list().replace("900", "not-a-number")):
            with self.subTest(page=page), self.assertRaises(ChaoxingError):
                decode_exam_list(page, COURSE)
        for url in ("https://mooc1-api.chaoxing.com.evil.example/exam-ans/exam/a", "http://mooc1.chaoxing.com/exam-ans/exam/a",
                    "https://user:pass@mooc1.chaoxing.com/exam-ans/exam/a", "https://mooc1.chaoxing.com:8080/exam-ans/exam/a"):
            with self.assertRaises(ChaoxingError):
                exam_url(url)

    def test_native_option_values_blanks_and_existing_answers(self):
        single, multi, blanks = decode_exam_questions(question("101", "0", "单选") + question("102", "1", "多选") + question("103", "2", "填空", ["旧", ""]))
        self.assertEqual(encode_answer(single, "B"), "A")
        self.assertEqual(encode_answer(multi, ["A", "B"]), "AC")
        self.assertEqual(encode_answer(blanks, ["替换", "新"]), ["旧", "新"])
        self.assertEqual(encode_answer(dict(blanks, existing_answer=["  ", ""]), ["甲", "乙"]), ["甲", "乙"])
        with self.assertRaises(ValueError):
            encode_answer(blanks, ["数量不对"])
        self.assertEqual(single["title"], "单选")
        self.assertEqual(decode_exam_questions(question("104", "9", "未知"))[0]["type"], "unknown")
        with self.assertRaises(ChaoxingError):
            decode_exam_questions(question("101", "0", "题") * 2)
        self.assertIn('<img src="https://p.chaoxing.com/a.png">', decode_exam_questions(
            question("101", "0", '图<img src="https://p.chaoxing.com/a.png">'))[0]["title"])

    def test_verification_and_expiry_prevent_starting_or_writing(self):
        for html in ('<input id="faceRecognitionCompare" value="1">', '<script>var needcode = 1;</script>',
                     '<input id="captchaCheck" value="true">', '<p class="blankTips">考试尚未开始</p>'):
            with self.assertRaises(ExamNeedsUser):
                decode_exam_questions(html)
        runner = ChaoxingExamRunner(Mock(), Mock())
        runner.deadline = time.monotonic() - 1
        with self.assertRaises(ExamNeedsUser):
            runner._check()

    def test_session_cannot_switch_to_another_attempt_of_the_same_exam(self):
        runner = ChaoxingExamRunner(Mock(), Mock())
        runner.course, runner.item = COURSE, ITEM
        runner.deadline = None
        runner.answer_id = None
        runner.page = Mock(url=ITEM["_exam_url"])

        def form(answer_id):
            fields = {"courseId": "111", "classId": "222", "testPaperId": "900",
                      "testUserRelationId": answer_id, "enc": "token", "encRemainTime": "3600",
                      "encLastUpdateTime": "123", "remainTime": "3600"}
            inputs = "".join('<input id="%s" value="%s">' % pair for pair in fields.items())
            return '<form id="submitTest">%s</form>' % inputs

        runner._html = Mock(return_value=form("700"))
        runner._session()
        runner._html.return_value = form("701")
        with self.assertRaisesRegex(ExamNeedsUser, "作答记录发生变化"):
            runner._session()

    def test_question_transition_prefers_the_platform_next_button(self):
        runner = ChaoxingExamRunner(Mock(), Mock())
        runner.page = Mock()
        runner.deadline = None
        next_button = Mock()
        next_button.count.return_value = 1
        next_button.nth.return_value = next_button
        next_button.is_visible.return_value = True
        runner.page.get_by_text.return_value = next_button

        runner._click(("下一题", "保存", "保存答案"))

        runner.page.get_by_text.assert_called_once_with("下一题", exact=True)
        next_button.click.assert_called_once_with()


class ExamProtocolTest(unittest.TestCase):
    def setUp(self):
        self.runner = ChaoxingExamRunner(Mock(), Mock(), sleep=Mock())
        self.runner.deadline = None
        self.runner.page = MagicMock()
        self.runner._click = Mock(return_value="下一题")
        self.runner._session = Mock()
        self.next_question = decode_exam_questions(question("102", "0", "下一题"))[0]
        self.runner._html = Mock(return_value=question("102", "0", "下一题"))
        self.response = Mock(url="https://mooc1-api.chaoxing.com" + SUBMIT_PATH + "?tempSave=true", status=200)
        self.response.request.method = "POST"
        self.response.request.post_data = "tempSave=true"
        self.response.json.side_effect = ValueError("HTML page")
        self.reply = self.runner.page.expect_response.return_value.__enter__.return_value
        self.reply.value = self.response

    def test_next_question_resets_writing_after_confirmed_navigation(self):
        self.runner._submit(False, next_question=self.next_question)
        self.assertFalse(self.runner.writing)
        self.runner._session.assert_called_once()
        self.runner.page.wait_for_function.assert_called_once()

    def test_next_question_handles_response_body_lost_to_navigation(self):
        from playwright.sync_api import Error
        self.response.json.side_effect = Error("Response body is not available for a response that was navigated away from")
        self.runner._submit(False, next_question=self.next_question)
        self.runner.page.wait_for_function.assert_called_once()
        self.assertFalse(self.runner.writing)

    def test_rejected_next_save_is_immediate_and_keeps_platform_message(self):
        for status in ("error", "fail", False):
            with self.subTest(status=status):
                self.response.json.side_effect = None
                self.response.json.return_value = {"status": status, "msg": "验证码失效"}
                with self.assertRaisesRegex(ExamNeedsUser, "平台拒绝保存：验证码失效"):
                    self.runner._submit(False, next_question=self.next_question)
                self.assertFalse(self.runner.writing)
                self.runner.page.wait_for_function.assert_not_called()
        self.assertEqual(self.runner._click.call_count, 3)

    def test_next_question_rejects_submit_mode_in_query_or_body(self):
        for query, body in (("false", "true"), ("true", "false"), ("false", "false")):
            with self.subTest(query=query, body=body):
                self.response.url = "https://mooc1-api.chaoxing.com" + SUBMIT_PATH + "?tempSave=" + query
                self.response.request.post_data = "tempSave=" + body
                with self.assertRaisesRegex(ChaoxingError, "非预期的保存/交卷操作"):
                    self.runner._submit(False, next_question=self.next_question)
                self.runner.page.wait_for_function.assert_not_called()

    def test_next_question_allows_absent_mode_but_verifies_navigation(self):
        self.response.url = "https://mooc1-api.chaoxing.com" + SUBMIT_PATH
        self.response.request.post_data = ""
        self.runner._submit(False, next_question=self.next_question)
        self.assertFalse(self.runner.writing)
        self.runner.page.wait_for_function.assert_called_once()

    def test_next_question_navigation_timeout_stays_unknown(self):
        from playwright.sync_api import TimeoutError
        self.runner.page.wait_for_function.side_effect = TimeoutError("navigation")
        with self.assertRaisesRegex(ExamNeedsUser, "不会自动重试"):
            self.runner._submit(False, next_question=self.next_question)
        self.assertTrue(self.runner.writing)
        self.runner._click.assert_called_once()

    def test_final_question_verification_failure_after_next_save_is_an_error(self):
        page = self.runner.page
        questions = decode_exam_questions(question("101", "4", "待答") + question("102", "0", "已答", "A"))
        self.runner._open = Mock(side_effect=lambda _: setattr(self.runner, "page", page))
        self.runner._questions = Mock(side_effect=[questions, ChaoxingError("最终核对失败")])
        self.runner._fill = Mock()
        self.runner._html.return_value = question("101", "4", "待答")
        page.wait_for_function.side_effect = lambda *args, **kwargs: setattr(
            self.runner._html, "return_value", question("102", "0", "已答", "A"))
        self.runner.ai_client.answer.return_value = {"answer": "回答"}
        with patch("ChaoxingMain.exam.catalog", return_value=[(COURSE, ITEM, 2)]):
            result = self.runner.run_paper(COURSE, ITEM)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["message"], "最终核对失败")
        self.assertFalse(self.runner.writing)
        self.runner._click.assert_called_once()

    def test_regular_save_keeps_token_verification_and_rejection_message(self):
        self.runner._click.return_value = "保存"
        self.response.json.side_effect = None
        self.response.json.return_value = {"status": "success", "data": "123|3600|new-enc"}
        self.runner._submit(False)
        self.assertFalse(self.runner.writing)
        self.assertEqual(self.runner.page.wait_for_function.call_args.kwargs["arg"], "new-enc")
        self.response.json.return_value = {"status": "fail", "msg": "请完成验证"}
        with self.assertRaisesRegex(ExamNeedsUser, "平台拒绝保存：请完成验证"):
            self.runner._submit(False)
        self.assertFalse(self.runner.writing)
        self.assertEqual(self.runner._click.call_count, 2)

    def test_fill_validates_control_counts_before_interaction(self):
        for kind, value, selector, count in (("0", "A", 'div.answerList[name="A"]', 0),
                                              ("0", "A", 'div.answerList[name="A"]', 2),
                                              ("2", ["甲", "乙"], "textarea.blanktextarea", 1),
                                              ("2", "甲乙", "textarea.blanktextarea", 2),
                                              ("4", "文本", 'textarea[name="answer101"]', 0),
                                              ("4", "文本", 'textarea[name="answer101"]', 2)):
            with self.subTest(kind=kind, value=value, count=count):
                node = self.runner.page.locator.return_value.filter.return_value
                node.count.return_value = 1
                control = node.locator.return_value
                control.count.return_value = count
                parsed = decode_exam_questions(question("101", kind, "题"))[0]
                with self.assertRaisesRegex(ChaoxingError, "未保存"):
                    self.runner._fill(parsed, value)
                node.locator.assert_called_with(selector)
                control.click.assert_not_called()
                control.fill.assert_not_called()
                control.nth.assert_not_called()

    def test_delayed_html_confirmation_is_polled_and_checked(self):
        self.runner._click.return_value = "交卷"
        self.response.url = "https://mooc1-api.chaoxing.com" + SUBMIT_PATH + "?tempSave=false"
        self.response.request.post_data = "tempSave=false"
        self.response.json.side_effect = None
        self.response.json.return_value = {"status": "success"}
        dialogs = self.runner.page.locator.return_value
        dialogs.count.side_effect = [0, 0, 1]
        box = dialogs.nth.return_value
        box.is_visible.return_value = True
        box.inner_text.return_value = "确认交卷"
        confirm = box.get_by_text.return_value
        confirm.count.return_value = 1
        confirm.is_visible.return_value = True
        with patch.object(self.runner, "_check") as check:
            self.runner._submit(True)
        self.assertEqual(self.runner.page.wait_for_timeout.call_count, 2)
        self.assertGreaterEqual(check.call_count, 5)
        confirm.click.assert_called_once()

    def test_unanswered_html_warning_never_confirms(self):
        dialogs = self.runner.page.locator.return_value
        dialogs.count.return_value = 1
        box = dialogs.nth.return_value
        box.is_visible.return_value = True
        for warning in ("未作答", "未完成", "有题未答", "未答"):
            with self.subTest(warning=warning):
                box.inner_text.return_value = "确认交卷？存在" + warning
                with self.assertRaisesRegex(ExamNeedsUser, "存在未作答题目，已取消交卷"):
                    self.runner._submit(True)
                self.assertFalse(self.runner.writing)
                box.get_by_text.assert_not_called()

    def test_submit_response_ends_modal_poll_without_wait(self):
        def click(labels):
            predicate = self.runner.page.expect_response.call_args.args[0]
            predicate(self.response)
            self.assertFalse(predicate(Mock(url="https://example.com/other")))
            return "交卷"

        self.runner._click.side_effect = click
        self.response.url = "https://mooc1-api.chaoxing.com" + SUBMIT_PATH + "?tempSave=false"
        self.response.request.post_data = "tempSave=false"
        self.response.json.side_effect = None
        self.response.json.return_value = {"status": "success"}
        self.runner._submit(True)
        self.runner.page.wait_for_timeout.assert_not_called()
        self.runner.page.locator.assert_not_called()

    def test_native_unanswered_confirmation_is_dismissed(self):
        dialog = Mock(type="confirm", message="尚有未答题目，确认交卷？")

        def click(labels):
            callback = self.runner.page.on.call_args.args[1]
            callback(dialog)
            return "交卷"

        self.runner._click.side_effect = click
        with self.assertRaisesRegex(ExamNeedsUser, "已取消交卷"):
            self.runner._submit(True)
        dialog.dismiss.assert_called_once()
        dialog.accept.assert_not_called()
        self.assertFalse(self.runner.writing)

    def test_modal_poll_checks_cancellation(self):
        self.runner.page.locator.return_value.count.return_value = 0
        self.runner.page.wait_for_timeout.side_effect = lambda _: self.runner.cancel_event.set()
        from ChaoxingMain.api import WorkUnavailable
        with self.assertRaises(WorkUnavailable):
            self.runner._submit(True)
        self.runner.page.wait_for_timeout.assert_called_once_with(100)

    def test_unanswered_modal_takes_precedence_over_another_confirmation(self):
        dialogs = self.runner.page.locator.return_value
        dialogs.count.return_value = 2
        confirm_box = Mock()
        confirm_box.inner_text.return_value = "确认交卷"
        warning_box = Mock()
        warning_box.inner_text.return_value = "尚有未作答题目"
        dialogs.nth.side_effect = lambda index: [confirm_box, warning_box][index]
        with self.assertRaisesRegex(ExamNeedsUser, "已取消交卷"):
            self.runner._submit(True)
        confirm_box.get_by_text.assert_not_called()
        self.assertFalse(self.runner.writing)


class ExamRunnerTest(unittest.TestCase):
    def setUp(self):
        self.runner = ChaoxingExamRunner(Mock(), Mock(), auto_submit=True, sleep=Mock())
        self.questions = decode_exam_questions(question("101", "0", "已答", "A") + question("102", "9", "未知"))
        self.runner._open = Mock()
        self.runner._questions = Mock(side_effect=lambda: self.questions)
        self.runner._goto_question = Mock()
        self.runner._fill = Mock()
        self.runner._submit = Mock()
        self.runner._html = Mock()
        self.runner.reporter = Mock()
        self.catalog = patch("ChaoxingMain.exam.catalog", return_value=[(COURSE, ITEM, 2)]).start()
        self.addCleanup(patch.stopall)

    def test_answered_and_unsupported_questions_skip_navigation_and_ai(self):
        result = self.runner.run_paper(COURSE, ITEM)
        self.assertEqual(result["status"], "saved")
        self.assertIn("1/2", result["message"])
        self.runner._goto_question.assert_not_called()
        self.runner._html.assert_not_called()
        self.runner.ai_client.answer.assert_not_called()
        self.runner._fill.assert_not_called()
        self.runner._submit.assert_not_called()
        details = [call.args[0] for call in self.runner.reporter.detail.call_args_list]
        self.assertTrue(any("第 1/2 题" in text and "已有答案" in text for text in details))
        self.assertTrue(any("第 2/2 题" in text and "暂不支持" in text for text in details))

    def test_catalog_confirmation_retries_only_reads(self):
        self.questions = self.questions[:1]
        completed = dict(ITEM, _completion_status="submitted")
        for confirmed_at in (0, 1, 2, None):
            with self.subTest(confirmed_at=confirmed_at):
                self.runner.sleep.reset_mock()
                self.runner._submit.reset_mock()
                self.catalog.side_effect = [[(COURSE, ITEM, 2)]] + [
                    [(COURSE, completed if confirmed_at is not None and attempt >= confirmed_at else ITEM, 2)]
                    for attempt in range(3)]
                result = self.runner.run_paper(COURSE, ITEM)
                self.assertEqual(result["status"], "submitted" if confirmed_at is not None else "submission_unknown")
                self.runner._submit.assert_called_once_with(True)
                self.assertEqual(self.runner.sleep.call_count, 2 if confirmed_at is None else confirmed_at)

    def test_cancellation_after_confirmed_save_reports_saved_count(self):
        self.questions = decode_exam_questions(question("101", "4", "待答") + question("102", "4", "待答"))
        self.runner._html.return_value = question("101", "4", "待答")
        self.runner.ai_client.answer.return_value = {"answer": "回答"}
        self.runner._submit.side_effect = lambda *args, **kwargs: self.runner.cancel_event.set()
        result = self.runner.run_paper(COURSE, ITEM)
        self.assertEqual(result["status"], "cancelled")
        self.assertIn("已保存 1/2 题", result["message"])
        self.assertIn("保留在学习通", result["message"])
        self.runner._goto_question.assert_not_called()
        self.runner._submit.assert_called_once()

    def test_cancellation_during_catalog_confirmation_stops_reads(self):
        self.questions = self.questions[:1]
        self.runner.sleep.side_effect = lambda _: self.runner.cancel_event.set()
        result = self.runner.run_paper(COURSE, ITEM)
        self.assertEqual(result["status"], "cancelled")
        self.assertIn("已保存 1/1 题", result["message"])
        self.catalog.assert_called_with(self.runner.client, COURSE)
        self.assertEqual(self.catalog.call_count, 2)
        self.runner._submit.assert_called_once_with(True)

    def test_needed_question_navigates_once_and_preserves_existing_blanks(self):
        self.questions = decode_exam_questions(question("101", "2", "填空", ["旧", ""]))
        self.runner._html.side_effect = [question("102", "0", "其他题"),
                                       question("101", "2", "填空", ["旧", ""]),
                                       question("101", "2", "填空", ["旧", ""])]
        self.runner._questions.side_effect = [self.questions, [dict(self.questions[0], existing_answer=["旧", "新"])]]
        self.runner.ai_client.answer.return_value = {"answer": ["替换", "新"]}
        self.runner.auto_submit = False
        self.assertEqual(self.runner.run_paper(COURSE, ITEM)["status"], "saved")
        self.runner._goto_question.assert_called_once_with(0)
        self.runner._fill.assert_called_once_with(self.questions[0], ["旧", "新"])
        self.assertEqual(self.runner.ai_client.answer.call_args.args[0]["blank_count"], 2)

    def test_all_existing_completion_parts_skip_ai_and_writes(self):
        self.questions = decode_exam_questions(question("101", "2", "填空", ["甲", "乙"]))
        self.runner.auto_submit = False
        result = self.runner.run_paper(COURSE, ITEM)
        self.assertEqual(result["status"], "saved")
        self.assertIn("1/1", result["message"])
        self.runner._goto_question.assert_not_called()
        self.runner.ai_client.answer.assert_not_called()
        self.runner._fill.assert_not_called()
        self.runner._submit.assert_not_called()

    def test_progress_has_question_stage_and_remaining_time(self):
        self.questions = decode_exam_questions(question("101", "4", "待答"))
        self.runner._html.return_value = question("101", "4", "待答")
        self.runner.ai_client.answer.return_value = {"answer": "回答"}
        self.runner._open.side_effect = lambda _: setattr(self.runner, "deadline", 4550)
        self.runner._questions.side_effect = [self.questions, [dict(self.questions[0], existing_answer="回答")]]
        self.runner.auto_submit = False
        with patch("ChaoxingMain.exam.time.monotonic", return_value=1000):
            self.assertEqual(self.runner.run_paper(COURSE, ITEM)["status"], "saved")
        self.runner.reporter.detail.assert_any_call("第 1/1 题 · AI 作答 · 剩余 59 分 10 秒")

    def test_playwright_install_hint_is_specific_to_missing_executable(self):
        from playwright.sync_api import Error
        for message in ("Executable doesn't exist", "Timeout 15000ms exceeded", "Element is not attached"):
            with self.subTest(message=message):
                self.runner._open.side_effect = Error(message)
                result = self.runner.run_paper(COURSE, ITEM)
                self.assertEqual(result["status"], "error")
                self.assertEqual("uv run playwright install" in result["message"], "Executable doesn't exist" in message)
                self.assertIn(message, result["message"])


class ExamOpenTest(unittest.TestCase):
    def setUp(self):
        self.runner = ChaoxingExamRunner(Mock(), Mock())
        self.runner.deadline = None
        self.runner.client.session.cookies = [Mock(domain=".chaoxing.com", name="UID", value=None, path="/")]
        self.runner._click = Mock()
        self.runner._session = Mock(return_value={"remainTime": "3600"})
        playwright = patch("playwright.sync_api.sync_playwright").start().return_value.start.return_value
        self.addCleanup(patch.stopall)
        self.context = playwright.chromium.launch.return_value.new_context.return_value
        self.page = self.context.new_page.return_value
        self.page.url = ITEM["_exam_url"]
        self.page.content.return_value = '<button>开始考试</button>'
        self.page.locator.return_value.inner_text.return_value = "开始考试"

    def test_cover_redirect_is_validated_before_start(self):
        for url, error in (("https://passport2.chaoxing.com/login", AuthenticationExpired),
                           ("https://evil.example/exam", ChaoxingError)):
            with self.subTest(url=url):
                self.page.url = url
                with self.assertRaises(error):
                    self.runner._open(ITEM["_exam_url"])
                self.runner._click.assert_not_called()

    def test_cover_timeout_surfaces_platform_guards(self):
        from playwright.sync_api import TimeoutError
        self.page.locator.return_value.wait_for.side_effect = TimeoutError("form missing")
        for body, url, error in (('<input id="captchaCheck" value="1">', ITEM["_exam_url"], ExamNeedsUser),
                                 ('<script>var needcode=1;</script>', ITEM["_exam_url"], ExamNeedsUser),
                                 ('<p class="blankTips">考试已结束</p>', ITEM["_exam_url"], ExamNeedsUser),
                                 ('<input type="password">', ITEM["_exam_url"], AuthenticationExpired),
                                 ('<p>登录</p>', "https://passport2.chaoxing.com/login", AuthenticationExpired)):
            with self.subTest(body=body):
                self.page.url = ITEM["_exam_url"]
                self.page.content.side_effect = ['<button>开始考试</button>', body]
                self.runner._click.side_effect = lambda _: setattr(self.page, "url", url)
                with self.assertRaises(error):
                    self.runner._open(ITEM["_exam_url"])

    def test_cookie_values_are_strings(self):
        for value, expected in ((None, ""), (123, "123"), ("token", "token")):
            with self.subTest(value=value):
                self.runner.client.session.cookies[0].value = value
                self.runner._open(ITEM["_exam_url"])
                self.assertEqual(self.context.add_cookies.call_args.args[0][0]["value"], expected)


class ExamWebTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Studia(SettingsStore(directory.name), oauth=Mock(return_value=None))
        self.platform = self.app.platforms["cx"]
        self.platform.rows, self.platform.client = [COURSE], Mock()
        self.addCleanup(patch.stopall)
        patch("web.server.quiet_hours", return_value={"active": False}).start()

    def test_completed_entries_do_not_hide_available_exams_or_restart(self):
        completed = exam_list("已完成", MOBILE_ENTRY.replace("&enc_task=token", ""))
        pending = exam_list(entry=ENTRY.replace("900", "901"))
        self.platform.client._request.return_value.text = completed.replace("</ul>", "") + pending.replace('<ul class="nav">', "")
        tasks = self.app.tasks("cx", "111-222", exams=True)["tasks"]
        self.assertEqual([t["id"] for t in tasks], ["exam-900", "exam-901"])
        self.assertEqual([t["available"] for t in tasks], [False, True])
        self.assertEqual([t["done"] for t in tasks], [True, False])
        self.assertEqual(tasks[0]["status"], "已提交")
        self.platform.client._request.assert_called_once()
        runner = ChaoxingExamRunner(self.platform.client, Mock())
        with patch.object(runner, "_open") as opened:
            result = runner.run_paper(COURSE, ITEM)
        self.assertEqual(result["status"], "skipped")
        opened.assert_not_called()
        runner.ai_client.answer.assert_not_called()

    def test_grading_and_in_progress_catalog_entries_have_correct_ui_status(self):
        for status in ("待批阅", "批阅中", "正在作答", "考试中", "进行中"):
            with self.subTest(status=status):
                self.platform.client._request.return_value.text = exam_list(status)
                item = self.app.tasks("cx", "111-222", fresh=True, exams=True)["tasks"][0]
                submitted = status in ("待批阅", "批阅中")
                self.assertEqual(item["done"], submitted)
                self.assertEqual(item["status"], "已提交" if submitted else "未提交")
                self.assertEqual(item["available"], not submitted)
                if submitted:
                    self.assertIn(status, item["reason"])

    def test_lists_are_separate_and_malformed_selections_do_not_start_jobs(self):
        with patch("web.server.cx_exam_catalog", return_value=[(COURSE, ITEM, 2)]) as exams, \
                patch("web.server.cx_catalog", return_value=[(COURSE, {"id": "work-1", "name": "章节作业"}, 1)]) as work:
            self.assertEqual(self.app.tasks("cx", "111-222", exams=True)["tasks"][0]["category"], "考试")
            work.assert_not_called()
            self.app.tasks("cx", "111-222")
            self.app.tasks("cx", "111-222", fresh=True, exams=True)
            self.assertEqual(exams.call_count, 2)
        for tasks in ([], None, "exam-900", ["work-1"], ["exam-900", "missing"], ["exam-900", "exam-900"], [{}]):
            with self.subTest(tasks=tasks), self.assertRaises(HttpError):
                self.app.start_job({"platform": "cx", "course": "111-222", "type": "exam", "tasks": tasks})
        with self.assertRaises(HttpError):
            self.app.start_job({"platform": "cx", "course": "111-222", "type": "exam", "tasks": ["exam-900"], "auto_submit": "false"})
        self.assertFalse(self.app.jobs)

    def test_exam_uses_the_users_active_ai_configuration(self):
        config = AIConfig("https://example.org/v1", "user-model", "user-test-key", api_format="chat_completions")
        self.app.store.activate_ai_profile(self.app.store.save_ai_profile(config))
        ai = Mock(config=config)
        runner = Mock()
        runner.run_paper.return_value = {"status": "saved", "message": "已保存"}
        with patch("web.server.AIClient", return_value=ai) as client, patch("web.server.ChaoxingExamRunner", return_value=runner) as factory:
            result = self.app._answer(self.platform, [(COURSE, ITEM, 2)], False,
                                      {"id": "j", "kind": "exam", "title": "AI 考试", "cancel": threading.Event()})
        self.assertEqual(client.call_args.args[0], config)
        self.assertIs(factory.call_args.args[1], ai)
        self.assertFalse(factory.call_args.kwargs["auto_submit"])
        ai.check_connection.assert_called_once_with()
        runner.run_paper.assert_called_once_with(COURSE, ITEM, 2)
        self.assertEqual(result, "已保存")
        ai.session.close.assert_called_once()

    def test_exam_conflicts_with_answering_and_never_resumes_after_restart(self):
        self.app.jobs["old"] = {"kind": "answer", "platform": "cx", "course": "111-222", "title": "AI 答题"}
        with self.assertRaises(HttpError):
            self.app._check_conflicts("cx", "111-222", "exam")
        self.app.jobs.clear()
        self.app._saved = Mock(return_value={"saved_at": time.time(), "active": [
            {"type": "exam", "platform": "cx", "course": "111-222", "course_name": "课程"}]})
        self.app.start_job = Mock()
        self.app.resume()
        self.app.start_job.assert_not_called()
        self.assertEqual(self.app.history[0]["summary"], INTERRUPTED)

    def test_partial_exam_waits_for_user_only_when_submit_was_requested(self):
        ai, task = Mock(), Mock()
        task.run_paper.return_value = {"status": "saved", "message": "已保存 1/2 题，未交卷"}
        for auto_submit in (False, True):
            with self.subTest(auto_submit=auto_submit), patch.object(self.app, "_ai", return_value=ai), \
                    patch("web.server.ChaoxingExamRunner", return_value=task):
                job = {"id": "j", "kind": "exam", "title": "AI 考试", "cancel": threading.Event()}
                if auto_submit:
                    with self.assertRaisesRegex(NeedsRetry, "已保存 1/2 题，未交卷"):
                        self.app._answer(self.platform, [(COURSE, ITEM, 2)], auto_submit, job)
                else:
                    self.assertEqual(self.app._answer(self.platform, [(COURSE, ITEM, 2)], auto_submit, job), "已保存 1/2 题，未交卷")
        self.assertEqual(STATUS_TEXT["cancelled"], "已停止")

    def test_partial_auto_submit_job_finishes_waiting(self):
        ai, task = Mock(), Mock()
        task.run_paper.return_value = {"status": "saved", "message": "已保存 1/2 题，未交卷"}
        job = {"id": "j", "kind": "exam", "title": "AI 考试", "state": "running", "started": time.time(),
               "cancel": threading.Event(), "lines": []}
        self.app.jobs[job["id"]] = job
        with patch.object(self.app, "_ai", return_value=ai), patch("web.server.ChaoxingExamRunner", return_value=task):
            self.app._run_job(job, lambda: self.app._answer(self.platform, [(COURSE, ITEM, 2)], True, job), None)
        self.assertEqual(job["state"], "waiting")
        self.assertEqual(job["summary"], "已保存 1/2 题，未交卷")


class ExamBrowserTest(unittest.TestCase):
    """真实浏览器访问本机合成平台，绝不访问真实账户、试卷或 AI 服务。"""

    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import Error, sync_playwright
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Error as exc:
                if "Executable doesn't exist" in str(exc):
                    raise unittest.SkipTest("Chromium is not installed")
                raise
            browser.close()

    def setUp(self):
        self.answers = {"101": "", "102": "", "103": "", "104": ["旧", ""], "105": ""}
        self.kinds = {"101": "0", "102": "1", "103": "3", "104": "2", "105": "4"}
        self.posts, self.starts, self.submitted, self.rejected = [], 0, False, False
        self.sequence = 0
        self.modal_message = None
        self.native_message = "确认交卷？"
        self.catalog_pending_reads = 0
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, body, content="text/html; charset=utf-8", code=200):
                data = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", content)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                url, params = urlsplit(self.path), parse_qs(urlsplit(self.path).query)
                if url.path in ("/", "/studia.js", "/studia.css", "/theme.js", "/mock.js"):
                    path = STATIC / (url.path.lstrip("/") or "index.html")
                    mime = "text/javascript" if path.suffix == ".js" else "text/css" if path.suffix == ".css" else "text/html"
                    self.send(path.read_text(), mime + "; charset=utf-8")
                elif url.path.endswith("/task-list"):
                    confirmed = test.submitted and test.catalog_pending_reads == 0
                    if test.submitted and test.catalog_pending_reads:
                        test.catalog_pending_reads -= 1
                    entry = MOBILE_ENTRY.replace("&enc_task=token", "") if confirmed else ENTRY
                    self.send(exam_list("待批阅" if confirmed else "未交", test.base + entry))
                elif url.path.endswith("/task-exam"):
                    self.send('<script>const hiddenTip="人脸识别";</script><button onclick="location.href=\'/exam-ans/exam/phone/start\'">开始考试</button>')
                elif url.path.endswith("/start"):
                    test.starts += 1
                    self.send(test.page("101"))
                elif url.path.endswith("/reVersionTestStartNew"):
                    self.send(test.page(list(test.answers)[int(params["start"][0])]))
                elif url.path.endswith("/loadAnswerStatic"):
                    self.send("<ul>" + "".join('<li data="%d"></li>' % i for i in range(len(test.answers))) + "</ul>")
                elif url.path.endswith("/preview"):
                    self.send(test.page())
                else:
                    self.send("不存在", code=404)

            def do_POST(self):
                data = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode(), keep_blank_values=True)
                test.posts.append(data)
                if test.rejected:
                    self.send(json.dumps({"status": "error", "msg": "拒绝提交"}), "application/json")
                    return
                if data["tempSave"] == ["false"]:
                    test.submitted = True
                else:
                    qid = data["qid"][0]
                    test.answers[qid] = json.loads(data["answer"][0])
                test.sequence += 1
                self.send(json.dumps({"status": "success", "data": "123|3600|enc%d" % test.sequence}), "application/json")

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        self.base = "http://127.0.0.1:%d" % server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(patch.stopall)
        patch("ChaoxingMain.exam.LIST_URL", self.base + "/exam/phone/task-list").start()
        patch("ChaoxingMain.exam.EXAM_BASE", self.base + "/exam-ans/exam/").start()
        patch("ChaoxingMain.exam.exam_url", side_effect=lambda url: url if url.startswith(self.base) else self.base + url).start()
        patch("base.quiet_hours.quiet_hours", return_value={"active": False}).start()
        self.client = ChaoxingApi(cookies={"UID": "test"})
        self.addCleanup(self.client.close)
        self.ai = Mock()
        answers = {"单选": "B", "多选": ["A", "B"], "判断": True, "填空": ["更改", "新"], "简答": "简答内容"}
        self.ai.answer.side_effect = lambda q, **kwargs: {"answer": answers[q["title"]], "explanation": ""}
        self.runner = ChaoxingExamRunner(self.client, self.ai, auto_submit=True, cover_rate=1, sleep=Mock())

    def page(self, qid=None):
        titles = {"101": "单选", "102": "多选", "103": "判断", "104": "填空", "105": "简答"}
        fields = {"courseId": "111", "classId": "222", "testPaperId": "900", "testUserRelationId": "700",
                  "enc": "enc%d" % self.sequence, "encRemainTime": "3600", "encLastUpdateTime": "123", "remainTime": "3600"}
        html = '<form id="submitTest">' + "".join('<input id="%s" value="%s">' % (k, v) for k, v in fields.items())
        for i in ([qid] if qid else self.answers):
            html += question(i, self.kinds[i], titles[i], self.answers[i])
        html += '</form><button onclick="save(false)">下一题</button><button onclick="save(false)">保存</button><button onclick="if(confirm(\'确认交卷？\'))save(true)">交卷</button>'
        if self.modal_message:
            html = html.replace("if(confirm('确认交卷？'))save(true)", "showSubmit()")
            modal = '<div role="dialog" class="popWindow">%s<button onclick="save(true)">确定</button></div>' % self.modal_message
            html += '<script>function showSubmit() { setTimeout(() => document.body.insertAdjacentHTML("beforeend", %s), 150); }</script>' % json.dumps(modal)
        else:
            html = html.replace("确认交卷？", self.native_message)
        html += """<script>
        const questionIds = ["101", "102", "103", "104", "105"];
        function pick(node, id, kind) {
          const input = document.querySelector('#answer'+id), value = node.getAttribute('name');
          input.value = kind === '1' ? (input.value.includes(value) ? input.value.replace(value,'') : [...input.value+value].sort().join('')) : value;
        }
        async function save(final) {
          const qid = document.querySelector('[name=questionId]').value;
          const blanks = [...document.querySelectorAll('textarea.blanktextarea')];
          const answer = blanks.length ? blanks.map(n=>n.value) : document.querySelector('#answer'+qid+',textarea[name=answer'+qid+']').value;
          const data = new URLSearchParams({qid, answer: JSON.stringify(answer), tempSave: String(!final)});
          const r = await fetch('/exam-ans/exam/test/reVersionSubmitTestNew?tempSave='+!final, {method:'POST',body:data});
          const result = await r.json();
          if(result.status === 'success') {
            document.querySelector('#enc').value = result.data.split('|')[2];
            if(!final && questionIds.indexOf(qid) + 1 < questionIds.length)
              location.href = '/exam-ans/exam/test/reVersionTestStartNew?start=' + (questionIds.indexOf(qid) + 1);
          }
        }
        </script>"""
        return html

    def run_exam(self):
        return self.runner.run_paper(COURSE, ITEM)

    def test_submitted_redo_papers_are_not_selected_by_default_or_select_all(self):
        from playwright.sync_api import expect, sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(self.base + "/?mock#/course/mooc/m1/answer")

            expect(page.locator("[data-paper]")).to_have_count(4)
            expect(page.locator("[data-paper].on")).to_have_count(0)
            expect(page.locator("[data-pick-all]")).to_have_count(0)
            expect(page.locator('[data-paper="t1"]')).to_have_attribute("aria-disabled", "false")
            page.locator('[data-paper="t1"]').click()
            expect(page.locator("[data-paper].on")).to_have_count(1)
            expect(page.locator('[data-paper="t1"]')).to_contain_text("可重做")

            browser.close()

    def test_real_browser_preserves_existing_answers_saves_and_submits_once(self):
        self.answers["101"] = "C"
        result = self.run_exam()
        self.assertEqual(result["status"], "submitted", result)
        self.assertEqual(self.answers, {"101": "C", "102": "AC", "103": "true", "104": ["旧", "新"], "105": "简答内容"})
        self.assertEqual(sum(p["tempSave"] == ["false"] for p in self.posts), 1)
        self.assertEqual(len(self.posts), 5)
        self.assertEqual(self.ai.answer.call_count, 4)
        self.assertEqual(self.starts, 1)

    def test_each_answer_is_saved_before_the_next_ai_request(self):
        answers = {"单选": "B", "多选": ["A", "B"], "判断": True,
                   "填空": ["更改", "新"], "简答": "简答内容"}
        saved_before_request = []

        def answer(question, **kwargs):
            saved_before_request.append(len(self.posts))
            return {"answer": answers[question["title"]], "explanation": ""}

        self.ai.answer.side_effect = answer
        result = self.run_exam()

        self.assertEqual(result["status"], "submitted", result)
        self.assertEqual(saved_before_request, [0, 1, 2, 3, 4])
        self.assertEqual(sum(p["tempSave"] == ["true"] for p in self.posts), 5)
        self.assertEqual(sum(p["tempSave"] == ["false"] for p in self.posts), 1)

    def test_save_only_and_partial_papers_never_submit(self):
        self.runner.auto_submit = False
        self.assertEqual(self.run_exam()["status"], "saved")
        self.assertFalse(self.submitted)
        self.assertTrue(all(p["tempSave"] == ["true"] for p in self.posts))
        self.kinds["105"], self.answers["105"] = "9", ""
        self.runner.auto_submit = True
        result = self.run_exam()
        self.assertEqual(result["status"], "saved")
        self.assertIn("4/5", result["message"])
        self.assertIn("第 5 题", result["message"])
        self.assertFalse(self.submitted)

    def test_rejected_save_is_not_retried(self):
        self.rejected = True
        with patch("playwright.sync_api.Page.wait_for_function") as navigation, \
                self.assertRaisesRegex(ExamNeedsUser, "平台拒绝保存：拒绝提交"):
            self.run_exam()
        navigation.assert_not_called()
        self.assertFalse(self.runner.writing)
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.submitted)

    def test_delayed_html_submit_confirmation(self):
        self.modal_message = "确定要交卷吗？"
        self.assertEqual(self.run_exam()["status"], "submitted")
        self.assertEqual(sum(post["tempSave"] == ["false"] for post in self.posts), 1)

    def test_unanswered_warning_cancels_html_and_native_confirmation(self):
        for html_modal in (False, True):
            with self.subTest(html_modal=html_modal):
                self.modal_message = "存在未作答题目，是否交卷？" if html_modal else None
                self.native_message = "存在未作答题目，是否交卷？"
                with self.assertRaisesRegex(ExamNeedsUser, "已取消交卷"):
                    self.run_exam()
                self.assertFalse(self.submitted)
                self.assertFalse(self.runner.writing)
                self.assertTrue(all(post["tempSave"] == ["true"] for post in self.posts))

    def test_eventual_catalog_confirmation_never_reposts_submit(self):
        self.catalog_pending_reads = 2
        self.assertEqual(self.run_exam()["status"], "submitted")
        self.assertEqual(self.runner.sleep.call_count, 2)
        self.assertEqual(sum(post["tempSave"] == ["false"] for post in self.posts), 1)

    def test_later_non_write_failure_is_not_submission_unknown(self):
        self.ai.answer.side_effect = [{"answer": "B"}, ChaoxingError("第二题读取失败")]
        result = self.run_exam()
        self.assertEqual(result["status"], "error")
        self.assertIn("第二题读取失败", result["message"])
        self.assertEqual(len(self.posts), 1)

    def test_already_answered_paper_needs_no_ai_or_save(self):
        self.answers = {"101": "A", "102": "AC", "103": "true", "104": ["甲", "乙"], "105": "已答"}
        self.assertEqual(self.run_exam()["status"], "submitted")
        self.ai.answer.assert_not_called()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["tempSave"], ["false"])

    def test_expiry_during_ai_stops_before_any_save(self):
        def expire(q, **kw):
            self.runner.deadline = time.monotonic() - 1
            return {"answer": "B", "explanation": ""}
        self.ai.answer.side_effect = expire
        with self.assertRaises(ExamNeedsUser):
            self.run_exam()
        self.assertEqual(self.posts, [])

    def test_exam_tab_selection_confirmation_and_mobile_layout(self):
        from playwright.sync_api import expect, sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            mock = (STATIC / "mock.js").read_text().replace(
                'if (path.startsWith("/api/platforms/cx/exams"))',
                'if (path.startsWith("/api/platforms/cx/exams") && globalThis.failExamRefresh) throw new Error("模拟刷新失败");\n'
                '  if (path.startsWith("/api/platforms/cx/exams"))')
            page.route("**/mock.js", lambda route: route.fulfill(body=mock, content_type="text/javascript"))
            page.goto(self.base + "/?mock#/course/cx/cx-1/exam")
            exam_tab = page.get_by_role("tab", name=re.compile(r"^考试"))
            expect(exam_tab).to_have_attribute("aria-selected", "true")
            expect(exam_tab.locator(".n")).to_have_text("1")
            page.keyboard.press("Meta+k")
            finder = page.locator("[data-overlay] input")
            finder.fill("期中考试")
            expect(page.locator(".prow", has_text="期中考试")).to_be_visible()
            page.locator(".prow", has_text="期中考试").click()
            expect(page).to_have_url(re.compile(r"#/course/cx/cx-1/exam$"))
            expect(page.locator("[data-paper]")).to_have_count(3)
            expect(page.locator("[data-paper].on")).to_have_count(0)
            expect(page.locator("[data-pick-all]")).to_have_count(0)
            expect(page.locator("[data-submit]")).to_be_disabled()
            page.locator('[data-paper="exam-2"]').click(force=True)
            expect(page.locator("[data-submit]")).to_be_disabled()
            page.locator('[data-paper="exam-1"]').click()
            expect(page.locator("[data-save]")).to_be_enabled()
            page.get_by_role("tab", name="答题", exact=True).click()
            expect(page.locator('[data-paper="work-a"]')).to_be_visible()
            page.locator('[data-paper="work-a"]').click()
            exam_tab.click()
            expect(page.locator("[data-paper].on")).to_have_count(1)
            expect(page.locator(".dock .info")).to_contain_text("已选 1 场")
            page.evaluate("globalThis.failExamRefresh = true")
            page.get_by_role("button", name="刷新考试列表").click()
            expect(page.get_by_text("模拟刷新失败", exact=False)).to_be_visible()
            expect(page.locator("[data-paper]")).to_have_count(0)
            page.evaluate("globalThis.failExamRefresh = false")
            page.locator("[data-papers-retry]").click()
            expect(page.locator("[data-paper].on")).to_have_count(1)
            page.set_viewport_size({"width": 390, "height": 844})
            expect(page.locator("[data-submit]")).to_be_visible()
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
            page.locator("[data-save]").click()
            expect(page.locator("[data-save]")).to_have_class("btn armed")
            expect(page.locator("[data-save]")).to_have_text("确认开始考试并保存答案")
            page.locator("[data-save]").click()
            expect(page.get_by_text("正在考试", exact=False).first).to_be_visible()
            self.assertFalse(errors, errors)
            browser.close()


if __name__ == "__main__":
    unittest.main()
