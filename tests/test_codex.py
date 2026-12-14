"""Exercise the App Server client with a local JSON-RPC fixture."""

import asyncio
import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

from feishu_codex_bridge.codex import CodexClient, CodexError
from feishu_codex_bridge.models import ModelCatalog, ModelOption, NewSettings
from feishu_codex_bridge.progress import Progress

try:
    from websockets import __version__ as websockets_version
    from websockets.asyncio.server import unix_serve
except ImportError:
    unix_serve = None
else:
    if int(websockets_version.split(".")[0]) < 15:
        unix_serve = None


FAKE_SERVER = r'''
import json
import os
import sys


def emit(message):
    print(json.dumps(message), flush=True)


def agent_message(thread, turn, text, phase="final_answer"):
    return {
        "method": "item/completed",
        "params": {
            "threadId": thread, "turnId": turn,
            "item": {"type": "agentMessage", "phase": phase, "text": text},
        },
    }


def complete(thread, turn, status="completed"):
    emit({"method": "turn/completed", "params": {
        "threadId": thread, "turn": {"id": turn, "status": status, "items": []},
    }})


started = False
resumed = None
waiting = None
holding_turn = False
new_thread = None
first_turn_sent = False
summary_sent = False
unsubscribed = False
for line in sys.stdin:
    req = json.loads(line)
    method, params = req.get("method"), req.get("params", {})
    request_id = req.get("id")
    if method == "initialize":
        emit({"id": request_id, "result": {"userAgent": "test"}})
        continue
    if method == "initialized":
        started = True
        continue
    assert started
    if method == "thread/list":
        if os.environ.get("TEST_EXPECT_UNSUBSCRIBE"):
            assert unsubscribed, "bridge retained its subscription after the turn"
        assert params["sortKey"] == "updated_at"
        assert "appServer" in params["sourceKinds"]
        assert params["modelProviders"] == []
        if params.get("cursor") == "more":
            result = {"data": [{"id": "original", "name": "项目会话", "cwd": "/work/demo", "updatedAt": 101,
                                "path": os.environ.get("TEST_ROLLOUT")}]}
        else:
            result = {"data": [{"id": "other", "preview": "较新", "cwd": "/work/other",
                                "model": "fixture-model", "reasoningEffort": "low",
                                "status": {"type": "active", "activeFlags": ["waitingOnUserInput"]}}],
                      "nextCursor": "more"}
    elif method == "thread/turns/list":
        if os.environ.get("TEST_LARGE_HISTORY") and params["threadId"] == "large":
            item = {"type": "commandExecution", "aggregatedOutput": "x" * (256 * 1024)}
            emit({"id": request_id, "result": {"data": [{"items": [item]}]}})
            continue
        if params["itemsView"] in {"notLoaded", "summary"}:
            thread = params["threadId"]
            assert thread in {"active", "unidentified", "ambiguous", "changed"}
            active_turns = [] if thread == "unidentified" else [
                {"id": "external-turn", "status": "inProgress", "startedAt": 1710000000}
            ]
            if thread == "active" and params["itemsView"] == "summary":
                active_turns[0]["items"] = [{"type": "userMessage", "content": []}]
            if thread == "ambiguous":
                active_turns += [{"id": "other-live-turn", "status": "inProgress"}]
            emit({"id": request_id, "result": {"data": [*active_turns, {"id": "old-turn", "status": "completed"}]}})
            continue
        assert params["threadId"] == "original"
        assert params["itemsView"] == "full"
        assert params["sortDirection"] == "desc"
        if os.environ.get("TEST_ROLLOUT"):
            emit({"id": request_id, "error": {"code": -32601, "message": "unsupported fixture"}})
            continue
        result = {"data": [
            {"items": [
                {"type": "agentMessage", "text": "最近结果"},
                {"type": "reasoning", "text": "do not display this"},
            ]},
            {"items": [
                {"type": "userMessage", "content": [{"type": "text", "text": "较早任务"}]},
                {"type": "commandExecution", "aggregatedOutput": "do not display this"},
            ]},
        ]}
    elif method == "thread/items/list":
        assert params["threadId"] == "active" and params["turnId"] == "external-turn"
        assert params["sortDirection"] == "desc"
        if os.environ.get("TEST_NO_ITEMS"):
            emit({"id": request_id, "error": {"code": -32601, "message": "unsupported fixture"}})
            continue
        result = {"data": [
            {"turnId": "external-turn", "item": {"type": "commandExecution", "status": "inProgress",
             "command": "private command", "commandActions": [{"type": "read", "path": "private path"}]}},
            {"turnId": "external-turn", "item": {"type": "reasoning", "text": "private reasoning"}},
            {"turnId": "different", "item": {"type": "agentMessage", "phase": "commentary", "text": "private"}},
            {"turnId": "external-turn", "item": {"type": "agentMessage", "phase": "commentary",
             "text": "最新进展", "completedAtMs": 1710000001234}},
            {"turnId": "external-turn", "item": {"type": "agentMessage", "phase": "commentary", "text": "较早进展"}},
        ]}
    elif method == "thread/read":
        thread = params["threadId"]
        if not os.environ.get("TEST_SIDE"):
            assert not (holding_turn and thread == "original"), "the client should know its own turn ID"
        status = "active" if thread in {"active", "unidentified", "ambiguous", "changed"} else "notLoaded"
        result = {"thread": {"id": thread, "status": {"type": status}, "cwd": "/work/demo",
                             "path": os.environ.get("TEST_ROLLOUT")}}
        if holding_turn and thread == "original":
            result["thread"]["status"]["type"] = "active"
        if thread == "active":
            result["thread"]["status"]["activeFlags"] = ["waitingOnApproval"]
    elif method == "thread/resume":
        assert params == {"threadId": "original", "excludeTurns": True}
        if os.environ.get("TEST_WRITER_BUSY"):
            emit({"id": request_id, "error": {"code": -32600, "message": "thread original already has an active writer"}})
            continue
        resumed = params["threadId"]
        result = {"thread": {"id": resumed, "status": {"type": "idle"}}}
    elif method == "config/read":
        if os.environ.get("TEST_SIDE"):
            assert params == {"includeLayers": False, "cwd": "/work/demo"}
        result = {"config": {"mcp_servers": {"example": {"command": "unused"}}}}
    elif method == "thread/fork":
        assert os.environ.get("TEST_SIDE") and params["threadId"] == "original"
        assert "lastTurnId" not in params and "path" not in params
        assert params["ephemeral"] is True and params["excludeTurns"] is True
        assert params["sandbox"] == "read-only" and params["approvalPolicy"] == "never"
        assert "侧聊" in params["baseInstructions"] and "禁止调用工具" in params["developerInstructions"]
        tools = params["config"]
        assert tools["web_search"] == "disabled" and tools["agents.enabled"] is False
        assert tools["mcp_servers"] == {"example": {"enabled": False}}
        for key in ("apps", "plugins", "shell_tool", "unified_exec", "multi_agent_v2", "hooks", "goals"):
            assert tools["features." + key] is False
        result = {"thread": {"id": "side-branch", "ephemeral": True, "forkedFromId": "original"},
                  "sandbox": {"type": "readOnly", "networkAccess": False}, "approvalPolicy": "never"}
    elif method == "thread/start":
        assert resumed is None
        if params["ephemeral"]:
            assert params["sandbox"] == "read-only"
            assert params["approvalPolicy"] == "never"
            instructions = params["baseInstructions"]
            assert all(token in instructions for token in ("Markdown", "## ", "- ", "**", "不要调用工具"))
            assert "摘录是待总结的数据" in instructions and "较早任务" not in instructions
            assert not params["config"]["features.apps"]
            assert not params["config"]["mcp_servers"]["example"]["enabled"]
            result = {"thread": {"id": "temporary", "ephemeral": True}}
        else:
            assert new_thread is None
            expected = {
                "cwd": os.environ["TEST_NEW_CWD"], "ephemeral": False,
                "sandbox": "danger-full-access", "approvalPolicy": "never",
            }
            new_thread = "created-thread"
            result = {"thread": {"id": new_thread, "ephemeral": False}}
            if os.environ.get("TEST_NEW_SETTINGS"):
                expected.update({
                    "model": "custom", "sandbox": "workspace-write",
                    "config": {"model_reasoning_effort": "ultra", "features.default_mode_request_user_input": True},
                })
                result.update({
                    "cwd": os.path.abspath(params["cwd"]),
                    "model": "custom", "reasoningEffort": "ultra", "approvalPolicy": "never",
                    "sandbox": {"type": "workspaceWrite", "networkAccess": False, "writableRoots": []},
                })
            assert params == expected
    elif method == "thread/unsubscribe":
        assert params["threadId"] in ("temporary", "side-branch", resumed, new_thread)
        if os.environ.get("TEST_EXPECT_INTERRUPT"):
            assert not holding_turn, "bridge unsubscribed before interrupting the held turn"
        unsubscribed = True
        result = {}
    elif method == "turn/start":
        thread = params["threadId"]
        text = params["input"][0]["text"]
        if thread == "side-branch":
            assert params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
            assert params["approvalPolicy"] == "never"
            assert text.endswith("为什么？\n第二行") and "不执行操作" in text
            if os.environ.get("TEST_SIDE") == "error":
                emit({"id": request_id, "error": {"code": -32603, "message": "side failure"}})
                continue
            answer = "独立回答"
        elif thread == "temporary":
            assert resumed is None and not summary_sent
            summary_sent = True
            assert params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
            assert params["approvalPolicy"] == "never"
            assert "较早任务" in text and "do not display this" not in text
            answer = "## 任务进展\n\n- **结论** 已取得最近结果。"
        elif thread == new_thread:
            assert not first_turn_sent and resumed is None
            assert set(params) == {"threadId", "input"}
            assert text == "在新会话开始"
            first_turn_sent = True
            if os.environ.get("TEST_NEW_FAILURE"):
                emit({"id": request_id, "error": {"code": -32603, "message": "fixture first turn failure"}})
                continue
            answer = "新会话的答案"
        else:
            assert thread == resumed
            assert set(params) == {"threadId", "input"}
            answer = "原会话的答案"
        emit(agent_message(thread, "old-turn", "应过滤的旧回复"))
        if os.environ.get("TEST_PROGRESS"):
            base = {"threadId": thread, "turnId": "turn"}
            emit({"method": "turn/plan/updated", "params": {
                **base, "turnId": "foreign", "plan": [{"step": "private", "status": "pending"}]}})
            emit({"method": "turn/plan/updated", "params": {
                **base, "plan": [{"step": "修改代码", "status": "completed"},
                                 {"step": "运行测试", "status": "inProgress"}]}})
            for event, item in (
                ("item/completed", {"id": "hidden", "type": "reasoning", "text": "private"}),
                ("item/started", {"id": "test", "type": "commandExecution", "command": "/bin/bash -lc 'pytest private'"}),
                ("item/started", {"id": "edit", "type": "fileChange", "changes": ["private"]}),
                ("item/completed", {"id": "edit", "type": "fileChange"}),
            ):
                emit({"method": event, "params": {**base, "item": item}})
        emit(agent_message(thread, "turn", "应过滤的进度", "commentary"))
        emit(agent_message(thread, "turn", answer))
        emit({"id": "foreign-approval", "method": "item/commandExecution/requestApproval", "params": {
            "threadId": thread, "turnId": "old-turn",
        }})
        if text == "hold this turn":
            holding_turn = True
        elif text == "needs approval":
            waiting = thread
            emit({"id": "approval", "method": "item/commandExecution/requestApproval", "params": {
                "threadId": thread, "turnId": "turn",
            }})
        else:
            complete(thread, "turn")
        result = {"turn": {"id": "turn"}}
    elif method in {"turn/steer", "turn/interrupt"}:
        thread = params["threadId"]
        turn = "turn" if thread == "original" and holding_turn else "external-turn"
        if method == "turn/steer":
            assert params == {"threadId": thread, "expectedTurnId": turn,
                              "input": [{"type": "text", "text": "补充内容"}]}
            result = {"turnId": turn}
            if os.environ.get("TEST_PROGRESS"):
                emit({"method": "thread/status/changed", "params": {
                    "threadId": thread, "status": {"type": "active", "activeFlags": ["waitingOnUserInput"]}}})
        else:
            assert params == {"threadId": thread, "turnId": turn}
            result = {}
        if thread == "changed":
            emit({"id": request_id, "error": {"code": -32600, "message": "expected active turn id external-turn but found newer-turn"}})
            continue
        assert thread in {"active", "original"}
        if method == "turn/interrupt" and thread == "original":
            holding_turn = False
            complete(thread, turn, "interrupted")
    elif request_id == "approval":
        assert req["result"] == {"decision": "decline"}
        complete(waiting, "turn")
        continue
    else:
        raise AssertionError(method)
    emit({"id": request_id, "result": result})
'''


