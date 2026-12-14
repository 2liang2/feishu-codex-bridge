"""The answer must return to the one live Codex request that issued it."""

import asyncio
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from feishu_codex_bridge.codex import CodexClient, CodexError
from feishu_codex_bridge.questions import AnswerError, answers_from_form, parse_questions, text_fields


CHOICE = {"id": "color", "header": "颜色", "question": "使用哪种颜色？",
          "options": [{"label": "蓝色", "description": "海洋"}, {"label": "绿色", "description": "森林"}]}
OPEN = {"id": "title", "header": "标题", "question": "主标题？", "options": None}


def prompt(request_id=0, turn_id="turn", items=None):
    return {
        "id": request_id, "method": "item/tool/requestUserInput",
        "params": {"threadId": "t", "turnId": turn_id, "itemId": f"call-{request_id}",
                   "questions": [CHOICE, OPEN] if items is None else items, "isBlocking": False},
    }


def resolved(request_id=0):
    return {"method": "serverRequest/resolved", "params": {"threadId": "t", "requestId": request_id}}


def completed():
    return {"method": "turn/completed", "params": {"threadId": "t", "turn": {
        "id": "turn", "status": "completed", "items": [{"type": "agentMessage", "text": "完成"}],
    }}}


def async_item(**updates):
    item = {"type": "agentMessage", "delivery": "async", "phase": "final_answer", "id": "call-q",
            "text": "问题元数据", "questions": [{"title": "用什么颜色？", "options": ["蓝色", "绿色"]}], **updates}
    return {"method": "item/completed", "params": {"threadId": "t", "turnId": "turn", "item": item}}


