import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from feishu_codex_bridge.bridge import Bridge
from feishu_codex_bridge.codex import HistoryPage, ThreadPage, ThreadSummary
from feishu_codex_bridge.config import ConfigError, load_settings
from feishu_codex_bridge.feishu import FeishuError, Message
from feishu_codex_bridge.state import State


class FakeFeishu:
    def __init__(self):
        self.replies = []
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

    async def send(self, thread_id, prompt):
        self.send_calls.append((thread_id, prompt))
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

    async def create(self, cwd, prompt):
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

    async def finish_jobs(self):
        worker = asyncio.create_task(self.bridge._work())
        try:
            await asyncio.wait_for(self.bridge.jobs.join(), 2)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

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
        self.assertEqual(self.codex.send_calls, [("thread-a", "第一行\n第二行"), ("thread-b", "更新文档")])
        self.assertIn("| 1 | 未加载 | 项目 A |", self.feishu.replies[0][1])
        self.assertNotIn("thread-a", self.feishu.replies[0][1])
        self.assertEqual([title for _, title, _ in self.feishu.posts], ["Codex 会话 · 第 1 页", "Codex 会话 · 第 2 页"])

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
        self.assertIn("新会话已收到第一条消息。", self.feishu.replies[-1][1])
        await self.bridge.accept(self.message(2, "/list"))
        self.assertIn("| 1 | 未加载 | 新测试会话 |", self.feishu.replies[-1][1])
        await self.bridge.accept(self.message(3, "/send 1 继续"))
        await self.finish_jobs()
        self.assertEqual(self.codex.send_calls, [("new-thread", "继续")])
        self.assertEqual(set(self.feishu.chat_ids), {"oc_private"})

    async def test_new_without_a_prompt_is_not_enqueued(self):
        await self.bridge.accept(self.message(1, "/new"))
        self.assertTrue(self.bridge.jobs.empty())
        self.assertIn("/new 消息", self.feishu.replies[-1][1])

    async def test_failed_list_invalidates_previous_numbering(self):
        await self.bridge.accept(self.message(1, "/list"))
        self.feishu.fail_for = "om_2"
        with self.assertLogs("feishu_codex_bridge.bridge", level="WARNING"):
            await self.bridge.accept(self.message(2, "/list"))
        await self.bridge.accept(self.message(3, "/send 1 测试"))
        self.assertTrue(self.bridge.jobs.empty())
        self.assertIn("请先发 /list", self.feishu.replies[-1][1])

    async def test_out_of_range_selection_produces_no_codex_turn(self):
        await self.bridge.accept(self.message(1, "/list"))
        await self.bridge.accept(self.message(2, "/send 2 检查"))
        self.assertTrue(self.bridge.jobs.empty())
        self.assertIn("请先发 /list", self.feishu.replies[-1][1])

    async def test_list_displays_status_from_app_server(self):
        self.codex.threads = [
            ThreadSummary("thread-a", "项目 A", "project-a", 0, "active"),
            ThreadSummary("thread-b", "项目 B", "project-b", 0, "active", ("waitingOnApproval",)),
            ThreadSummary("thread-c", "项目 C", "project-c", 0, "idle"),
        ]
        await self.bridge.accept(self.message(1, "/list"))
        text = self.feishu.replies[-1][1]
        self.assertIn("| 序号 | 状态 | 会话 | 项目 | 更新时间 |", text)
        self.assertIn("| 1 | 运行中 | 项目 A |", text)
        self.assertIn("| 2 | 等待审批 | 项目 B |", text)
        self.assertIn("| 3 | 空闲 | 项目 C |", text)

    async def test_list_escapes_markup_and_preserves_numbered_routing(self):
        title = "项目 | **A** <at id=all>\n第二行"
        self.codex.threads = [ThreadSummary("thread-a", title, r"a\|b", 0)]
        await self.bridge.accept(self.message(1, "/list"))
        text = self.feishu.posts[-1][2]
        self.assertIn(r"项目 \| \*\*A\*\* \<at id\=all\> 第二行 | a\\\|b | —", text)
        self.assertEqual(self.state.target("ou_owner", "oc_private", 1), ("thread-a", title.replace("\n", " ")))

    async def test_supplement_and_stop_do_not_wait_behind_running_send(self):
        self.codex.block_send = True
        await self.bridge.accept(self.message(1, "/list"))
        await self.bridge.accept(self.message(2, "/send 1 开始任务"))
        worker = asyncio.create_task(self.bridge._work())
        try:
            await asyncio.wait_for(self.codex.send_started.wait(), 2)
            await self.bridge.accept(self.message(3, "/send 1 优先检查测试"))
            self.assertEqual(self.codex.steer_calls, [("thread-a", "优先检查测试")])
            self.assertIn("已补充到正在运行的轮次", self.feishu.replies[-1][1])
            await self.bridge.accept(self.message(4, "/stop 1"))
            await asyncio.wait_for(self.bridge.jobs.join(), 2)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(self.codex.stop_calls, ["thread-a"])
        self.assertEqual(self.codex.send_calls, [("thread-a", "开始任务")])
        self.assertTrue(any("已发送停止当前轮次的请求" in text for _, text, _ in self.feishu.replies))

    async def test_stop_for_idle_conversation_keeps_it_accessible(self):
        await self.bridge.accept(self.message(1, "/list"))
        await self.bridge.accept(self.message(2, "/stop 1"))
        self.assertIn("当前没有正在运行的轮次", self.feishu.replies[-1][1])
        self.assertEqual(self.codex.stop_calls, [])
        await self.bridge.accept(self.message(3, "/history 1"))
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