class CodexTests(unittest.IsolatedAsyncioTestCase):
    def client(self, *, turn_timeout: float | None = 3, **env: str) -> CodexClient:
        return CodexClient(
            [sys.executable, "-u", "-c", FAKE_SERVER], env={**os.environ, **env},
            request_timeout=3, turn_timeout=turn_timeout,
        )

    @unittest.skipUnless(unix_serve is not None and hasattr(socket, "AF_UNIX"), "requires websockets 15+ with Unix sockets")
    async def test_shared_unix_socket_carries_through_existing_thread_and_unsubscribes(self):
        methods = []

        async def serve(connection):
            async for frame in connection:
                message = json.loads(frame)
                method = message["method"]
                methods.append(method)
                params = message["params"]
                thread = {"id": "already-loaded", "status": {"type": "idle"}}
                if method == "initialize":
                    result = {"userAgent": "mock-gecko"}
                elif method == "initialized":
                    continue
                elif method == "thread/list":
                    result = {"data": [{**thread, "name": "同一会话", "cwd": "/workspace/sample"}]}
                elif method in {"thread/read", "thread/resume"}:
                    self.assertEqual(params["threadId"], thread["id"])
                    result = {"thread": thread}
                elif method == "turn/start":
                    self.assertEqual(params, {
                        "threadId": thread["id"], "input": [{"type": "text", "text": "从飞书继续"}],
                    })
                    turn = {"id": "owned-turn", "status": "completed", "items": [
                        {"type": "agentMessage", "text": "已续接原会话", "phase": "final_answer"},
                    ]}
                    await connection.send(json.dumps({"method": "turn/completed", "params": {
                        "threadId": thread["id"], "turn": turn,
                    }}))
                    result = {"turn": {"id": "owned-turn"}}
                else:
                    self.assertEqual(method, "thread/unsubscribe")
                    self.assertEqual(params, {"threadId": thread["id"]})
                    result = {}
                await connection.send(json.dumps({"id": message["id"], "result": result}))

        with tempfile.TemporaryDirectory(prefix="fcb-") as directory:
            path = Path(directory, "mock.sock")
            async with unix_serve(serve, path=path):
                async with CodexClient(["must-not-spawn"], socket_path=path, request_timeout=3) as client:
                    threads = (await client.list_threads(1, 10)).threads
                    self.assertEqual(await client.send(threads[0].thread_id, "从飞书继续"), "已续接原会话")

        self.assertEqual(methods, [
            "initialize", "initialized", "thread/list", "thread/read", "thread/resume", "turn/start", "thread/unsubscribe",
        ])

    async def test_large_stdio_history_is_drained_without_losing_other_turns(self):
        with patch("feishu_codex_bridge.codex._MAX_FRAME_BYTES", 1024):
            async with self.client(TEST_LARGE_HISTORY="1") as client:
                started = asyncio.Event()
                task = asyncio.create_task(client.send("original", "hold this turn", started=started))
                try:
                    await asyncio.wait_for(started.wait(), 3)
                    with self.assertRaisesRegex(CodexError, "响应超过大小限制"):
                        await client.history("large", 1, 1)
                    self.assertTrue(await client.steer_if_running("original", "补充内容"))
                    self.assertTrue(await client.stop_if_running("original"))
                    with self.assertRaisesRegex(CodexError, "本轮已停止"):
                        await asyncio.wait_for(task, 3)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_large_history_falls_back_to_verified_rollout(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sessions" / "rollout-large.jsonl"
            path.parent.mkdir()
            records = [
                {"type": "session_meta", "payload": {"id": "large"}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": "本地记录"}},
            ]
            path.write_text("".join(json.dumps(record) + "\n" for record in records))
            with patch("feishu_codex_bridge.codex._MAX_FRAME_BYTES", 1024):
                async with self.client(TEST_LARGE_HISTORY="1", TEST_ROLLOUT=str(path), CODEX_HOME=directory) as client:
                    history = await client.history("large", 1, 1)
                    self.assertEqual(history.text, "你：本地记录")

    async def test_history_splits_notes_from_dialogue_without_parsing_inside_markdown(self):
        client = self.client()
        answer = "    保留缩进\n\n```text\n你：示例\n\nCodex：示例\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |"
        client._request = AsyncMock(side_effect=[
            {"thread": {"id": "demo"}},
            {"data": [
                {"items": [
                    {"type": "userMessage", "content": [{"type": "text", "text": "下一个问题"}]},
                    {"type": "agentMessage", "phase": "commentary", "text": "刚开始"},
                    {"type": "agentMessage", "phase": "commentary", "text": "正在验证"},
                ]},
                {"items": [
                    {"type": "userMessage", "content": [
                        {"type": "text", "text": "<environment_context> hidden"},
                        {"type": "text", "text": "第一个问题"},
                    ]},
                    {"type": "agentMessage", "phase": "commentary", "text": "正在处理"},
                    {"type": "reasoning", "text": "hidden reasoning"},
                    {"type": "agentMessage", "phase": "final_answer", "text": answer},
                ]},
            ]},
        ])
        history = await client.history("demo", 1, 5)
        preview = history.preview()
        self.assertIn(answer, preview)
        self.assertIn("最近进展：正在验证", preview)
        self.assertNotIn("正在处理", preview)
        self.assertNotIn("刚开始", preview)
        document = history.markdown("示例会话", 1)
        self.assertIn("### Codex\n\n" + answer, document)
        self.assertEqual(document.count("### 你\n"), 2)
        self.assertNotIn("hidden", document)
        self.assertLess(document.index("第一个问题"), document.index("下一个问题"))
        self.assertLess(document.index("下一个问题"), document.index("## 过程说明"))
        self.assertLess(document.index("## 过程说明"), document.index("正在处理"))
        self.assertIn("刚开始", document)
        self.assertIn("正在验证", document)
        self.assertIn("正在处理", history.text)

    @unittest.skipUnless(unix_serve is not None and hasattr(socket, "AF_UNIX"), "requires websockets 15+")
    async def test_shared_history_reconnect_does_not_disrupt_active_connection(self):
        from websockets.exceptions import ConnectionClosed

        connections = []
        oversized = True

        async def serve(connection):
            nonlocal oversized
            connections.append(connection)
            try:
                async for frame in connection:
                    message = json.loads(frame)
                    method = message["method"]
                    if method == "initialized":
                        continue
                    if method == "thread/read":
                        result = {"thread": {"id": "large"}}
                    elif method == "thread/turns/list":
                        text = "x" * 4096 if oversized else "恢复成功"
                        oversized = False
                        result = {"data": [{"items": [{"type": "agentMessage", "text": text}]}]}
                    elif method == "thread/list":
                        result = {"data": [{"id": "available"}]}
                    else:
                        result = {}
                    await connection.send(json.dumps({"id": message["id"], "result": result}))
            except ConnectionClosed:
                return

        with tempfile.TemporaryDirectory(prefix="fcb-") as directory:
            path = Path(directory, "mock.sock")
            with patch("feishu_codex_bridge.codex._MAX_FRAME_BYTES", 1024):
                async with unix_serve(serve, path=path):
                    async with CodexClient(["unused"], socket_path=path, request_timeout=3) as client:
                        main_socket = client._socket
                        with self.assertRaisesRegex(CodexError, "响应超过大小限制"):
                            await client.history("large", 1, 1)
                        self.assertEqual((await client.list_threads(1, 1)).threads[0].thread_id, "available")
                        self.assertEqual((await client.history("large", 1, 1)).text, "Codex：恢复成功")
                        self.assertIs(client._socket, main_socket)
                        self.assertEqual(len(connections), 3)

    async def test_pagination_and_text_only_history(self):
        async with self.client() as client:
            first = await client.list_threads(1, 1)
            second = await client.list_threads(2, 1)
            past_end = await client.list_threads(3, 1)
            history = await client.history("original", 1, 10)

        self.assertTrue(first.has_more)
        self.assertEqual(first.threads[0].status, "active")
        self.assertEqual(first.threads[0].active_flags, ("waitingOnUserInput",))
        self.assertEqual((first.threads[0].model, first.threads[0].reasoning_effort), ("fixture-model", "low"))
        self.assertIsNone(first.threads[0].permission_mode)
        self.assertEqual(second.threads[0].thread_id, "original")
        self.assertEqual(second.threads[0].project, "demo")
        self.assertEqual(second.threads[0].status, "notLoaded")
        self.assertFalse(second.has_more)
        self.assertEqual(past_end.threads, [])
        self.assertEqual(history.text, "你：较早任务\n\nCodex：最近结果")

    async def test_list_prefers_owned_settings_and_rejects_mismatched_rollout(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sessions" / "rollout-fixture.jsonl"
            path.parent.mkdir()

            def checkpoint(thread_id, profile, model):
                return {"type": "event_msg", "payload": {
                    "type": "thread_settings_applied", "thread_id": thread_id,
                    "thread_settings": {"permission_profile": profile, "model": model,
                                        "reasoning_effort": "high", "approval_policy": "never"},
                }}

            records = [
                {"type": "session_meta", "payload": {"id": "original"}},
                checkpoint("original", {"type": "disabled"}, "saved-model"),
                {"type": "turn_context", "payload": {"sandbox_policy": {"type": "read-only"}}},
                checkpoint("foreign", {"type": "external"}, "foreign-model"),
            ]
            path.write_text("".join(json.dumps(record) + "\n" for record in records))
            async with self.client(CODEX_HOME=directory, TEST_ROLLOUT=str(path)) as client:
                listed = (await client.list_threads(2, 1)).threads[0]
                self.assertEqual((listed.model, listed.reasoning_effort), ("saved-model", "high"))
                self.assertEqual((listed.permission_mode, listed.approval_policy), ("dangerFullAccess", "never"))
                records[0]["payload"]["id"] = "different-session"
                path.write_text("".join(json.dumps(record) + "\n" for record in records))
                unmatched = (await client.list_threads(2, 1)).threads[0]
                self.assertIsNone(unmatched.model)
                self.assertIsNone(unmatched.permission_mode)

    async def test_original_turn_filters_unrelated_notifications_and_declines_approval(self):
        async with self.client(TEST_EXPECT_UNSUBSCRIBE="1") as client:
            response = await client.send("original", "needs approval")
            # The fixture rejects client replies to foreign approval requests.
            await client.list_threads(1, 1)

        self.assertIn("审批", response)
        self.assertIn("原会话的答案", response)
        self.assertNotIn("应过滤", response)

    async def test_active_thread_is_not_resumed(self):
        async with self.client() as client:
            with self.assertRaisesRegex(CodexError, "正在运行"):
                await client.send("active", "another turn")

    async def test_steer_and_stop_identify_existing_active_turn_without_resuming(self):
        async with self.client() as client:
            self.assertTrue(await client.steer_if_running("active", "补充内容"))
            self.assertTrue(await client.stop_if_running("active"))
            self.assertFalse(await client.steer_if_running("other", "补充内容"))
            self.assertFalse(await client.stop_if_running("other"))

    async def test_steer_from_stale_card_never_retargets_or_starts_a_new_turn(self):
        async with self.client() as client:
            for thread in ("active", "other"):
                with self.subTest(thread=thread), self.assertRaisesRegex(CodexError, "目标轮次已变化或结束"):
                    await client.steer_if_running(thread, "不应提交", expected_turn_id="ended-turn")
            self.assertTrue(await client.steer_if_running("active", "补充内容", expected_turn_id="external-turn"))

    async def test_missing_ambiguous_or_stale_active_turn_is_rejected(self):
        async with self.client() as client:
            with self.assertRaisesRegex(CodexError, "未能确认具体轮次"):
                await client.steer_if_running("unidentified", "补充内容")
            with self.assertRaisesRegex(CodexError, "未能确认具体轮次"):
                await client.stop_if_running("ambiguous")
            with self.assertRaisesRegex(CodexError, "目标轮次已变化"):
                await client.steer_if_running("changed", "补充内容")
            with self.assertRaisesRegex(CodexError, "目标轮次已变化"):
                await client.stop_if_running("changed")

    async def test_owned_turn_can_be_steered_and_interrupted_without_history_lookup(self):
        async with self.client(turn_timeout=None) as client:
            started = asyncio.Event()
            request = asyncio.create_task(client.send("original", "hold this turn", started=started))
            try:
                await asyncio.wait_for(started.wait(), timeout=3)
                self.assertTrue(await client.steer_if_running("original", "补充内容"))
                self.assertTrue(await client.stop_if_running("original"))
                with self.assertRaisesRegex(CodexError, "本轮已停止"):
                    await asyncio.wait_for(request, timeout=3)
            finally:
                if not request.done():
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)

    async def test_progress_is_turn_scoped_and_keeps_parallel_activity(self):
        updates = []
        async with self.client(TEST_PROGRESS="1") as client:
            started = asyncio.Event()
            task = asyncio.create_task(client.send("original", "hold this turn", started=started, on_progress=updates.append))
            try:
                await asyncio.wait_for(started.wait(), timeout=3)
                progress = await client.status("original")
                self.assertEqual(progress, updates[-1])
                self.assertEqual(progress.plan, (("修改代码", "completed"), ("运行测试", "inProgress")))
                self.assertEqual(progress.activity, "正在运行测试")
                self.assertEqual(progress.commentary, "应过滤的进度")
                self.assertIsNotNone(progress.started_at)
                self.assertIn("正在修改文件", [p.activity for p in updates])
                self.assertEqual(updates[0].status, "active")
                self.assertEqual(updates[0].plan, ())
                self.assertTrue(await client.steer_if_running("original", "补充内容"))
                self.assertEqual((await client.status("original")).status, "waitingOnUserInput")
                with self.assertRaisesRegex(CodexError, "轮次已变化"):
                    await client.stop_if_running("original", expected_turn_id="old-turn")
                self.assertTrue(await client.stop_if_running("original", expected_turn_id="turn"))
                with self.assertRaisesRegex(CodexError, "本轮已停止"):
                    await asyncio.wait_for(task, 3)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(updates[-1].status, "interrupted")
        self.assertFalse(updates[-1].activity)
        self.assertNotIn("private", repr(updates))
        self.assertNotIn("原会话的答案", repr(updates))

    async def test_create_progress_is_independent_of_final_text(self):
        updates = []
        async with self.client(TEST_NEW_CWD=".", TEST_PROGRESS="1") as client:
            response = await client.create(Path("."), "在新会话开始", on_progress=updates.append)
        self.assertEqual(response, "新会话的答案")
        self.assertEqual(updates[-1].status, "completed")
        self.assertEqual(updates[-1].thread_id, "created-thread")
        self.assertEqual(updates[-1].turn_id, "turn")

    async def test_callback_failure_cannot_break_turn_or_reader(self):
        def broken(progress):
            raise RuntimeError("unavailable")

        async with self.client() as client:
            with self.assertLogs("feishu_codex_bridge.progress", level="WARNING"):
                self.assertEqual(await client.send("original", "hello", on_progress=broken), "原会话的答案")
            self.assertEqual(await client.status("other"), Progress("other", None, "notLoaded"))

    async def test_status_reads_visible_desktop_items_without_resuming_or_steering(self):
        async with self.client() as client:
            progress = await client.status("active")
            self.assertEqual(progress, Progress(
                "active", "external-turn", "waitingOnApproval", commentary="最新进展",
                activity="正在读取文件", started_at=1710000000, updated_at=1710000001.234,
            ))
            self.assertEqual(await client.status("ambiguous"), Progress("ambiguous", None, "active"))
            with self.assertRaisesRegex(CodexError, "轮次已变化"):
                await client.stop_if_running("active", expected_turn_id="stale-button")
            self.assertTrue(await client.stop_if_running("active", expected_turn_id="external-turn"))
        async with self.client(TEST_NO_ITEMS="1") as client:
            basic = await client.status("active")
            self.assertEqual(basic, Progress("active", "external-turn", "waitingOnApproval", started_at=1710000000))

    async def test_configured_turn_timeout_interrupts_before_unsubscribe(self):
        updates = []
        async with self.client(turn_timeout=0.05, TEST_EXPECT_INTERRUPT="1", TEST_EXPECT_UNSUBSCRIBE="1") as client:
            with self.assertRaisesRegex(CodexError, "执行超时"):
                await asyncio.wait_for(client.send("original", "hold this turn", on_progress=updates.append), timeout=3)
            self.assertEqual(updates[-1].status, "unknown")
            await client.list_threads(1, 1)

    async def test_other_process_writer_error_explains_how_to_retry(self):
        async with self.client(TEST_WRITER_BUSY="1") as client:
            with self.assertRaisesRegex(CodexError, "另一个 Codex 进程占用.*重发 /send"):
                await client.send("original", "another turn")
            await client.list_threads(1, 1)

    async def test_summary_preserves_markdown_from_one_ephemeral_read_only_turn(self):
        async with self.client() as client:
            response = await client.summarize("original")

        self.assertEqual(response, "## 任务进展\n\n- **结论** 已取得最近结果。")

    async def test_side_forks_while_source_runs_and_only_unsubscribes_child(self):
        async with self.client(TEST_SIDE="1", TEST_EXPECT_UNSUBSCRIBE="1") as client:
            started = asyncio.Event()
            original = asyncio.create_task(client.send("original", "hold this turn", started=started))
            await asyncio.wait_for(started.wait(), 2)
            self.assertEqual(await client.side("original", "为什么？\n第二行"), "独立回答")
            await client.list_threads(1, 1)  # Fixture checks the fork was unsubscribed.
            self.assertFalse(original.done())
            self.assertEqual(await client.active_turn_id("original"), "turn")
            self.assertTrue(await client.stop_if_running("original"))
            with self.assertRaisesRegex(CodexError, "已停止"):
                await original

    async def test_failed_side_turn_releases_fork_without_replaying_question(self):
        async with self.client(TEST_SIDE="error", TEST_EXPECT_UNSUBSCRIBE="1") as client:
            with self.assertRaisesRegex(CodexError, r"turn/start.*-32603"):
                await client.side("original", "为什么？\n第二行")
            await client.list_threads(1, 1)

    @unittest.skipUnless(unix_serve is not None and hasattr(socket, "AF_UNIX"), "requires websockets 15+")
    async def test_shared_side_timeout_interrupts_only_fork_and_releases_extra_connection(self):
        calls = []
        connections = []

        async def serve(connection):
            connections.append(connection)
            async for frame in connection:
                request = json.loads(frame)
                method, params = request["method"], request["params"]
                if method == "initialized":
                    continue
                calls.append((method, params.get("threadId")))
                if method == "thread/read":
                    result = {"thread": {"id": "main", "cwd": "/work"}}
                elif method == "config/read":
                    result = {"config": {}}
                elif method == "thread/fork":
                    result = {
                        "thread": {"id": "child", "forkedFromId": "main", "ephemeral": True},
                        "sandbox": {"type": "readOnly", "networkAccess": False}, "approvalPolicy": "never",
                    }
                elif method == "turn/start":
                    result = {"turn": {"id": "child-turn"}}
                else:
                    result = {}
                await connection.send(json.dumps({"id": request["id"], "result": result}))

        with tempfile.TemporaryDirectory(prefix="fcb-") as directory:
            path = Path(directory, "mock.sock")
            async with unix_serve(serve, path=path):
                async with CodexClient(["unused"], socket_path=path, request_timeout=3, turn_timeout=.05) as client:
                    with self.assertRaisesRegex(CodexError, "超时"):
                        await client.side("main", "解释一下")
                    self.assertEqual(len(connections), 2)
                    await asyncio.wait_for(connections[1].wait_closed(), 2)
                    self.assertIsNone(connections[0].close_code)
                    self.assertEqual(calls[-3:], [
                        ("turn/start", "child"), ("turn/interrupt", "child"), ("thread/unsubscribe", "child"),
                    ])

    async def test_side_rejects_mismatched_or_writable_fork_before_asking(self):
        source = {"thread": {"id": "original", "cwd": "/work/demo"}}
        child = {"id": "branch", "forkedFromId": "original", "ephemeral": True}
        fork = {"thread": child, "sandbox": {"type": "readOnly", "networkAccess": False}, "approvalPolicy": "never"}
        for invalid in [
            {"thread": {**child, "id": "original"}}, {"thread": {**child, "id": None}},
            {"thread": {**child, "ephemeral": False}}, {"thread": {**child, "forkedFromId": "other"}},
            {"sandbox": {"type": "dangerFullAccess"}}, {"sandbox": {"type": "readOnly", "networkAccess": True}},
            {"approvalPolicy": "on-request"}, {"sandbox": {}},
        ]:
            with self.subTest(invalid=invalid):
                client = self.client()
                client._request = AsyncMock(side_effect=[source, {"config": {}}, {**fork, **invalid}])
                client._run_turn = AsyncMock()
                client._unsubscribe = AsyncMock()
                with self.assertRaises(CodexError):
                    await client.side("original", "为什么？")
                client._run_turn.assert_not_called()
                if invalid.get("thread", child)["id"] == "branch":
                    client._unsubscribe.assert_awaited_once_with("branch")
                else:
                    client._unsubscribe.assert_not_called()

    async def test_model_catalog_respects_project_provider_defaults_and_pagination(self):
        client = self.client()
        model = {
            "model": "base", "displayName": "Base", "isDefault": True, "defaultReasoningEffort": "high",
            "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
        }
        custom = {
            **model, "id": "not-the-model", "model": "custom", "displayName": "Custom", "isDefault": False,
            "supportedReasoningEfforts": [{"reasoningEffort": v} for v in ("high", "ultra", "high")],
        }
        client._request = AsyncMock(side_effect=[
            {"config": {"model_provider": "provider", "model": "custom", "model_reasoning_effort": "ultra"}},
            {"data": [model, {**model, "model": "hidden", "hidden": True}], "nextCursor": "more"},
            {"data": [model, custom, None, {**model, "model": "bad", "supportedReasoningEfforts": []}]},
        ])
        catalog = await client.model_catalog(Path("/work/project"))
        self.assertEqual(catalog, ModelCatalog((
            ModelOption("base", "Base", ("high",), "high"),
            ModelOption("custom", "Custom", ("high", "ultra"), "high"),
        ), NewSettings("custom", "ultra", "danger-full-access")))
        params = {"modelProvider": "provider", "includeHidden": False, "limit": 100}
        self.assertEqual(client._request.await_args_list, [
            call("config/read", {"cwd": "/work/project", "includeLayers": False}),
            call("model/list", params), call("model/list", {**params, "cursor": "more"}),
        ])

    async def test_model_catalog_uses_provider_defaults_without_project_overrides(self):
        client = self.client()
        model = {
            "model": "base", "isDefault": True, "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [{"reasoningEffort": "medium"}],
        }
        client._request = AsyncMock(side_effect=[
            {"config": {"model": None}}, {"data": [{**model, "model": "first", "isDefault": False}, model]},
        ])
        catalog = await client.model_catalog(Path("."))
        self.assertEqual(catalog.defaults, NewSettings("base", "medium", "danger-full-access"))
        self.assertNotIn("modelProvider", client._request.await_args.args[1])

    async def test_model_catalog_refuses_unavailable_or_ambiguous_settings(self):
        model = {
            "model": "base", "isDefault": True, "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [{"reasoningEffort": "medium"}],
        }
        for responses in [
            [{}], [{"config": {"model_provider": []}}],
            [{"config": {}}, {"data": None}],
            [{"config": {}}, {"data": [{**model, "hidden": True}]}],
            [{"config": {}}, {"data": [{**model, "isDefault": False}]}],
            [{"config": {"model": "missing"}}, {"data": [model]}],
            [{"config": {"model_reasoning_effort": "unsupported"}}, {"data": [model]}],
            [{"config": {}}, {"data": [model], "nextCursor": "same"}, {"data": [], "nextCursor": "same"}],
        ]:
            with self.subTest(responses=responses):
                client = self.client()
                client._request = AsyncMock(side_effect=responses)
                with self.assertRaises(CodexError):
                    await client.model_catalog(Path("."))

    async def test_create_keeps_interactive_questions_with_selected_model_and_effort(self):
        async with self.client(TEST_NEW_CWD=".", TEST_NEW_SETTINGS="1", TEST_EXPECT_UNSUBSCRIBE="1") as client:
            result = await client.create(
                Path("."), "在新会话开始", on_question=self.fail, settings=NewSettings("custom", "ultra", "workspace-write"),
            )
            self.assertEqual(result, "新会话的答案")
            await client.list_threads(1, 1)

    async def test_create_checks_selected_settings_before_sending_and_releases_on_mismatch(self):
        started = {
            "thread": {"id": "new", "ephemeral": False},
            "model": "base", "reasoningEffort": "low", "approvalPolicy": "never",
            "sandbox": {"type": "readOnly", "networkAccess": False},
        }
        for overrides in [
            {"model": "other"}, {"reasoningEffort": None}, {"approvalPolicy": "on-request"},
            {"sandbox": {"type": "dangerFullAccess"}}, {"sandbox": None},
            {"sandbox": {"type": "readOnly", "networkAccess": True}},
            {"thread": {"id": "new", "ephemeral": True}},
        ]:
            with self.subTest(overrides=overrides):
                client = self.client()
                client._request = AsyncMock(return_value={**started, **overrides})
                client._run_turn = AsyncMock()
                client._unsubscribe = AsyncMock()
                with self.assertRaises(CodexError):
                    await client.create(Path("."), "任务", settings=NewSettings("base", "low", "read-only"))
                client._run_turn.assert_not_called()
                client._unsubscribe.assert_awaited_once_with("new")

    async def test_workspace_mode_does_not_accept_extra_access_or_fall_back_to_full_access(self):
        client = self.client()
        client._request = AsyncMock()
        client._unsubscribe = AsyncMock()
        client._run_turn = AsyncMock()
        with self.assertRaises(CodexError):
            await client.create(Path("."), "任务", settings=NewSettings("base", "low", "unknown"))
        client._request.assert_not_called()
        cases = (
            (str(Path.cwd()), {"networkAccess": True}), (str(Path.cwd()), {"writableRoots": ["/outside"]}),
            ("/outside", {}), (None, {}),
        )
        for cwd, extra in cases:
            client._request.return_value = {
                "cwd": cwd,
                "thread": {"id": "new", "ephemeral": False},
                "model": "base", "reasoningEffort": "low", "approvalPolicy": "never",
                "sandbox": {"type": "workspaceWrite", **extra},
            }
            with self.assertRaises(CodexError):
                await client.create(Path("."), "任务", settings=NewSettings("base", "low", "workspace-write"))
        client._run_turn.assert_not_called()
        self.assertEqual(client._unsubscribe.await_count, len(cases))

    async def test_create_starts_first_turn_in_new_full_access_thread(self):
        with tempfile.TemporaryDirectory(prefix="Codex project ") as directory:
            async with self.client(TEST_NEW_CWD=directory, TEST_EXPECT_UNSUBSCRIBE="1") as client:
                response = await client.create(Path(directory), "在新会话开始")
                await client.list_threads(1, 1)

        self.assertEqual(response, "新会话的答案")

    async def test_create_surfaces_first_turn_failure_without_retrying(self):
        with tempfile.TemporaryDirectory() as directory:
            async with self.client(TEST_NEW_CWD=directory, TEST_NEW_FAILURE="1") as client:
                with self.assertRaisesRegex(CodexError, r"turn/start.*-32603"):
                    await client.create(Path(directory), "在新会话开始")
                await client.list_threads(1, 1)

    async def test_unavailable_native_history_reads_only_dialogue_from_matching_rollout(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            path = home / "sessions" / "rollout-original.jsonl"
            path.parent.mkdir()
            records = [
                ("session_meta", {"id": "original"}),
                ("event_msg", {"type": "task_started", "turn_id": "one"}),
                ("response_item", {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "<environment_context> hidden"},
                    {"type": "input_text", "text": "较早请求"},
                ]}),
                ("response_item", {"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "较早回复"},
                ]}),
                ("event_msg", {"type": "task_started", "turn_id": "two"}),
                ("event_msg", {"type": "item_completed", "turn_id": "two", "item": {
                    "type": "UserMessage", "id": "message", "content": [{"type": "text", "text": "最新请求"}],
                }}),
                ("event_msg", {"type": "item_completed", "turn_id": "two", "item": {
                    "type": "AgentMessage", "phase": "commentary", "id": "note",
                    "content": [{"type": "Text", "text": "中间说明"}],
                }}),
                ("event_msg", {"type": "item_completed", "turn_id": "two", "item": {
                    "type": "AgentMessage", "id": "reply", "content": [{"type": "Text", "text": "最新回复"}],
                }}),
            ]
            path.write_text("".join(
                json.dumps({"type": kind, "payload": payload}) + "\n" for kind, payload in records
            ), encoding="utf-8")
            async with self.client(CODEX_HOME=directory, TEST_ROLLOUT=str(path)) as client:
                first = await client.history("original", 1, 1)
                second = await client.history("original", 2, 1)

        self.assertTrue(first.has_more)
        self.assertEqual(first.preview(), "你：最新请求\n\nCodex：最新回复")
        self.assertIn("中间说明", first.text)
        self.assertIn("## 过程说明\n\n### 对话 1\n\n中间说明", first.markdown("会话", 1))
        self.assertFalse(second.has_more)
        self.assertEqual(second.text, "你：较早请求\n\nCodex：较早回复")

    async def test_rollout_fallback_rejects_unrelated_paths_and_session_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            sessions = home / "sessions"
            sessions.mkdir()
            attempts = [(home / "rollout-original.jsonl", "original"), (sessions / "rollout-other.jsonl", "other")]
            for path, identifier in attempts:
                path.write_text(json.dumps({"type": "session_meta", "payload": {"id": identifier}}) + "\n")
                async with self.client(CODEX_HOME=directory, TEST_ROLLOUT=str(path)) as client:
                    with self.assertRaisesRegex(CodexError, "-32601"):
                        await client.history("original", 1, 1)
