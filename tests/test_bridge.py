import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from feishu_codex_bridge.bridge import MAX_REPLY_CHARS, Bridge, render_threads
from feishu_codex_bridge.codex import CodexError, HistoryPage, ThreadPage, ThreadSummary
from feishu_codex_bridge.config import ConfigError, load_settings
from feishu_codex_bridge.feishu import FeishuError, Message
from feishu_codex_bridge.state import State


class FakeFeishu:
    def __init__(self):
        self.replies = []
        self.quoted_replies = []
        self.quoted_files = []
        self.posts = []
        self.chat_ids = []
        self.fail_for = None

    async def send(self, chat_id, text, *, request_id, key_suffix="reply"):
        if request_id == self.fail_for:
            raise FeishuError("simulated delivery error")
        self.chat_ids.append(chat_id)
        self.replies.append((request_id, text, key_suffix))

    async def send_post(self, chat_id, title, markdown, *, request_id):
        await self.send(chat_id, markdown, request_id=request_id)
        self.posts.append((request_id, title, markdown))

    async def reply(self, message_id, text, *, key_suffix="reply"):
        self.quoted_replies.append((message_id, text, key_suffix))

    async def reply_markdown(self, message_id, text, *, key_suffix="reply"):
        self.quoted_replies.append((message_id, text, key_suffix))

    async def reply_markdown_file(self, message_id, filename, text, *, key_suffix="reply"):
        self.quoted_files.append((message_id, filename, text, key_suffix))