class QuestionTests(unittest.TestCase):
    def test_unsupported_sets_are_never_partially_forwarded(self):
        for invalid in (
            None, {}, {**OPEN, "isSecret": True}, {**OPEN, "options": [None]},
            {**OPEN, "options": [{"label": "Accept"}, {"label": "Decline"}, {"label": "Cancel"}]},
            {**OPEN, "question": " "}, {**OPEN, "options": [{"label": "a"}, {"label": "a"}]},
            {**OPEN, "id": "codex-mcp-conversation-grant-id"}, {**OPEN, "id": "skill_mcp_dependency_install"},
            {**OPEN, "id": "mcp_tool_call_approval_123"}, CHOICE,
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(parse_questions([CHOICE, invalid]), ())

    def test_validate_all_fields_before_returning_original_labels(self):
        questions = parse_questions([CHOICE, OPEN])
        for fields in (
            {}, {"choice_0": "0"}, {"text_0": "黄", "text_1": "X"}, {"choice_0": "2", "text_1": "X"},
            {"choice_0": "-1", "text_1": "X"}, {"choice_0": "1", "text_1": "X", "text_2": "Y"},
            {"choice_0": "0", "text_1": "a" * 1001}, {"choice_0": "0", "text_1": "  "},
        ):
            with self.subTest(fields=fields), self.assertRaises(AnswerError):
                answers_from_form(questions, fields)
        self.assertEqual(answers_from_form(questions, text_fields(questions, "2\n我的标题")),
                         {"color": "绿色", "title": "我的标题"})
        other = parse_questions([{**CHOICE, "isOther": True}])
        self.assertEqual(answers_from_form(other, {"choice_0": "0", "text_0": " 自填 "}), {"color": "自填"})
        with self.assertRaises(AnswerError):
            text_fields(other, "0")


class QuestionRpcTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = CodexClient(["unused"], turn_timeout=2)
        self.client._write = AsyncMock()
        self.offered = []

    async def start(self, *early):
        async def start_turn(method, params):
            self.assertEqual(method, "turn/start")
            for event in early:
                await self.client._dispatch(event)
            return {"turn": {"id": "turn"}}

        self.client._request = AsyncMock(side_effect=start_turn)
        started = asyncio.Event()
        task = asyncio.create_task(self.client._run_turn("t", "测试", on_question=self.offered.append, started=started))
        await asyncio.wait_for(started.wait(), 1)
        return task

    async def test_only_current_turn_gets_the_question_and_replies_once_on_original_connection(self):
        task = await self.start(prompt("unrelated", "other"), prompt(), prompt())
        await self.client._dispatch(prompt("also-foreign", "other"))
        self.client._write.assert_not_called()
        request, = self.offered
        with self.assertRaises(AnswerError):
            await request.submit({"choice_0": "0"})
        self.assertTrue(request.active)
        submitted = asyncio.Event()
        release = asyncio.Event()

        async def write(response):
            submitted.set()
            await release.wait()
            await self.client._dispatch(resolved())

        self.client._write.side_effect = write
        answer = asyncio.create_task(request.submit({"choice_0": "1", "text_1": "浪花"}))
        await asyncio.wait_for(submitted.wait(), 1)
        with self.assertRaises(AnswerError):
            await request.submit(None)
        release.set()
        await answer
        self.client._write.assert_awaited_once_with({"id": 0, "result": {"answers": {
            "color": {"answers": ["绿色"]}, "title": {"answers": ["浪花"]},
        }}})
        await self.client._dispatch(completed())
        self.assertEqual(await task, "完成")

    async def test_early_resolution_and_decline_during_buffer_drain(self):
        async def resolve_while_writing(response):
            await self.client._dispatch(resolved(response["id"]))

        self.client._write.side_effect = resolve_while_writing
        approval = {**prompt("a"), "method": "item/commandExecution/requestApproval"}
        task = await self.start(prompt(2), resolved(2), approval, prompt(3), completed())
        self.assertIn("完成", await task)
        self.client._write.assert_awaited_once_with({"id": "a", "result": {"decision": "decline"}})
        request, = self.offered
        self.assertFalse(request.active)

    async def test_cancel_uses_empty_response_without_interrupting(self):
        task = await self.start(prompt("rpc"))
        await self.offered[0].submit(None)
        self.client._write.assert_awaited_once_with({"id": "rpc", "result": {"answers": {}}})
        await self.client._dispatch(completed())
        self.assertEqual(await task, "完成")

    async def test_other_client_resolved_and_disconnect_expire_only_matching_questions(self):
        task = await self.start(prompt("first"), prompt("second"))
        await self.client._dispatch(resolved("first"))
        first, second = self.offered
        self.assertFalse(first.active)
        self.assertTrue(second.active)

        async def disconnect():
            yield b"\n"

        await self.client._read(disconnect())
        with self.assertRaises(CodexError):
            await task
        with self.assertRaises(AnswerError):
            await second.submit(None)
        self.client._write.assert_not_called()

    async def test_no_subscription_no_answer_and_no_forwarding_sensitive_input(self):
        await self.client._dispatch(prompt())
        self.client._write.assert_not_called()
        task = await self.start(prompt(items=[{**OPEN, "isSecret": True}]))
        self.assertEqual(self.offered, [])
        self.assertIn("error", self.client._write.await_args.args[0])
        await self.client._dispatch(completed())
        self.assertIn("需要审批或输入", await task)

    async def test_async_reply_is_structured_turn_bound_and_never_sent_twice(self):
        task = await self.start(async_item(), async_item())
        self.client._request = AsyncMock(return_value={"turnId": "turn"})
        request, = self.offered
        await request.submit({"text_0": "靛蓝"})
        method, params = self.client._request.await_args.args
        self.assertEqual((method, params["threadId"], params["expectedTurnId"]), ("turn/steer", "t", "turn"))
        value = json.loads(params["input"][0]["text"].splitlines()[1])[0]
        self.assertEqual(json.loads(value["questionItemId"]), ["request_user_input_async", "call-q", 0])
        self.assertEqual(value["answer"], "靛蓝")
        await self.client._dispatch(completed())
        self.assertEqual(await task, "完成")
        self.client._write.assert_not_called()

    async def test_async_hidden_cancelled_answered_or_ended(self):
        task = await self.start(
            async_item(id="hidden", moderation={"display": {"mode": "hide"}}),
            async_item(id="cancel"), async_item(id="answered"), async_item(id="late"),
        )
        cancel, answered, late = self.offered
        await cancel.submit(None)
        await self.client._dispatch(async_item(type="userMessage", content=[{
            "type": "text", "text": '<send_user_message_question_reply>\n'
            '[{"questionItemId":"answered","question":"色彩","answer":"蓝色"}]\n</send_user_message_question_reply>',
        }]))
        self.assertFalse(answered.active)
        await self.client._dispatch(completed())
        result = await task
        self.assertFalse(late.active)
        self.assertEqual(result.count("用什么颜色？"), 1)
        self.assertNotIn("问题元数据", result)
        self.client._request.assert_awaited_once()
        self.client._write.assert_not_called()

    async def test_new_chat_enables_questions_without_changing_global_config(self):
        self.client._request = AsyncMock(return_value={"thread": {"id": "t", "ephemeral": False}})
        self.client._run_turn = AsyncMock(return_value="OK")
        self.client._unsubscribe = AsyncMock()
        await self.client.create(Path("."), "问我", on_question=self.offered.append)
        self.assertEqual(self.client._request.await_args.args[1]["config"], {"features.default_mode_request_user_input": True})
        self.assertEqual(self.client._run_turn.await_args.kwargs["on_question"], self.offered.append)

    async def test_explicit_desktop_request_only_handles_replayed_input_for_confirmed_turn(self):
        self.client.socket_path = Path("unused")
        reader = CodexClient([])
        reader._thread_state = AsyncMock(return_value="waitingOnUserInput")
        reader.active_turn_id = AsyncMock(return_value="turn")
        reader._write = AsyncMock()
        reader._unsubscribe = AsyncMock()

        async def replay(method, params):
            self.assertEqual((method, params), ("thread/resume", {"threadId": "t", "excludeTurns": True}))
            await reader._dispatch({**prompt(2), "method": "item/fileChange/requestApproval"})
            await reader._dispatch(prompt(3, items=[{**OPEN, "isSecret": True}]))
            await reader._dispatch(prompt(4, "other"))
            await reader._dispatch(prompt(5))
            return {"thread": {"id": "t", "status": {"type": "active", "activeFlags": ["waitingOnUserInput"]}}}

        reader._request_connected = AsyncMock(side_effect=replay)
        with patch("feishu_codex_bridge.codex.CodexClient") as conn:
            conn.return_value.__aenter__.return_value = reader
            with self.assertRaises(CodexError):
                await self.client.replay_question("t", "stale", self.offered.append)
            reader._request_connected.assert_not_called()
            ready = asyncio.get_running_loop().create_future()
            task = asyncio.create_task(self.client.replay_question("t", "turn", ready.set_result))
            question = await asyncio.wait_for(ready, 1)
            reader._write.assert_not_called()
            await reader._dispatch(resolved(5))
            await asyncio.wait_for(task, 1)
            self.assertFalse(question.active)
            reader._unsubscribe.assert_awaited_once_with("t")
            reader._write.assert_not_called()
