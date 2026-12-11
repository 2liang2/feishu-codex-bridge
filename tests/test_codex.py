"""Exercise the App Server client with a local JSON-RPC fixture."""

import asyncio
import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path

from feishu_codex_bridge.codex import CodexClient, CodexError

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
        if params["itemsView"] == "notLoaded":
            thread = params["threadId"]
            assert thread in {"active", "unidentified", "ambiguous", "changed"}
            active_turns = [] if thread == "unidentified" else [{"id": "external-turn", "status": "inProgress"}]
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
    elif method == "thread/read":
        thread = params["threadId"]
        assert not (holding_turn and thread == "original"), "the client should know its own turn ID"
        status = "active" if thread in {"active", "unidentified", "ambiguous", "changed"} else "notLoaded"
        result = {"thread": {"id": thread, "status": {"type": status},
                             "path": os.environ.get("TEST_ROLLOUT")}}
    elif method == "thread/resume":
        assert params == {"threadId": "original", "excludeTurns": True}
        if os.environ.get("TEST_WRITER_BUSY"):
            emit({"id": request_id, "error": {"code": -32600, "message": "thread original already has an active writer"}})
            continue
        resumed = params["threadId"]
        result = {"thread": {"id": resumed, "status": {"type": "idle"}}}
    elif method == "config/read":
        result = {"config": {"mcp_servers": {"example": {"command": "unused"}}}}
    elif method == "thread/start":
        assert resumed is None
        if params["ephemeral"]:
            assert params["sandbox"] == "read-only"
            assert not params["config"]["features.apps"]
            assert not params["config"]["mcp_servers"]["example"]["enabled"]
            result = {"thread": {"id": "temporary", "ephemeral": True}}
        else:
            assert new_thread is None
            assert params == {
                "cwd": os.environ["TEST_NEW_CWD"], "ephemeral": False,
                "sandbox": "danger-full-access", "approvalPolicy": "never",
            }
            new_thread = "created-thread"
            result = {"thread": {"id": new_thread, "ephemeral": False}}
    elif method == "thread/unsubscribe":
        assert params["threadId"] in ("temporary", resumed, new_thread)
        if os.environ.get("TEST_EXPECT_INTERRUPT"):
            assert not holding_turn, "bridge unsubscribed before interrupting the held turn"
        unsubscribed = True
        result = {}
    elif method == "turn/start":
        thread = params["threadId"]
        text = params["input"][0]["text"]
        if thread == "temporary":
            assert resumed is None
            assert params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
            assert params["approvalPolicy"] == "never"
            assert "较早任务" in text and "do not display this" not in text
            answer = "摘要"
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

    async def test_configured_turn_timeout_interrupts_before_unsubscribe(self):
        async with self.client(turn_timeout=0.05, TEST_EXPECT_INTERRUPT="1", TEST_EXPECT_UNSUBSCRIBE="1") as client:
            with self.assertRaisesRegex(CodexError, "执行超时"):
                await asyncio.wait_for(client.send("original", "hold this turn"), timeout=3)
            await client.list_threads(1, 1)

    async def test_other_process_writer_error_explains_how_to_retry(self):
        async with self.client(TEST_WRITER_BUSY="1") as client:
            with self.assertRaisesRegex(CodexError, "另一个 Codex 进程占用.*重发 /send"):
                await client.send("original", "another turn")
            await client.list_threads(1, 1)

    async def test_summary_uses_ephemeral_read_only_thread(self):
        async with self.client() as client:
            response = await client.summarize("original")

        self.assertEqual(response, "摘要")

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
        self.assertEqual(first.text, "你：最新请求\n\nCodex：最新回复")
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