class FakeCodex:
    def __init__(self):
        self.threads = [ThreadSummary("thread-a", "项目 A", "project-a", 0)]
        self.page_calls = []
        self.history_calls = []
        self.send_calls = []
        self.summary_calls = []
        self.create_calls = []
        self.steer_calls = []
        self.stop_calls = []
        self.active_threads = set()
        self.block_send = False
        self.send_started = asyncio.Event()
        self.send_stopped = asyncio.Event()

    async def list_threads(self, page, page_size):
        self.page_calls.append((page, page_size))
        return ThreadPage(self.threads, False)

    async def history(self, thread_id, page, page_size):
        self.history_calls.append((thread_id, page, page_size))
        return HistoryPage("用户：测试消息\nCodex：测试回复", False)

    async def send(self, thread_id, prompt, *, started=None, on_question=None):
        self.send_calls.append((thread_id, prompt))
        if started is not None:
            started.set()
        if self.block_send:
            self.active_threads.add(thread_id)
            self.send_started.set()
            await self.send_stopped.wait()
            return "Codex 已停止。"
        return "任务完成"

    async def steer_if_running(self, thread_id, prompt):
        if thread_id not in self.active_threads:
            return False
        self.steer_calls.append((thread_id, prompt))
        return True

    async def stop_if_running(self, thread_id):
        if thread_id not in self.active_threads:
            return False
        self.active_threads.remove(thread_id)
        self.stop_calls.append(thread_id)
        self.send_stopped.set()
        return True

    async def summarize(self, thread_id, turns=20):
        self.summary_calls.append((thread_id, turns))
        return "已完成：测试。"

    async def create(self, cwd, prompt, *, on_question=None):
        self.create_calls.append((cwd, prompt))
        self.threads = [ThreadSummary("new-thread", "新测试会话", "project-new", 0), *self.threads]
        return "新会话已收到第一条消息。"


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        config = root / "config.json"
        config.write_text('{"owner_open_id":"ou_owner","chat_id":"oc_private"}', encoding="utf-8")
        self.settings = load_settings(config)
        self.feishu = FakeFeishu()
        self.codex = FakeCodex()
        self.state = State(self.settings.state_db)
        self.state.__enter__()
        self.addCleanup(self.state.__exit__, None, None, None)
        self.bridge = Bridge(self.settings, self.state, self.feishu, self.codex)

    @staticmethod
    def message(number, text, owner="ou_owner", chat="oc_private"):
        return Message(message_id=f"om_{number}", chat_id=chat, sender_id=owner, text=text)

    async def asyncTearDown(self):
        jobs = tuple(self.bridge._jobs)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def finish_jobs(self):
        await asyncio.wait_for(asyncio.gather(*self.bridge._jobs), 2)

    async def test_latest_list_routes_reads_and_queued_send_keeps_original_target(self):
        await self.bridge.accept(self.message(1, "/list"))
        await self.bridge.accept(self.message(2, "/send 1 第一行\n第二行"))

        self.codex.threads = [ThreadSummary("thread-b", "项目 B", "project-b", 0)]
        await self.bridge.accept(self.message(3, "/list 2"))
        await self.bridge.accept(self.message(4, "/history 1 3"))
        await self.bridge.accept(self.message(5, "/summary 1"))
        await self.bridge.accept(self.message(6, "/send 1 更新文档"))
        await self.finish_jobs()

        self.assertEqual(self.codex.page_calls, [(1, 10), (2, 10)])
        self.assertEqual(self.codex.history_calls, [("thread-b", 3, 5)])
        self.assertEqual(self.codex.summary_calls, [("thread-b", 20)])
        self.assertCountEqual(self.codex.send_calls, [("thread-a", "第一行\n第二行"), ("thread-b", "更新文档")])
        self.assertIn(r"| 1 | 未加载 | 项目 A · read\-a |", self.feishu.replies[0][1])
        self.assertNotIn("thread-a", self.feishu.replies[0][1])
        self.assertEqual([title for _, title, _ in self.feishu.posts], ["Codex 会话 · 第 1 页", "Codex 会话 · 第 2 页"])
        self.assertCountEqual([message_id for message_id, _, _ in self.feishu.quoted_replies], ["om_2", "om_5", "om_6"])

    async def test_help_ignores_unauthorized_user_and_already_processed_message(self):
        await self.bridge.accept(self.message(1, "/help", owner="ou_other"))
        await self.bridge.accept(self.message(2, "/help", chat="oc_unrelated"))
        request = self.message(3, "/help")
        await self.bridge.accept(request)
        await self.bridge.accept(request)
        self.assertEqual(len(self.feishu.replies), 1)
        self.assertEqual(len(self.feishu.posts), 1)
        self.assertIn("| 用法 | 说明 | 示例 |", self.feishu.posts[0][2])
        self.assertIn("/send 序号 消息", self.feishu.replies[0][1])
        self.assertIn("/new 消息", self.feishu.replies[0][1])
        self.assertIn("/stop 序号", self.feishu.replies[0][1])
        self.assertNotIn("序号以最后一条成功发出的会话列表为准", self.feishu.replies[0][1])

    async def test_new_starts_without_a_list_and_can_be_found_and_resumed(self):
        await self.bridge.accept(self.message(1, "/new 第一行\n第二行"))
        await self.finish_jobs()
        self.assertEqual(self.codex.create_calls, [(self.settings.new_thread_cwd, "第一行\n第二行")])
        self.assertEqual(self.feishu.quoted_replies[-1][0], "om_1")
        self.assertIn("新会话已收到第一条消息。", self.feishu.quoted_replies[-1][1])
        await self.bridge.accept(self.message(2, "/list"))
        self.assertIn("| 1 | 未加载 | 新测试会话 · thread |", self.feishu.replies[-1][1])
        await self.bridge.accept(self.message(3, "/send 1 继续"))
        await self.finish_jobs()
        self.assertEqual(self.codex.send_calls, [("new-thread", "继续")])
        self.assertEqual(set(self.feishu.chat_ids), {"oc_private"})

    async def test_long_result_and_execution_error_quote_the_triggering_command(self):
        async def create(cwd, prompt, *, on_question=None):
            if prompt == "执行失败":
                raise CodexError("本轮失败")
            return "字" * (MAX_REPLY_CHARS + 1)

        self.codex.create = AsyncMock(side_effect=create)
        await self.bridge.accept(self.message(1, "/new 长回复"))
        await self.bridge.accept(self.message(2, "/new 执行失败"))
        await self.finish_jobs()

        (message_id, filename, content, _), = self.feishu.quoted_files
        self.assertEqual(message_id, "om_1")
        self.assertTrue(filename.endswith(".md"))
        self.assertIn("字" * (MAX_REPLY_CHARS + 1), content)
        self.assertIn("/list", content)
        self.assertEqual(len(self.feishu.quoted_replies), 1)
        errors = [(text, key) for message_id, text, key in self.feishu.quoted_replies if message_id == "om_2"]
        self.assertEqual(errors, [("新会话 · 本轮失败", "error")])
        self.assertCountEqual(
            [(message_id, key) for message_id, _, key in self.feishu.replies],
            [("om_1", "accepted"), ("om_2", "accepted")],
        )

    async def test_new_without_a_prompt_does_not_start_a_job(self):
        await self.bridge.accept(self.message(1, "/new"))
        self.assertFalse(self.bridge._jobs)
        self.assertIn("/new 消息", self.feishu.replies[-1][1])

    async def test_failed_list_invalidates_previous_numbering(self):
        await self.bridge.accept(self.message(1, "/list"))
        self.feishu.fail_for = "om_2"
        with self.assertLogs("feishu_codex_bridge.bridge", level="WARNING"):
            await self.bridge.accept(self.message(2, "/list"))
        await self.bridge.accept(self.message(3, "/send 1 测试"))
        self.assertFalse(self.bridge._jobs)
        self.assertIn("请先发 /list", self.feishu.replies[-1][1])

    async def test_out_of_range_selection_produces_no_codex_turn(self):
        await self.bridge.accept(self.message(1, "/list"))
        await self.bridge.accept(self.message(2, "/send 2 检查"))
        self.assertFalse(self.bridge._jobs)
        self.assertIn("请先发 /list", self.feishu.replies[-1][1])

    async def test_list_displays_status_and_session_settings(self):
        self.codex.threads = [
            ThreadSummary(
                "thread-0abc12", "项目 A", "project-a", 0, "active", model="gpt-6.2-sol",
                reasoning_effort="high", permission_mode="dangerFullAccess", approval_policy="never",
            ),
            ThreadSummary("thread-0742df", "项目 B", "project-b", 0, "active", ("waitingOnApproval",)),
            ThreadSummary(
                "thread-5529ac", "项目 C", "project-c", 0, "idle", model="custom|model",
                reasoning_effort="low", permission_mode="readOnly", approval_policy="on-request",
            ),
        ]
        await self.bridge.accept(self.message(1, "/list"))
        text = self.feishu.replies[-1][1]
        self.assertIn("| 序号 | 状态 | 会话 | 项目 | 更新时间 | 模型 | 思考强度 | 权限 |", text)
        self.assertIn("| 1 | 运行中 | 项目 A · 0abc12 |", text)
        self.assertIn("| 2 | 等待审批 | 项目 B · 0742df |", text)
        self.assertIn("| 3 | 空闲 | 项目 C · 5529ac |", text)
        plain = render_threads(ThreadPage(self.codex.threads, False), 1, None)
        for thread in self.codex.threads:
            self.assertIn(f"{thread.title} · {thread.thread_id[-6:]}", plain)
            self.assertNotIn(thread.thread_id, text + plain)
        self.assertIn(r"| gpt\-6\.2\-sol | high | 完全访问 · never |", text)
        self.assertIn("| — | — | — |", text)
        self.assertIn(r"| custom\|model | low | 只读 · on\-request |", text)

    async def test_list_escapes_markup_and_preserves_numbered_routing(self):
        title = "项目 | **A** <at id=all>\n第二行"
        self.codex.threads = [ThreadSummary("thread-a", title, r"a\|b", 0)]
        await self.bridge.accept(self.message(1, "/list"))
        text = self.feishu.posts[-1][2]
        self.assertIn(r"项目 \| \*\*A\*\* \<at id\=all\> 第二行 · read\-a | a\\\|b | —", text)
        self.assertEqual(self.state.target("ou_owner", "oc_private", 1), ("thread-a", title.replace("\n", " ")))

    async def test_supplement_and_stop_do_not_wait_behind_running_send(self):
        self.codex.block_send = True
        await self.bridge.accept(self.message(1, "/list"))
        await self.bridge.accept(self.message(2, "/send 1 开始任务"))
        original, = self.bridge._jobs
        await asyncio.wait_for(self.codex.send_started.wait(), 2)
        await self.bridge.accept(self.message(3, "/send 1 优先检查测试"))
        await asyncio.wait_for(asyncio.gather(*(self.bridge._jobs - {original})), 2)
        self.assertEqual(self.codex.steer_calls, [("thread-a", "优先检查测试")])
        self.assertIn("已向当前轮次插话", self.feishu.replies[-1][1])
        await self.bridge.accept(self.message(5, "/list"))
        self.assertEqual(self.feishu.posts[-1][0], "om_5")
        await self.bridge.accept(self.message(4, "/stop 1"))
        await self.finish_jobs()
        self.assertEqual(self.codex.stop_calls, ["thread-a"])
        self.assertEqual(self.codex.send_calls, [("thread-a", "开始任务")])
        self.assertTrue(any("已发送停止当前轮次的请求" in text for _, text, _ in self.feishu.replies))
        self.assertEqual(self.feishu.quoted_replies[-1][0], "om_2")

    async def test_new_and_other_idle_session_finish_while_first_session_is_starting(self):
        self.codex.threads.append(ThreadSummary("thread-b", "项目 B", "project-b", 0))
        starting = asyncio.Event()
        allow_start = asyncio.Event()
        allow_finish = asyncio.Event()

        async def send(thread_id, prompt, *, started=None, on_question=None):
            self.codex.send_calls.append((thread_id, prompt))
            if thread_id == "thread-b":
                if started is not None:
                    started.set()
                return "项目 B 的结果"
            starting.set()
            await allow_start.wait()
            self.codex.active_threads.add(thread_id)
            if started is not None:
                started.set()
            await allow_finish.wait()
            self.codex.active_threads.remove(thread_id)
            return "项目 A 的结果"

        self.codex.send = send
        await self.bridge.accept(self.message(1, "/list"))
        await self.bridge.accept(self.message(2, "/send 1 启动长任务"))
        long_job, = self.bridge._jobs
        await asyncio.wait_for(starting.wait(), 2)
        await asyncio.wait_for(self.bridge.accept(self.message(3, "/send 1 补充要求")), 2)
        followup_job, = self.bridge._jobs - {long_job}
        await self.bridge.accept(self.message(4, "/send 2 检查项目 B"))
        await self.bridge.accept(self.message(5, "/new 新任务"))
        await asyncio.wait_for(asyncio.gather(*(self.bridge._jobs - {long_job, followup_job})), 2)

        self.assertFalse(long_job.done())
        self.assertFalse(followup_job.done())
        quoted = {message_id: text for message_id, text, _ in self.feishu.quoted_replies}
        self.assertEqual(set(quoted), {"om_4", "om_5"})
        self.assertIn("项目 B 的结果", quoted["om_4"])
        self.assertIn("新会话已收到第一条消息", quoted["om_5"])

        allow_start.set()
        await asyncio.wait_for(followup_job, 2)
        self.assertEqual(self.codex.steer_calls, [("thread-a", "补充要求")])
        self.assertEqual(self.codex.send_calls, [("thread-a", "启动长任务"), ("thread-b", "检查项目 B")])
        self.assertFalse(long_job.done())
        allow_finish.set()
        await self.finish_jobs()
        self.assertEqual(self.feishu.quoted_replies[-1][0], "om_2")
        self.assertIn("项目 A 的结果", self.feishu.quoted_replies[-1][1])

    async def test_followup_waits_for_same_session_cleanup_before_starting_a_turn(self):
        cleaning_up = asyncio.Event()
        allow_cleanup = asyncio.Event()

        async def send(thread_id, prompt, *, started=None, on_question=None):
            self.codex.send_calls.append((thread_id, prompt))
            if started is not None:
                started.set()
            if prompt == "第一轮":
                cleaning_up.set()
                await allow_cleanup.wait()
            return prompt

        self.codex.send = send
        await self.bridge.accept(self.message(1, "/list"))
        await self.bridge.accept(self.message(2, "/send 1 第一轮"))
        await asyncio.wait_for(cleaning_up.wait(), 2)
        await self.bridge.accept(self.message(3, "/send 1 下一轮"))
        await asyncio.sleep(0)
        self.assertEqual(self.codex.send_calls, [("thread-a", "第一轮")])

        allow_cleanup.set()
        await self.finish_jobs()
        self.assertEqual(self.codex.send_calls, [("thread-a", "第一轮"), ("thread-a", "下一轮")])
        self.assertCountEqual([message_id for message_id, _, _ in self.feishu.quoted_replies], ["om_2", "om_3"])

    async def test_immediate_stop_cancels_waiting_sends_only_for_its_thread(self):
        self.codex.threads.append(ThreadSummary("thread-b", "项目 B", "project-b", 0))
        await self.bridge.accept(self.message(1, "/list"))
        await self.bridge.accept(self.message(2, "/send 1 第一条"))
        await self.bridge.accept(self.message(3, "/send 1 第二条"))
        await self.bridge.accept(self.message(4, "/send 2 其他会话"))
        await self.bridge.accept(self.message(5, "/stop 1"))
        self.assertIn("已取消待启动", self.feishu.replies[-1][1])
        await self.bridge.accept(self.message(6, "/send 1 新请求"))
        await self.finish_jobs()
        self.assertEqual(self.codex.send_calls, [("thread-b", "其他会话"), ("thread-a", "新请求")])
        self.assertFalse(self.bridge._sending)

    async def test_stop_while_receipt_is_pending(self):
        await self.bridge.accept(self.message(1, "/list"))
        waiting, resume = asyncio.Event(), asyncio.Event()
        send = self.feishu.send

        async def slow_receipt(*args, **kwargs):
            if kwargs["key_suffix"] == "accepted":
                waiting.set()
                await resume.wait()
            await send(*args, **kwargs)

        self.feishu.send = slow_receipt
        await self.bridge.accept(self.message(2, "/send 1 开始任务"))
        await asyncio.wait_for(waiting.wait(), 2)
        await asyncio.wait_for(self.bridge.accept(self.message(3, "/stop 1")), 2)
        resume.set()
        await self.finish_jobs()
        self.assertFalse(self.codex.send_calls)

    async def test_stop_during_turn_start_waits_for_id_and_cancels_followup(self):
        await self.bridge.accept(self.message(1, "/list"))
        waiting, resume = asyncio.Event(), asyncio.Event()
        self.codex.block_send = True
        send = self.codex.send

        async def slow_start(*args, **kwargs):
            waiting.set()
            await resume.wait()
            return await send(*args, **kwargs)

        self.codex.send = slow_start
        await self.bridge.accept(self.message(2, "/send 1 起始请求"))
        await asyncio.wait_for(waiting.wait(), 2)
        await self.bridge.accept(self.message(3, "/send 1 后续请求"))
        stop = asyncio.create_task(self.bridge.accept(self.message(4, "/stop 1")))
        await asyncio.sleep(0)
        self.assertFalse(stop.done())
        resume.set()
        await asyncio.wait_for(stop, 2)
        await self.finish_jobs()
        self.assertEqual(self.codex.stop_calls, ["thread-a"])
        self.assertEqual(self.codex.send_calls, [("thread-a", "起始请求")])
        self.assertFalse(self.codex.steer_calls)

    async def test_delayed_first_lookup_cannot_reorder_sends_or_steers(self):
        await self.bridge.accept(self.message(1, "/list"))
        checked, resume = asyncio.Event(), asyncio.Event()
        self.codex.block_send = True
        steer = self.codex.steer_if_running
        attempts = []

        async def delayed(thread_id, prompt):
            attempts.append(prompt)
            if len(attempts) == 1:
                checked.set()
                await resume.wait()
            return await steer(thread_id, prompt)

        self.codex.steer_if_running = delayed
        await self.bridge.accept(self.message(2, "/send 1 第一条"))
        original, = self.bridge._jobs
        await asyncio.wait_for(checked.wait(), 2)
        await self.bridge.accept(self.message(3, "/send 1 第二条"))
        await self.bridge.accept(self.message(4, "/send 1 第三条"))
        await asyncio.sleep(0)
        self.assertEqual(attempts, ["第一条"])
        resume.set()
        await asyncio.wait_for(asyncio.gather(*(self.bridge._jobs - {original})), 2)
        self.assertEqual(self.codex.send_calls, [("thread-a", "第一条")])
        self.assertEqual(self.codex.steer_calls, [("thread-a", "第二条"), ("thread-a", "第三条")])
        await self.bridge.accept(self.message(5, "/stop 1"))
        await self.finish_jobs()

    async def test_receipt_retry_uses_same_key_and_executes_only_once(self):
        request = self.message(1, "/new 新任务")
        self.feishu.send = AsyncMock(side_effect=[FeishuError("timeout"), None])
        await self.bridge.accept(request)
        await self.finish_jobs()
        await self.bridge.accept(request)
        await self.finish_jobs()
        first, second = self.feishu.send.await_args_list
        self.assertEqual(first, second)
        self.assertEqual(first.kwargs["key_suffix"], "accepted")
        self.assertEqual(len(self.codex.create_calls), 1)

    async def test_exhausted_receipt_retry_permits_redelivery_before_submission(self):
        request = self.message(1, "/new 新任务")
        self.feishu.fail_for = request.message_id
        with self.assertLogs("feishu_codex_bridge.bridge", level="WARNING"):
            await self.bridge.accept(request)
            await self.finish_jobs()
        self.assertFalse(self.codex.create_calls)
        self.feishu.fail_for = None
        await self.bridge.accept(request)
        await self.finish_jobs()
        await self.bridge.accept(request)
        await self.finish_jobs()
        self.assertEqual(len(self.codex.create_calls), 1)

    async def test_redelivery_after_list_change_cannot_retarget_send(self):
        await self.bridge.accept(self.message(1, "/list"))
        request = self.message(2, "/send 1 只给项目 A")
        self.feishu.fail_for = request.message_id
        with self.assertLogs("feishu_codex_bridge.bridge", level="WARNING"):
            await self.bridge.accept(request)
            await self.finish_jobs()
        self.feishu.fail_for = None
        self.codex.threads = [ThreadSummary("thread-b", "项目 B", "project-b", 0)]
        await self.bridge.accept(self.message(3, "/list"))
        await self.bridge.accept(request)
        await self.finish_jobs()
        self.assertFalse(self.codex.send_calls)
        self.assertIn("序号已变化", self.feishu.replies[-1][1])

    async def test_failed_final_reply_never_replays_codex(self):
        self.feishu.reply_markdown = AsyncMock(side_effect=FeishuError("timeout"))
        self.feishu.reply = AsyncMock(side_effect=FeishuError("timeout"))
        request = self.message(1, "/new 新任务")
        with self.assertLogs("feishu_codex_bridge.bridge", level="WARNING"):
            await self.bridge.accept(request)
            await self.finish_jobs()
        await self.bridge.accept(request)
        await self.finish_jobs()
        first, second = self.feishu.reply.await_args_list
        self.assertEqual(first, second)
        self.assertEqual(self.feishu.reply_markdown.await_args.kwargs, first.kwargs)
        self.assertEqual(len(self.codex.create_calls), 1)

    async def test_failed_steer_confirmation_never_resubmits_input(self):
        await self.bridge.accept(self.message(1, "/list"))
        self.codex.active_threads.add("thread-a")
        request = self.message(2, "/send 1 补充")
        self.feishu.fail_for = request.message_id
        with self.assertLogs("feishu_codex_bridge.bridge", level="WARNING"):
            await self.bridge.accept(request)
            await self.finish_jobs()
        self.feishu.fail_for = None
        await self.bridge.accept(request)
        await self.finish_jobs()
        self.assertEqual(self.codex.steer_calls, [("thread-a", "补充")])
        self.assertFalse(self.codex.send_calls)

    async def test_failed_start_releases_next_sender(self):
        await self.bridge.accept(self.message(1, "/list"))
        self.codex.send = AsyncMock(side_effect=[CodexError("启动失败"), "第二条完成"])
        await self.bridge.accept(self.message(2, "/send 1 第一条"))
        await self.bridge.accept(self.message(3, "/send 1 第二条"))
        await self.finish_jobs()
        self.assertEqual([call.args[1] for call in self.codex.send.await_args_list], ["第一条", "第二条"])
        self.assertFalse(self.bridge._sending)
        self.assertIn("第二条完成", self.feishu.quoted_replies[-1][1])

    async def test_history_does_not_block_listener_or_change_target(self):
        await self.bridge.accept(self.message(1, "/list"))
        waiting, resume = asyncio.Event(), asyncio.Event()
        self.codex.active_threads.add("thread-a")
        history = self.codex.history

        async def slow_history(*args):
            waiting.set()
            await resume.wait()
            return await history(*args)

        async def events():
            yield self.message(2, "/history 1")
            await waiting.wait()
            yield self.message(3, "/stop 1")
            self.codex.threads = [ThreadSummary("thread-b", "项目 B", "project-b", 0)]
            yield self.message(4, "/list")

        self.codex.history = slow_history
        self.feishu.events = events
        await asyncio.wait_for(self.bridge._listen(), 2)
        self.assertEqual(self.codex.stop_calls, ["thread-a"])
        resume.set()
        await self.finish_jobs()
        self.assertEqual(self.codex.history_calls, [("thread-a", 1, 5)])
        self.assertIn("项目 A", self.feishu.replies[-1][1])

    async def test_stop_for_idle_conversation_keeps_it_accessible(self):
        await self.bridge.accept(self.message(1, "/list"))
        await self.bridge.accept(self.message(2, "/stop 1"))
        self.assertIn("当前没有正在运行的轮次", self.feishu.replies[-1][1])
        self.assertEqual(self.codex.stop_calls, [])
        await self.bridge.accept(self.message(3, "/history 1"))
        await self.finish_jobs()
        self.assertEqual(self.codex.history_calls, [("thread-a", 1, 5)])


