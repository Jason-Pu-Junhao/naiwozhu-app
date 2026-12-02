"""验证终端查询、提醒与云端诊断。外部服务与语音播放用测试替身。"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import URLError
from urllib.parse import urlsplit

import requests

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))

TEXT = "高数第三次作业我交了吗？"
ASSIGNMENT = {"id": 3, "name": "第３次作业"}
STATUS_PATH = "/api/canvas/assignment-status"


class SubmissionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class_patches = ExitStack()
        cls.addClassCleanup(class_patches.close)
        # 两端各有一个 config.py，先加载终端模块并恢复服务端的导入路径。
        with patch.object(sys, "path", [str(APP.parent / "terminal"), *sys.path]):
            import assistant
            import cloud_asr
            import cloud_error
            import llm

        cls.assistant, cls.llm = assistant, llm
        cls.cloud_asr, cls.cloud_error = cloud_asr, cloud_error
        terminal_config = sys.modules.pop("config")
        cls.addClassCleanup(sys.modules.__setitem__, "config", terminal_config)
        tmp = tempfile.TemporaryDirectory(prefix="naiwozhu-submission-")
        cls.addClassCleanup(tmp.cleanup)
        class_patches.enter_context(patch.dict(os.environ, {
            "NAIWOZHU_DATA_DIR": tmp.name, "CANVAS_TOKEN": "test-token",
        }))
        import server

        cls.server = server
        class_patches.enter_context(patch.object(server.config, "LOCAL_CFG",
                                                 str(Path(tmp.name) / "config.local.json")))
        class_patches.enter_context(patch.object(terminal_config, "LLM_API_KEY", "test-key"))
        class_patches.enter_context(patch.object(assistant, "TEXT_MODE", True))
        class_patches.enter_context(patch.object(assistant, "NO_TTS", True))

    def setUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        self.courses = [{"id": 1, "name": "高等数学 A"}, {"id": 2, "name": "大学物理"}]
        self.assignments = {1: [ASSIGNMENT], 2: []}
        self.canvas_calls = []
        self.backend_calls = []
        self.client = self.server.app.test_client()
        self.assistant._pending.clear()
        patches.enter_context(patch.object(requests.Session, "get", side_effect=self.canvas_get))
        patches.enter_context(patch("urllib.request.urlopen", side_effect=self.backend_open))
        response = {"intent": "submission_status", "kind": "deadline", "course": "高数",
                    "title_kw": "第三次作业"}
        self.model = patches.enter_context(patch.object(self.llm, "_post",
                                                        return_value=json.dumps(response)))

    def canvas_get(self, url, params, timeout):
        path = urlsplit(url).path
        self.canvas_calls.append(path)
        if path == "/api/v1/courses":
            items = self.courses
        else:
            course_id = int(path.split("/")[-2])
            self.assertEqual(params["include[]"], "submission")
            items = self.assignments[course_id]
            if isinstance(items, Exception):
                raise items
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(items).encode()
        return response

    def backend_open(self, req, timeout):
        url = urlsplit(req.full_url)
        self.backend_calls.append(url.path)
        response = self.client.open(url.path, query_string=url.query, method=req.method, data=req.data,
                                    content_type="application/json")
        self.assertEqual(response.status_code, 200)
        return io.BytesIO(response.data)

    def ask(self, text=TEXT):
        with redirect_stdout(io.StringIO()) as out:
            self.assistant.turn(text)
        return out.getvalue()

    def test_explicit_submission_states(self):
        for submission, expected in [
            ({"workflow_state": "submitted"}, "第３次作业已提交。"),
            ({"workflow_state": "unsubmitted"}, "第３次作业未提交。"),
            (None, "暂时无法确认第３次作业的提交状态。"),
            ({"workflow_state": "graded"}, "暂时无法确认第３次作业的提交状态。"),
            ({"workflow_state": "graded", "submitted_at": "2026-11-20T10:00:00Z"},
             "第３次作业已提交。"),
        ]:
            with self.subTest(submission=submission):
                self.assignments[1] = [dict(ASSIGNMENT, submission=submission)]
                self.assertIn(expected, self.ask())
        self.assertEqual(self.backend_calls, [STATUS_PATH] * 5)
        self.assertNotIn("/api/v1/courses/2/assignments", self.canvas_calls)
        self.assertEqual(self.model.call_args.args[0]["messages"][-1]["content"], TEXT)

    def test_multiple_matches_wait_for_choice(self):
        self.assignments[1] = [
            dict(ASSIGNMENT, due_at="2026-11-20T10:00:00Z",
                 submission={"workflow_state": "submitted"}),
            dict(ASSIGNMENT, id=4, due_at="2026-11-21T10:00:00Z",
                 submission={"workflow_state": "unsubmitted"}),
        ]
        output = self.ask()
        for phrase in ("找到两条", "第一条", "第二条", "高等数学 A", "截止"):
            self.assertIn(phrase, output)
        self.assertNotIn("已提交", output)
        self.assertNotIn("未提交", output)
        self.assertIn("第几条", self.ask("第九条"))
        self.assertIn("未提交", self.ask("选第二条。"))
        self.assertEqual(self.backend_calls, [STATUS_PATH])
        self.model.assert_called_once()

    def test_new_question_while_choosing_is_not_cancelled(self):
        self.assignments[1] = [ASSIGNMENT, dict(ASSIGNMENT, id=4)]
        self.assertIn("找到两条", self.ask())
        self.model.return_value = '{"intent":"query","kind":"deadline","range":"all"}'
        self.server.store.set_demo(True)
        self.addCleanup(self.server.store.set_demo, False)
        self.assertIn("你有四个作业没交", self.ask("那还有哪些作业没交？不是高数的也算。"))
        self.assertEqual(self.backend_calls, [STATUS_PATH, "/api/query"])

    def test_choose_and_cancel_with_conversational_replies(self):
        self.assignments[1] = [
            dict(ASSIGNMENT, submission={"workflow_state": "unsubmitted"}),
            dict(ASSIGNMENT, id=4, submission={"workflow_state": "submitted"}),
        ]
        self.assertIn("找到两条", self.ask())
        self.assertIn("已提交", self.ask("我选第二条吧。"))
        self.assertIn("找到两条", self.ask())
        self.assertIn("取消", self.ask("不用了。"))
        self.assertEqual(self.backend_calls, [STATUS_PATH, STATUS_PATH])

    def test_short_ordinal_does_not_match_a_longer_number(self):
        self.model.return_value = '{"intent":"submission_status","course":"高数","title_kw":"第三"}'
        self.assignments[1] = [
            dict(ASSIGNMENT, submission={"workflow_state": "submitted"}),
            dict(ASSIGNMENT, id=30, name="第３０次作业",
                 submission={"workflow_state": "unsubmitted"}),
        ]
        self.assertIn("第３次作业已提交", self.ask("高数第三个我交了吗？"))
        self.assertFalse(self.assistant._pending)

    def test_canvas_unavailable(self):
        self.courses.append({"id": 3, "name": "高等数学 B"})
        self.assignments[3] = requests.ConnectionError("offline")
        self.assertIn("暂时无法确认", self.ask())

    def test_backend_unavailable(self):
        with patch("urllib.request.urlopen", side_effect=URLError("offline")):
            self.assertIn("暂时无法确认", self.ask())

    def test_malformed_backend_reply_reports_unknown(self):
        for body in (
            [],
            {"ok": False, "status": "submitted"},
            {"ok": True, "status": "submitted"},
            {"ok": True, "status": "unknown", "assignment": "invalid"},
            {"ok": True, "status": "ambiguous", "candidates": []},
            {"ok": True, "status": "ambiguous", "candidates": [{}, {}]},
        ):
            with self.subTest(body=body):
                with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(body).encode())):
                    self.assertIn("暂时无法确认第三次作业的提交状态", self.ask())
                self.assertFalse(self.assistant._pending)

    def test_no_match(self):
        self.assignments[1] = [dict(ASSIGNMENT, name="第四次作业")]
        self.assertIn("没找到", self.ask())

    def test_missing_title(self):
        self.model.return_value = '{"intent":"submission_status","course":"高数"}'
        self.assertIn("课程名和作业名", self.ask())
        self.assertEqual(self.backend_calls, [])
        self.assertEqual(self.client.post(STATUS_PATH, json=["高数"]).status_code, 400)

    def test_demo_does_not_contact_canvas(self):
        self.server.store.set_demo(True)
        self.addCleanup(self.server.store.set_demo, False)
        self.assertIn("暂时无法确认", self.ask())
        self.assertEqual(self.canvas_calls, [])

    def test_due_list_still_uses_regular_query(self):
        self.server.store.set_demo(True)
        self.addCleanup(self.server.store.set_demo, False)
        self.model.return_value = '{"intent":"query","kind":"deadline","range":"all"}'
        self.assertIn("你有四个作业没交", self.ask("我还有哪些作业没交？"))
        self.assertEqual(self.backend_calls, ["/api/query"])

    def test_canvas_without_a_snapshot_is_not_an_empty_ddl_list(self):
        self.model.return_value = '{"intent":"query","kind":"deadline","range":"all"}'
        spoken = self.ask("我还有哪些作业没交？")
        self.assertIn("暂时无法查询作业数据", spoken)
        self.assertNotIn("没有作业", spoken)

    def test_cloud_errors_emit_sanitized_diagnostics(self):
        self.model.side_effect = self.llm.LLMError("sensitive upstream data", "rate_limited")
        with patch.object(self.cloud_error, "on_cloud_error") as callback:
            self.assertIn("模型那边没响应", self.ask())
            event = callback.call_args.args[0]
            self.assertEqual(set(event), {"source", "code", "occurred_at", "retryable"})
            self.assertEqual((event["source"], event["code"], event["retryable"]),
                             ("llm", "rate_limited", True))
            provider = self.cloud_asr.config.CLOUD_ASR_PROVIDER
            cloud = Mock(side_effect=TimeoutError("raw upstream text"))
            with patch.dict(self.cloud_asr._PROVIDERS, {provider: cloud}):
                self.assertIsNone(self.cloud_asr.transcribe(b""))
            self.assertEqual(callback.call_args.args[0]["code"], "timeout")
            self.assertEqual(callback.call_args.args[0]["source"], "asr")

    def test_soon_reminders_deduplicate_and_play_the_next_batch(self):
        assistant = self.assistant
        assistant._spoken.clear()
        assistant._soon_spoken.clear()
        self.addCleanup(assistant._spoken.clear)
        self.addCleanup(assistant._soon_spoken.clear)
        now = datetime.now(timezone.utc)
        for i in range(4):
            item = self.server.store.add_manual("日程", f"短期事项{i}",
                                                start=now + timedelta(minutes=10+i))
            self.addCleanup(self.server.store.delete_manual, item["id"])
        with patch.object(assistant, "say") as say:
            assistant.poll_reminders()
            assistant.poll_reminders()
            assistant.poll_reminders()
        calls = [call.args[0] for call in say.call_args_list]
        for i in range(4):
            self.assertEqual(sum(f"短期事项{i}" in text for text in calls), 1, calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