class StateAndConfigTests(unittest.TestCase):
    def test_snapshot_and_dedup_persist_and_instance_lock_is_released(self):
        with tempfile.TemporaryDirectory() as scratch:
            db = Path(scratch) / "bridge" / "state.sqlite3"
            with State(db) as first, first.running_instance():
                self.assertTrue(first.claim("om_1"))
                first.save_list("ou_1", "oc_1", [("thread-a", "项目 A")])
                with State(db) as duplicate:
                    with self.assertRaisesRegex(OSError, "桥接进程"):
                        with duplicate.running_instance():
                            self.fail("a second worker acquired the same state lock")
            with State(db) as restored, restored.running_instance():
                self.assertFalse(restored.claim("om_1"))
                self.assertEqual(restored.target("ou_1", "oc_1", 1), ("thread-a", "项目 A"))
                self.assertIsNone(restored.target("ou_other", "oc_1", 1))

    def test_config_resolves_relative_paths_and_rejects_unknown_fields(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            config = root / "config.json"
            options = {"owner_open_id": "ou_owner", "codex_home": "profile", "state_db": "state.sqlite3"}
            config.write_text(json.dumps(options), encoding="utf-8")
            settings = load_settings(config)
            self.assertEqual(settings.codex_environment()["CODEX_HOME"], str(root / "profile"))
            self.assertEqual(settings.state_db, root / "state.sqlite3")
            self.assertEqual(settings.new_thread_cwd, root)
            config.write_text(json.dumps({**options, "page_szie": 10}), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "page_szie"):
                load_settings(config)

    def test_new_thread_cwd_resolves_relative_directory(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            config = root / "config.json"
            config.write_text('{"owner_open_id":"ou_owner","new_thread_cwd":"project"}', encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "new_thread_cwd"):
                load_settings(config)
            (root / "project").mkdir()
            self.assertEqual(load_settings(config).new_thread_cwd, root / "project")

    def test_invalid_timezone_raises_a_config_error(self):
        with tempfile.TemporaryDirectory() as scratch:
            config = Path(scratch) / "config.json"
            config.write_text('{"owner_open_id":"ou_owner","timezone":"../invalid"}', encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "时区"):
                load_settings(config)

    def test_codex_socket_keeps_the_stable_symlink_path(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            config = root / "config.json"
            config.write_text('{"owner_open_id":"ou_owner","codex_socket":"control.sock"}', encoding="utf-8")
            stable_path = root / "control.sock"
            try:
                stable_path.symlink_to(root / "old-daemon.sock")
            except (NotImplementedError, OSError):
                self.skipTest("Symlinks are not available")
            self.assertEqual(load_settings(config).codex_socket, stable_path)
