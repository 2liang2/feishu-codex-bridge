"""Exercise the card renderer, CLI event shape, router and SQLite bindings together."""

import asyncio
import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from feishu_codex_bridge.bridge import Bridge
from feishu_codex_bridge.cli import _configure_cards
from feishu_codex_bridge.codex import CodexClient, CodexError, HistoryPage, ThreadPage, ThreadSummary
from feishu_codex_bridge.config import ConfigError, load_settings
from feishu_codex_bridge.feishu import FeishuClient, FeishuError, Message, _parse_card_action
from feishu_codex_bridge.models import ModelCatalog, ModelOption, NewSettings
from feishu_codex_bridge.progress import Progress
from feishu_codex_bridge.questions import Choice, Question, QuestionRequest
from feishu_codex_bridge.state import State


def buttons(node):
    if isinstance(node, dict):
        if node.get("tag") == "button":
            yield node
        for value in node.values():
            yield from buttons(value)
    elif isinstance(node, list):
        for item in node:
            yield from buttons(item)


class InteractionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.json"
        self.path.write_text('{"owner_open_id":"ou_me"}')
        self.settings = load_settings(self.path)
        self.state = State(self.settings.state_db)
        self.state.__enter__()
        self.addCleanup(self.state.__exit__, None, None, None)
        self.codex = AsyncMock(spec=CodexClient)
        self.catalog = ModelCatalog((
            ModelOption("first", "第一模型", ("medium", "high", "ultra"), "medium"),
            ModelOption("second", "第二模型", ("low", "high"), "low"),
        ), NewSettings("first", "ultra", "danger-full-access"))
        self.codex.model_catalog.return_value = self.catalog
        self.codex.list_threads.return_value = ThreadPage([
            ThreadSummary("a", "项目 A", "app", 0, "active"),
            ThreadSummary("b", "项目 B", "demo", 0, "idle"),
        ], True)
        self.codex.active_turn_id.return_value = "turn-a"
        self.progress = Progress("a", "turn-a", "active", (("修改代码", "inProgress"),), "正在验证")
        self.codex.status.return_value = self.progress
        self.codex.steer_if_running.return_value = False
        self.codex.summarize.return_value = "实际摘要"
        self.feishu = AsyncMock(spec=FeishuClient)
        self.feishu.cards_enabled = True
        self.views = {}
        self.question_cards = asyncio.Queue()
        self.counter = 0

        async def send(chat_id, card, **kwargs):
            key = f"om_card{len(self.views)}"
            self.views[key] = card
            if any(b.get("name", "").startswith("answer_") for b in buttons(card)):
                self.question_cards.put_nowait(key)
            return key

        async def patch(message_id, card):
            self.assertIn(message_id, self.views)
            self.views[message_id] = card

        self.feishu.send_card.side_effect = send
        self.feishu.patch_card.side_effect = patch
        self.bridge = Bridge(self.settings, self.state, self.feishu, self.codex)

    async def asyncTearDown(self):
        jobs = tuple(self.bridge._jobs)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def drain(self):
        await asyncio.wait_for(asyncio.gather(*self.bridge._jobs), 3)

    async def command(self, text):
        self.counter += 1
        await self.bridge.accept(Message(f"om_msg{self.counter}", "oc_chat", "ou_me", text))

    def click(self, key, action, index=0, prompt="测试"):
        self.counter += 1
        for button in buttons(self.views[key]):
            value = button.get("behaviors", [{}])[0].get("value", {})
            name = button.get("name", "")
            if action == "submit" and name.startswith("submit_"):
                form = {"prompt": prompt}
            elif value.get("action") == action and value.get("index", 0) == index:
                form = {}
            else:
                continue
            event = _parse_card_action(json.dumps({
                "type": "card.action.trigger", "host": "im_message", "action_tag": "button",
                "event_id": f"event_{self.counter}", "operator_id": "ou_me", "chat_id": "oc_chat",
                "message_id": key, "action_value": json.dumps(value), "action_name": name,
                "form_value": json.dumps(form),
            }).encode())
            self.assertIsNotNone(event)
            return event
        self.fail(f"missing button {key} {action} {index}")

    async def test_preflight_fallback_keeps_status_available_without_inference(self):
        self.feishu.doctor_cards.side_effect = FeishuError("blocked")
        self.feishu.retry_cards.return_value = False
        with self.assertLogs(level="WARNING"):
            await _configure_cards(self.feishu, True)
        self.bridge = Bridge(self.settings, self.state, self.feishu, self.codex)
        await self.command("/list")
        await self.command("/status 1")
        await self.drain()
        self.assertIn("修改代码", self.feishu.send.await_args.args[1])
        self.codex.status.assert_awaited_once_with("a")
        self.feishu.send_card.assert_not_called()
        self.codex.summarize.assert_not_called()
        self.codex.create.assert_not_called()

    async def test_list_enables_newly_published_callback_without_restart(self):
        transport = FeishuClient("unused")
        transport.doctor_cards = AsyncMock(side_effect=[FeishuError("blocked"), None])
        transport.send_card = self.feishu.send_card
        listening = asyncio.Event()

        async def consume(key, queue):
            if key == "card.action.trigger":
                listening.set()
            else:
                await queue.put(Message("om_trigger", "oc_chat", "ou_me", "/list"))
            await asyncio.Event().wait()

        transport._consume = consume
        with self.assertLogs(level="WARNING"):
            await _configure_cards(transport, True)
        self.bridge = Bridge(self.settings, self.state, transport, self.codex)
        events = transport.events()
        try:
            await self.bridge.accept(await asyncio.wait_for(anext(events), 1))
            await asyncio.wait_for(listening.wait(), 1)
            self.assertTrue(transport.cards_enabled)
            self.assertEqual(transport.doctor_cards.await_count, 2)
            self.assertIn("om_card0", self.views)
        finally:
            await events.aclose()

    async def test_explicit_opt_out_and_config_validation(self):
        await _configure_cards(self.feishu, False)
        self.feishu.doctor_cards.assert_not_called()
        self.assertFalse(self.feishu.cards_enabled)
        self.path.write_text('{"owner_open_id":"ou_me","cards_enabled":"false"}')
        with self.assertRaises(ConfigError):
            load_settings(self.path)

    async def test_list_paging_updates_numbering_rejects_stale_buttons(self):
        await self.command("/list")
        self.codex.list_threads.assert_awaited_once_with(1, 5)
        stale = self.click("om_card0", "send", 1)
        self.codex.list_threads.return_value = ThreadPage([ThreadSummary("c", "项目 C", "demo", 0)], False)
        await self.bridge.accept(self.click("om_card0", "next"))
        self.codex.list_threads.assert_awaited_with(2, 5)
        self.assertEqual(self.state.target("ou_me", "oc_chat", 1), ("c", "项目 C"))
        await self.bridge.accept(stale)
        self.assertEqual(len(self.views), 1)
        self.assertIn("已变化", self.feishu.send.await_args.args[1])
        await self.bridge.accept(self.click("om_card0", "prev"))
        self.codex.list_threads.assert_awaited_with(1, 5)

    async def test_callback_rejects_foreign_user_chat_and_card_even_without_chat_filter(self):
        await self.command("/list")
        event = self.click("om_card0", "new")
        for bad in (replace(event, operator_id="ou_other"), replace(event, chat_id="oc_else"),
                    replace(event, message_id="om_forwarded")):
            await self.bridge.accept(bad)
        self.assertEqual(len(self.views), 1)
        await self.bridge.accept(event)
        await self.bridge.accept(event)
        self.assertEqual(len(self.views), 2)
        await self.bridge.accept(self.click("om_card1", "cancel"))
        self.assertFalse(list(buttons(self.views["om_card1"])))
        self.codex.create.assert_not_called()

    async def test_old_card_targets_original_thread_and_restart_keeps_bindings(self):
        await self.command("/list")
        old = self.click("om_card0", "status", 1)
        self.codex.list_threads.return_value = ThreadPage([ThreadSummary("c", "更新", "demo", 0)], False)
        await self.command("/list")
        with State(self.settings.state_db) as other:
            self.bridge = Bridge(self.settings, other, self.feishu, self.codex)
            await self.bridge.accept(old)
            await self.drain()
            self.codex.status.assert_awaited_once_with("a")
            await self.bridge.accept(self.click("om_card0", "refresh"))
            self.assertEqual(self.codex.list_threads.await_count, 2)
            self.assertEqual(other.target("ou_me", "oc_chat", 1)[0], "c")
            self.codex.status.return_value = Progress("a", None, "idle")
            await self.bridge.accept(self.click("om_card2", "refresh"))
            await self.drain()
            self.assertIn("空闲", str(self.views["om_card2"]))

    async def test_confirmation_bound_to_original_turn_and_consumed_once(self):
        await self.command("/list")
        await self.bridge.accept(self.click("om_card0", "stop", 1))
        self.codex.stop_if_running.assert_not_called()
        confirm = self.click("om_card1", "confirm_stop")
        self.codex.stop_if_running.side_effect = CodexError("目标轮次已变化")
        await self.bridge.accept(confirm)
        await self.bridge.accept(replace(confirm, event_id="second"))
        self.codex.stop_if_running.assert_awaited_once_with("a", expected_turn_id="turn-a")
        self.assertIn("目标轮次已变化", str(self.views["om_card1"]))
        self.codex.active_turn_id.return_value = "turn-b"
        await self.bridge.accept(self.click("om_card0", "stop", 1))
        self.assertEqual(len(self.views), 2)

    async def test_supplement_never_becomes_a_new_turn(self):
        await self.command("/list")
        await self.bridge.accept(self.click("om_card0", "send", 1))
        submit = self.click("om_card1", "submit", prompt="补充说明")
        await self.bridge.accept(submit)
        await self.bridge.accept(replace(submit, event_id="second"))
        await self.drain()
        self.codex.steer_if_running.assert_awaited_once_with("a", "补充说明", expected_turn_id="turn-a")
        self.codex.send.assert_not_called()
        self.assertIn("未提交", str(self.views["om_card1"]))

    def model_event(self, key, action, **fields):
        self.counter += 1
        value = {}
        if action == "pick_model":
            controls = self.views[key]["body"]["elements"]
            control, = (item for item in controls if item.get("name") == "model")
            value = control["behaviors"][0]["value"]
            name, tag, option = control["name"], control["tag"], fields.pop("model")
        else:
            name, = (b["name"] for b in buttons(self.views[key]) if b.get("name", "").startswith(action + "_"))
            tag, option = "button", ""
        event = _parse_card_action(json.dumps({
            "type": "card.action.trigger", "host": "im_message", "action_tag": tag,
            "event_id": f"event_{self.counter}", "operator_id": "ou_me", "chat_id": "oc_chat",
            "message_id": key, "action_value": json.dumps(value), "action_name": name,
            "option": option, "form_value": json.dumps(fields),
        }).encode())
        self.assertIsNotNone(event)
        return event

    def stored(self):
        return self.state.new_settings("ou_me", "oc_chat")

    async def test_model_picker_effective_defaults_dependent_effort_and_persistent_selection(self):
        await self.command("/model")
        key = "om_card0"
        self.assertIn("Ultra", str(self.views[key]))
        old = self.model_event(key, "save_model", effort="ultra", sandbox="danger-full-access")
        await self.bridge.accept(self.model_event(key, "pick_model", model="second"))
        self.assertNotIn("Ultra", str(self.views[key]))
        self.assertIn("Low", str(self.views[key]))
        current = self.state.card(key, "ou_me", "oc_chat")
        self.assertEqual(current.selection, NewSettings("second", "low", "danger-full-access"))
        self.assertEqual(self.stored(), (None, 0))
        await self.bridge.accept(old)
        self.assertEqual(self.stored(), (None, 0))
        save = self.model_event(key, "save_model", effort="high", sandbox="read-only")
        await self.bridge.accept(save)
        await self.bridge.accept(replace(save, event_id="twice"))
        chosen = NewSettings("second", "high", "read-only")
        self.assertEqual(self.stored(), (chosen, 1))
        self.assertIn("第二模型 · High · 只读", str(self.views[key]))
        self.assertFalse(list(buttons(self.views[key])))
        self.assertEqual(self.state.new_settings("ou_me", "oc_other"), (None, 0))
        self.assertEqual(self.state.new_settings("ou_other", "oc_chat"), (None, 0))
        self.codex.create.assert_not_called()
        self.codex.send.assert_not_called()
        self.codex.model_catalog.assert_awaited_with(self.settings.new_thread_cwd)
        self.codex.create.return_value = "完成"
        with State(self.settings.state_db) as reopened:
            self.bridge = Bridge(self.settings, reopened, self.feishu, self.codex)
            await self.command("/new 应该使用新配置")
            await self.drain()
        self.assertEqual(self.codex.create.await_args.kwargs["settings"], chosen)

    async def test_invalid_or_foreign_model_actions_cannot_overwrite_settings(self):
        await self.command("/model")
        key = "om_card0"
        valid = self.model_event(key, "save_model", effort="high", sandbox="read-only")
        for event in (
            replace(valid, operator_id="ou_other"), replace(valid, chat_id="oc_other"),
            replace(valid, message_id="om_nope"),
            self.model_event(key, "save_model", effort="low", sandbox="danger-full-access"),
            self.model_event(key, "save_model", effort="high", sandbox="other"),
        ):
            await self.bridge.accept(event)
            self.assertEqual(self.stored(), (None, 0))
        await self.bridge.accept(valid)
        self.assertEqual(self.stored()[0].sandbox, "read-only")
        await self.command("/list")
        await self.command("/send 2 继续原会话")
        self.codex.send.return_value = "完成"
        await self.drain()
        self.assertNotIn("settings", self.codex.send.await_args.kwargs)
        self.codex.create.assert_not_called()

    async def test_failed_model_switch_invalidates_old_form_before_an_ambiguous_save(self):
        for failure in ("unknown", "api", "patch"):
            with self.subTest(failure=failure):
                await self.command("/model")
                key = next(reversed(self.views))
                save = self.model_event(key, "save_model", effort="high", sandbox="danger-full-access")
                change = self.model_event(key, "pick_model", model="unknown" if failure == "unknown" else "second")
                if failure == "api":
                    self.codex.model_catalog.side_effect = CodexError("模型列表不可用")
                if failure == "patch":
                    self.feishu.patch_card.side_effect = FeishuError("timeout")
                await self.bridge.accept(change)
                self.codex.model_catalog.side_effect = None
                await self.bridge.accept(save)
                self.assertEqual(self.stored(), (None, 0))

    async def test_redelivered_new_command_cannot_inherit_a_permission_change(self):
        self.state.save_new_settings("ou_me", "oc_chat", NewSettings("first", "high", "read-only"), 0)
        self.feishu.send_card.side_effect = FeishuError("timeout")
        self.feishu.send.side_effect = FeishuError("timeout")
        command = Message("om_original", "oc_chat", "ou_me", "/new 测试")
        with self.assertLogs(level="WARNING"):
            await self.bridge.accept(command)
            await self.drain()
        self.state.save_new_settings("ou_me", "oc_chat", None, 1)
        self.feishu.send.side_effect = None
        await self.bridge.accept(command)
        await self.drain()
        self.codex.create.assert_not_called()
        self.assertIn("新会话设置已变化", self.feishu.send.await_args.args[1])

    async def test_reset_needs_save_cancel_and_old_editor_cannot_change_newer_choice(self):
        await self.command("/model")
        await self.command("/model")
        stale = self.model_event("om_card0", "save_model", effort="high", sandbox="danger-full-access")
        await self.bridge.accept(self.model_event("om_card1", "save_model", effort="medium", sandbox="read-only"))
        await self.bridge.accept(stale)
        self.assertIn("已变化", self.feishu.send.await_args.args[1])
        await self.command("/model")
        await self.bridge.accept(self.click("om_card2", "reset_model"))
        self.assertIn("待恢复", str(self.views["om_card2"]))
        await self.bridge.accept(self.click("om_card2", "cancel"))
        self.assertEqual(self.stored(), (NewSettings("first", "medium", "read-only"), 1))
        await self.command("/model")
        await self.bridge.accept(self.click("om_card3", "reset_model"))
        await self.bridge.accept(self.model_event("om_card3", "save_model", effort="ultra", sandbox="danger-full-access"))
        self.assertEqual(self.stored(), (None, 2))
        self.assertFalse(self.state.save_new_settings("ou_me", "oc_chat", self.catalog.defaults, 0))
        self.codex.create.return_value = "已恢复"
        await self.command("/new 使用默认设置")
        await self.drain()
        self.assertNotIn("settings", self.codex.create.await_args.kwargs)

    async def test_edit_new_returns_unsent_draft_without_persisting_or_starting_it(self):
        await self.command("/list")
        await self.bridge.accept(self.click("om_card0", "new"))
        key = "om_card1"
        self.assertIn("第一模型 · Ultra · 完全访问", str(self.views[key]))
        await self.bridge.accept(self.click(key, "submit", prompt="  "))
        self.assertIn("填写", self.feishu.send.await_args.args[1])
        text = "尚未发送的草稿\n第二行"
        await self.bridge.accept(self.model_event(key, "edit_model", prompt=text))
        await self.bridge.accept(self.model_event(key, "pick_model", model="second"))
        await self.bridge.accept(self.click(key, "cancel"))
        self.assertIn(text, str(self.views[key]).replace("\\n", "\n"))
        self.assertEqual(self.stored(), (None, 0))
        await self.bridge.accept(self.model_event(key, "edit_model", prompt=text))
        await self.bridge.accept(self.model_event(key, "save_model", effort="high", sandbox="workspace-write"))
        self.assertIn("第一模型 · High · 工作区可写", str(self.views[key]))
        self.assertIn(text, str(self.views[key]).replace("\\n", "\n"))
        self.assertNotIn("尚未发送", "\n".join(self.state.db.iterdump()))
        self.codex.create.assert_not_called()
        submit = self.click(key, "submit", prompt=text)
        self.codex.create.return_value = "完成"
        await self.bridge.accept(submit)
        await self.bridge.accept(replace(submit, event_id="duplicate"))
        await self.drain()
        self.codex.create.assert_awaited_once()
        self.assertEqual(self.codex.create.await_args.args[1], text)
        self.assertEqual(self.codex.create.await_args.kwargs["settings"], self.stored()[0])

    async def test_new_form_must_show_changed_permissions_before_launch(self):
        await self.command("/list")
        await self.bridge.accept(self.click("om_card0", "new"))
        key = "om_card1"
        submit = self.click(key, "submit", prompt="保留输入")
        await self.command("/model")
        await self.bridge.accept(self.model_event("om_card2", "save_model", effort="high", sandbox="read-only"))
        await self.bridge.accept(submit)
        self.assertIn("重新发送", str(self.views[key]))
        self.assertIn("保留输入", str(self.views[key]))
        self.assertIn("只读", str(self.views[key]))
        self.codex.create.assert_not_called()
        self.codex.create.return_value = "好的"
        await self.bridge.accept(self.click(key, "submit", prompt="保留输入"))
        await self.drain()
        self.assertEqual(self.codex.create.await_args.kwargs["settings"].sandbox, "read-only")

    async def test_removed_model_fails_closed_can_be_reselected_with_same_permissions(self):
        selected = NewSettings("gone", "high", "read-only")
        self.state.save_new_settings("ou_me", "oc_chat", selected, 0)
        await self.command("/new 不能悄悄切换")
        await self.drain()
        self.assertIn("不再可用", self.feishu.reply.await_args.args[1])
        self.codex.create.assert_not_called()
        await self.command("/model")
        key = "om_card0"
        self.assertIn("原设置已不可用", str(self.views[key]))
        self.assertEqual(self.state.card(key, "ou_me", "oc_chat").selection.sandbox, "read-only")
        self.assertEqual(self.stored()[0], selected)
        await self.bridge.accept(self.model_event(key, "save_model", effort="high", sandbox="read-only"))
        self.assertEqual(self.stored()[0], NewSettings("first", "high", "read-only"))

    async def test_disabled_cards_show_profile_and_reject_unsolicited_model_parameters(self):
        self.bridge = Bridge(replace(self.settings, cards_enabled=False), self.state, self.feishu, self.codex)
        await self.command("/model other")
        self.codex.model_catalog.assert_not_called()
        await self.command("/model")
        self.assertIn("第一模型 · Ultra · 完全访问", self.feishu.send.await_args.args[1])
        self.assertEqual(self.stored(), (None, 0))
        self.feishu.send_card.assert_not_called()
        self.codex.create.assert_not_called()

    async def test_new_form_single_use_and_finish_on_same_card(self):
        async def create(cwd, prompt, *, on_progress, on_question, settings):
            self.assertEqual(settings, self.catalog.defaults)
            on_progress(Progress("new-id", "turn", "active"))
            on_progress(Progress("new-id", "turn", "completed"))
            return "新建结果"

        self.codex.create.side_effect = create
        await self.command("/list")
        await self.bridge.accept(self.click("om_card0", "new"))
        submit = self.click("om_card1", "submit")
        await self.bridge.accept(submit)
        await self.bridge.accept(replace(submit, event_id="duplicate"))
        await self.drain()
        self.codex.create.assert_awaited_once()
        self.assertEqual(len(self.views), 2)
        self.assertIn("已完成", str(self.views["om_card1"]))
        self.assertEqual(self.state.card("om_card1", "ou_me", "oc_chat").targets[0].thread_id, "new-id")
        self.feishu.reply_markdown.assert_awaited_once()
        self.assertEqual(self.feishu.reply_markdown.await_args.args[0], "om_card1")
        self.assertIn("新建结果", self.feishu.reply_markdown.await_args.args[1])

    async def start_questions(self, *requests, existing=False):
        async def run(target, prompt, *, on_question, on_progress=None, started=None):
            if started:
                started.set()
            for request in requests:
                on_question(request)
            for request in requests:
                await request.closed.wait()
            return "问答结束"

        if existing:
            self.codex.send.side_effect = run
            await self.command("/list")
            await self.command("/send 2 继续")
        else:
            self.codex.create.side_effect = run
            await self.command("/new 测试问答")

    async def next_question_card(self):
        return await asyncio.wait_for(self.question_cards.get(), 2)

    def answer(self, key, **fields):
        self.counter += 1
        submit, = (button for button in buttons(self.views[key]) if button.get("form_action_type") == "submit")
        action = _parse_card_action(json.dumps({
            "header": {"event_type": "card.action.trigger", "event_id": f"event_{self.counter}"},
            "event": {
                "operator": {"open_id": "ou_me"}, "host": "im_message",
                "context": {"open_message_id": key, "open_chat_id": "oc_chat"},
                "action": {"tag": "button", "name": submit["name"], "form_value": fields},
            },
        }).encode())
        self.assertIsNotNone(action)
        return action

    async def test_new_task_reopens_question_from_list_and_accepts_original_form_only_once(self):
        request = QuestionRequest("a", "turn-a", (
            Question("language", "语言", "选什么语言？", (Choice("中文"), Choice("英文"))),
            Question("title", "标题", "输入标题"),
        ), AsyncMock())
        await self.start_questions(request)
        original = await self.next_question_card()
        self.assertIn("选什么语言", str(self.views[original]))
        self.codex.active_turn_id.return_value = "another-turn"
        await self.command("/list")
        listing = self.views[next(reversed(self.views))]
        self.assertNotIn("answer", [b["behaviors"][0]["value"]["action"] for b in buttons(listing)])
        self.codex.active_turn_id.return_value = "turn-a"
        await self.command("/list")
        listing = next(reversed(self.views))
        await self.bridge.accept(self.click(listing, "answer", 1))
        reopened = await self.next_question_card()
        self.assertNotEqual(original, reopened)
        self.codex.replay_question.assert_not_called()
        submit = self.answer(original, choice_0="0", text_1="使用说明")
        duplicate = self.answer(reopened, choice_0="1", text_1="另一份")
        await self.bridge.accept(submit)
        await self.bridge.accept(submit)
        await self.bridge.accept(duplicate)
        await self.drain()
        request.respond.assert_awaited_once_with({"language": "中文", "title": "使用说明"})
        for key in (original, reopened):
            self.assertIn("已提交回答", str(self.views[key]))
            self.assertFalse(list(buttons(self.views[key])))
            self.assertIsNone(self.state.card(key, "ou_me", "oc_chat"))
        self.codex.create.assert_awaited_once()
        self.codex.send.assert_not_called()
        self.feishu.reply_markdown.assert_awaited_once()
        self.assertIn("问答结束", self.feishu.reply_markdown.await_args.args[1])

    async def test_reopening_two_questions_in_one_turn_uses_distinct_delivery_keys(self):
        first, second = [
            QuestionRequest("a", "turn-a", (Question("value", "", title),), AsyncMock())
            for title in ("颜色", "字体")
        ]
        await self.start_questions(first, second)
        await self.next_question_card()
        await self.next_question_card()
        await self.command("/list")
        await self.command("/answer 1")
        reopened = [await self.next_question_card(), await self.next_question_card()]
        deliveries = [
            (call.kwargs["request_id"], call.kwargs["key_suffix"]) for call in self.feishu.send_card.await_args_list
            if any(b.get("name", "").startswith("answer_") for b in buttons(call.args[1]))
        ]
        self.assertEqual(len(set(deliveries)), 4)
        for key in reversed(reopened):
            await self.bridge.accept(self.answer(key, text_0="蓝色" if "颜色" in str(self.views[key]) else "仿宋"))
        await self.drain()
        first.respond.assert_awaited_once_with({"value": "蓝色"})
        second.respond.assert_awaited_once_with({"value": "仿宋"})

    async def test_question_rejects_wrong_owner_chat_or_invalid_input_before_valid_cancel(self):
        request = QuestionRequest("b", "turn-b", (Question("title", "", "标题"),), AsyncMock())
        await self.start_questions(request, existing=True)
        key = await self.next_question_card()
        submit = self.answer(key, text_0="标题")
        for action in (
            replace(submit, operator_id="ou_other", event_id="other_user"),
            replace(submit, chat_id="oc_other", event_id="other_chat"),
            replace(submit, message_id="om_unrelated", event_id="other_card"),
            replace(submit, revision="wrong", event_id="old_revision"),
            self.answer(key, text_0="   "),
        ):
            await self.bridge.accept(action)
        await asyncio.sleep(0)  # Let the background submission validate the empty answer.
        request.respond.assert_not_called()
        self.assertTrue(request.active)
        self.assertIn("第 1 题", self.feishu.send.await_args.args[1])
        await self.bridge.accept(self.click(key, "cancel_question"))
        await self.bridge.accept(submit)
        await self.drain()
        request.respond.assert_awaited_once_with({})
        self.assertIn("已取消回答", str(self.views[key]))
        self.codex.stop_if_running.assert_not_called()
        self.codex.send.assert_awaited_once()
        self.assertEqual(self.codex.send.await_args.args, ("b", "继续"))

    async def test_expired_question_drops_late_card_and_text_submissions(self):
        request = QuestionRequest("a", "turn-a", (Question("color", "", "颜色"),), AsyncMock())
        await self.start_questions(request)
        key = await self.next_question_card()
        submit = self.answer(key, text_0="蓝色")
        request.expire()
        await self.bridge.accept(submit)
        await self.drain()
        self.assertFalse(list(buttons(self.views[key])))
        self.assertIn("已失效", str(self.views[key]))
        await self.command(f"/answer {submit.revision} 蓝色")
        self.assertIn("已失效", self.feishu.send.await_args.args[1])
        request.respond.assert_not_called()

    async def question_text(self, request):
        delivered = asyncio.Event()
        parts = []

        async def capture(chat_id, body, **kwargs):
            parts.append(body)
            if "/cancel" in body:
                delivered.set()

        self.feishu.send.side_effect = capture
        await self.start_questions(request)
        await asyncio.wait_for(delivered.wait(), 2)
        instructions = "\n".join(parts)
        self.assertIn("/answer q", instructions)
        return instructions, instructions.split("/answer ", 1)[1].split()[0]

    async def test_text_only_question_checks_owner_chat_and_accepts_numbered_answers(self):
        self.bridge = Bridge(replace(self.settings, cards_enabled=False), self.state, self.feishu, self.codex)
        request = QuestionRequest("a", "turn-a", (
            Question("language", "", "语言", (Choice("中文"), Choice("英文"))),
            Question("title", "", "标题"),
        ), AsyncMock())
        instructions, token = await self.question_text(request)
        self.feishu.send_card.assert_not_called()
        self.assertIn("2. 英文", instructions)
        reply = f"/answer {token} 2\n说明"
        await self.bridge.accept(Message("om_other", "oc_chat", "ou_other", reply))
        await self.bridge.accept(Message("om_other_chat", "oc_other", "ou_me", reply))
        await self.command(f"/answer {token} 1")
        request.respond.assert_not_called()
        await self.command(reply)
        await self.command(reply)
        await self.drain()
        request.respond.assert_awaited_once_with({"language": "英文", "title": "说明"})

    async def test_oversized_question_falls_back_to_complete_text_and_allows_cancel(self):
        body = "长" * 11000 + "末尾"
        request = QuestionRequest("a", "turn-a", (Question("long", "", body),), AsyncMock())
        instructions, token = await self.question_text(request)
        self.assertEqual(instructions.count("长"), 11000)
        self.assertIn("末尾", instructions)
        self.feishu.send_card.assert_awaited_once()  # Only the task receipt.
        await self.command(f"/answer {token} /cancel")
        await self.drain()
        request.respond.assert_awaited_once_with({})

    async def test_shared_desktop_question_replays_only_on_explicit_open(self):
        settings = replace(self.settings, codex_socket=self.path.parent / "fake.sock")
        self.bridge = Bridge(settings, self.state, self.feishu, self.codex)
        self.codex.list_threads.return_value = ThreadPage([
            ThreadSummary("a", "待回答", "app", 0, "active", ("waitingOnUserInput",)),
            ThreadSummary("b", "待审批", "app", 0, "active", ("waitingOnUserInput", "waitingOnApproval")),
            ThreadSummary("c", "轮次不明", "app", 0, "active", ("waitingOnUserInput",)),
        ], False)
        self.codex.active_turn_id.side_effect = lambda key: {"a": "turn-a", "b": "turn-b", "c": None}[key]
        request = QuestionRequest("a", "turn-a", (Question("title", "", "标题"),), AsyncMock())

        async def replay(thread_id, turn_id, on_question):
            on_question(request)
            await request.closed.wait()

        self.codex.replay_question.side_effect = replay
        await self.command("/list")
        self.codex.replay_question.assert_not_called()
        actions = [b["behaviors"][0]["value"] for b in buttons(self.views["om_card0"])]
        self.assertEqual([item["index"] for item in actions if item["action"] == "answer"], [1])
        await self.bridge.accept(self.click("om_card0", "answer", 1))
        key = await self.next_question_card()
        self.codex.replay_question.assert_awaited_once()
        self.assertEqual(self.codex.replay_question.await_args.args[:2], ("a", "turn-a"))
        await self.bridge.accept(self.answer(key, text_0="桌面问答"))
        await self.drain()
        request.respond.assert_awaited_once_with({"title": "桌面问答"})
        self.assert_main_untouched()

    async def test_history_paging_and_summary_on_same_list(self):
        self.codex.history.return_value = HistoryPage("第一页", True)
        await self.command("/list")
        await self.bridge.accept(self.click("om_card0", "history", 2))
        await self.drain()
        self.codex.history.return_value = HistoryPage("长" * 4100, False)
        event = self.click("om_card1", "next")
        await self.bridge.accept(event)
        await self.drain()
        self.codex.history.assert_awaited_with("b", 2, 5)
        self.assertIn("Markdown 文件", str(self.views["om_card1"]))
        self.feishu.send_markdown.assert_awaited_once()
        upload = self.feishu.send_markdown.await_args
        self.assertEqual(upload.kwargs["request_id"], event.event_id)
        self.assertIn("长" * 4100, upload.args[2])
        self.assertIn("第 2 页", upload.args[2])
        self.feishu.send.assert_not_called()
        self.codex.history.return_value = HistoryPage("第一页", True)
        await self.bridge.accept(self.click("om_card1", "prev"))
        await self.drain()
        self.assertIn("第一页", str(self.views["om_card1"]))
        self.feishu.send_markdown.assert_awaited_once()
        for _ in range(2):
            await self.bridge.accept(self.click("om_card0", "summary", 2))
        await self.drain()
        self.codex.summarize.assert_awaited_once_with("b", 20)

    async def test_long_history_single_page_sends_only_one_markdown_file(self):
        self.codex.history.return_value = HistoryPage("问" * 1001, False)
        await self.command("/list")
        await self.command("/history 1")
        await self.drain()
        self.feishu.send_markdown.assert_awaited_once()
        upload = self.feishu.send_markdown.await_args
        self.assertEqual(upload.args[0], "oc_chat")
        self.assertTrue(upload.args[1].endswith(".md"))
        self.assertIn("项目 A", upload.args[2])
        self.assertIn("问" * 1001, upload.args[2])
        self.assertEqual(upload.kwargs["request_id"], "om_msg2")
        self.feishu.send.assert_not_called()
        self.feishu.send_card.assert_awaited_once()  # only the original list
        self.codex.history.return_value = HistoryPage("短" * 1000, False)
        await self.command("/history 1")
        await self.drain()
        self.assertIn("短" * 1000, str(self.views["om_card1"]))
        self.feishu.send_markdown.assert_awaited_once()

    async def test_text_only_history_file_has_navigation_without_chat_fragments(self):
        self.bridge = Bridge(replace(self.settings, cards_enabled=False), self.state, self.feishu, self.codex)
        await self.command("/list")
        self.codex.history.return_value = HistoryPage("完整内容" * 2000, True)
        await self.command("/history 2 3")
        await self.drain()
        self.feishu.send_markdown.assert_awaited_once()
        self.assertIn("/history 2 4", self.feishu.send_markdown.await_args.args[2])
        self.feishu.send.assert_not_called()
        self.feishu.send_card.assert_not_called()

    async def test_plain_history_includes_header_in_1000_character_limit(self):
        self.bridge = Bridge(replace(self.settings, cards_enabled=False), self.state, self.feishu, self.codex)
        await self.command("/list")
        header = "项目 A · 历史第 1 页\n\n"
        body = "字" * (1000 - len(header))
        self.codex.history.return_value = HistoryPage(body, False)
        await self.command("/history 1")
        await self.drain()
        self.assertEqual(self.feishu.send.await_args.args[1], header + body)
        self.feishu.send_markdown.assert_not_called()
        self.codex.history.return_value = HistoryPage(body + "字", False)
        await self.command("/history 1")
        await self.drain()
        self.feishu.send_markdown.assert_awaited_once()
        self.feishu.send.assert_awaited_once()

    async def test_all_answer_types_quote_markdown_at_4000_and_a_single_file_above(self):
        self.bridge = Bridge(replace(self.settings, cards_enabled=False), self.state, self.feishu, self.codex)
        await self.command("/list")
        source = "## 说明\n\n**示例**\n\n```python\n    print('你好')\n```\n\n"
        for command, method, label in (
            ("/summary 1", self.codex.summarize, "会话摘要"),
            ("/new 测试", self.codex.create, "Codex 回复"),
            ("/send 2 测试", self.codex.send, "Codex 回复"),
            ("/side 1 提问", self.codex.side, "侧聊回答"),
        ):
            with self.subTest(command=command):
                self.feishu.reset_mock()
                method.return_value = source.ljust(4000, "字")
                await self.command(command)
                await self.drain()
                self.feishu.reply_markdown.assert_awaited_once()
                message_id, rendered = self.feishu.reply_markdown.await_args.args
                self.assertEqual(message_id, f"om_msg{self.counter}")
                self.assertIn(label, rendered)
                self.assertIn(method.return_value, rendered)
                self.feishu.reply_markdown_file.assert_not_called()
                method.return_value += "字"
                await self.command(command)
                await self.drain()
                self.feishu.reply_markdown_file.assert_awaited_once()
                message_id, filename, content = self.feishu.reply_markdown_file.await_args.args
                self.assertEqual(message_id, f"om_msg{self.counter}")
                self.assertTrue(filename.endswith(".md"))
                self.assertIn(label, content)
                self.assertIn(method.return_value, content)
                self.feishu.reply_markdown.assert_awaited_once()
                self.feishu.reply.assert_not_called()
                self.assertEqual(method.await_count, 2)

    async def test_independent_overrides_apply_to_list_buttons_and_card_replies(self):
        settings = replace(self.settings, history_file_threshold=3, summary_file_threshold=4, reply_file_threshold=5)
        self.bridge = Bridge(settings, self.state, self.feishu, self.codex)
        await self.command("/list")
        self.codex.history.return_value = HistoryPage("四个字符", False)
        await self.bridge.accept(self.click("om_card0", "history", 1))
        await self.drain()
        self.feishu.send_markdown.assert_awaited_once()
        self.codex.summarize.return_value = self.codex.side.return_value = "五个字符啊"
        for row in (1, 2):
            event = self.click("om_card0", "summary", row)
            await self.bridge.accept(event)
            await self.drain()
            upload = self.feishu.reply_markdown_file.await_args
            self.assertEqual(upload.args[0], "om_card0")
            self.assertEqual(upload.kwargs["key_suffix"], f"{event.event_id}:part-1")
        await self.command("/side 2 测试")
        await self.drain()
        self.assertEqual(self.feishu.reply_markdown_file.await_count, 2)
        self.feishu.reply_markdown.assert_awaited_once()

    async def test_post_and_card_byte_limits_also_trigger_files(self):
        settings = replace(self.settings, history_file_threshold=30000, summary_file_threshold=30000)
        self.bridge = Bridge(settings, self.state, self.feishu, self.codex)
        await self.command("/list")
        body = "文" * 12000
        self.codex.history.return_value = HistoryPage(body, False)
        self.codex.summarize.return_value = body
        await self.command("/history 1")
        await self.command("/summary 1")
        await self.drain()
        self.feishu.send_markdown.assert_awaited_once()
        self.feishu.reply_markdown_file.assert_awaited_once()
        self.feishu.reply_markdown.assert_not_called()

    async def test_result_delivery_fallback_preserves_quote_and_never_reruns_model(self):
        self.bridge = Bridge(replace(self.settings, summary_file_threshold=10), self.state, self.feishu, self.codex)
        await self.command("/list")
        self.feishu.reply_markdown.side_effect = FeishuError("post rejected")
        self.feishu.reply_markdown_file.side_effect = FeishuError("file upload failed")
        for output, transport in [("短摘要", self.feishu.reply_markdown), ("长摘要" * 10, self.feishu.reply_markdown_file)]:
            self.codex.summarize.return_value = output
            with self.assertLogs(level="WARNING"):
                await self.command("/summary 1")
                await self.drain()
            self.assertEqual(self.feishu.reply.await_args.args[0], f"om_msg{self.counter}")
            self.assertIn(output, self.feishu.reply.await_args.args[1])
            self.assertEqual(self.feishu.reply.await_args.kwargs, transport.await_args.kwargs)
        self.assertEqual(self.feishu.reply.await_count, 2)
        self.assertEqual(self.codex.summarize.await_count, 2)

    async def test_upload_failure_gives_one_preview_and_retry_keeps_target(self):
        self.codex.history.return_value = HistoryPage("长" * 8000 + "末尾", False)
        self.feishu.send_markdown.side_effect = FeishuError("mock failure")
        await self.command("/list")
        with self.assertLogs(level="WARNING"):
            await self.bridge.accept(self.click("om_card0", "history", 2))
            await self.drain()
        self.assertIn("重试发送", str(self.views["om_card1"]))
        self.assertIn("末尾", str(self.views["om_card1"]))
        self.assertNotIn("长" * 1000, str(self.views["om_card1"]))
        self.feishu.send.assert_not_called()
        self.feishu.send_markdown.side_effect = None
        await self.bridge.accept(self.click("om_card1", "refresh"))
        await self.drain()
        self.codex.history.assert_awaited_with("b", 1, 5)
        self.assertIn("已发送", str(self.views["om_card1"]))
        self.assertNotIn("重试发送", str(self.views["om_card1"]))
        self.assertEqual(self.feishu.send_markdown.await_count, 2)

    async def test_side_from_both_list_rows_keeps_target_and_never_steers(self):
        await self.command("/list")
        for row, thread in [(1, "a"), (2, "b")]:
            await self.bridge.accept(self.click("om_card0", "side", row))
            form = f"om_card{row}"
            self.assertIn("独立提问", str(self.views[form]))
            self.codex.side.return_value = "独立回答"
            await self.bridge.accept(self.click(form, "submit", prompt="问一下"))
            await self.drain()
            self.codex.side.assert_awaited_with(thread, "问一下")
        self.assert_main_untouched()
        self.codex.status.assert_not_called()

    def assert_main_untouched(self):
        self.codex.create.assert_not_called()
        self.codex.send.assert_not_called()
        self.codex.steer_if_running.assert_not_called()
        self.codex.stop_if_running.assert_not_called()
        self.codex.summarize.assert_not_called()

    async def test_side_help_and_invalid_arguments_never_start_inference(self):
        await self.command("/help")
        self.assertIn("/side 序号 问题", self.feishu.send_post.await_args.args[2])
        await self.command("/side 1 缺少列表")
        await self.command("/list")
        for command in ("/side", "/side 1   ", "/side 0 问题", "/side 3 问题", "/side a 问题"):
            with self.subTest(command=command):
                await self.command(command)
                self.assertFalse(self.bridge._jobs)
        self.codex.side.assert_not_called()
        self.assert_main_untouched()

    async def test_side_acknowledges_before_answer_and_quotes_original_text_once(self):
        self.bridge = Bridge(replace(self.settings, cards_enabled=False), self.state, self.feishu, self.codex)
        await self.command("/list")
        question = "以下命令的作用是什么？\n/stop 1"
        request = Message("om_question", "oc_chat", "ou_me", f"/side 1 {question}")

        async def answer(thread_id, prompt):
            self.feishu.send.assert_awaited_once()
            self.assertEqual(self.feishu.send.await_args.kwargs["request_id"], request.message_id)
            self.feishu.reply_markdown.assert_not_called()
            return "这是一次单独的回答"

        self.codex.side.side_effect = answer
        await self.bridge.accept(request)
        await self.bridge.accept(request)
        await self.drain()
        self.codex.side.assert_awaited_once_with("a", question)
        self.feishu.reply_markdown.assert_awaited_once()
        self.assertEqual(self.feishu.reply_markdown.await_args.args[0], request.message_id)
        self.assertIn("这是一次单独的回答", self.feishu.reply_markdown.await_args.args[1])
        self.assert_main_untouched()

    async def test_side_failure_is_quoted_without_falling_back_to_main_thread(self):
        await self.command("/list")
        self.codex.side.side_effect = CodexError("无法读取原会话")
        await self.command("/side 1 现在的方案是什么？")
        await self.drain()
        self.codex.side.assert_awaited_once_with("a", "现在的方案是什么？")
        self.feishu.reply.assert_awaited_once()
        self.assertEqual(self.feishu.reply.await_args.args[0], "om_msg2")
        self.assertIn("无法读取原会话", self.feishu.reply.await_args.args[1])
        self.assert_main_untouched()

    async def test_side_runs_during_main_turn_and_stop_only_interrupts_main(self):
        self.bridge = Bridge(replace(self.settings, cards_enabled=False), self.state, self.feishu, self.codex)
        running, stopped = asyncio.Event(), asyncio.Event()
        asking, release = asyncio.Event(), asyncio.Event()

        async def main(thread_id, prompt, *, started, on_question):
            started.set()
            running.set()
            await stopped.wait()
            return "主任务已停止"

        async def side(thread_id, prompt):
            asking.set()
            await release.wait()
            return "侧聊仍能完成"

        async def stop(thread_id):
            stopped.set()
            return True

        self.codex.send.side_effect = main
        self.codex.side.side_effect = side
        self.codex.stop_if_running.side_effect = stop
        await self.command("/list")
        await self.command("/send 2 执行主任务")
        await asyncio.wait_for(running.wait(), 2)
        original, = self.bridge._jobs
        await asyncio.wait_for(self.command("/side 2 解释这个方案"), 2)
        await asyncio.wait_for(asking.wait(), 2)
        self.assertFalse(original.done())
        await asyncio.wait_for(self.command("/stop 2"), 2)
        await asyncio.wait_for(original, 2)
        self.codex.stop_if_running.assert_awaited_once_with("b")
        self.codex.side.assert_awaited_once_with("b", "解释这个方案")
        self.codex.send.assert_awaited_once()
        self.feishu.reply_markdown.assert_awaited_once()
        self.assertEqual(self.feishu.reply_markdown.await_args.args[0], "om_msg2")
        release.set()
        await self.drain()
        self.assertEqual(self.feishu.reply_markdown.await_args.args[0], "om_msg3")
        self.assertIn("侧聊仍能完成", self.feishu.reply_markdown.await_args.args[1])

    async def open_side_form(self):
        await self.command("/list")
        await self.bridge.accept(self.click("om_card0", "status", 1))
        await self.drain()
        await self.bridge.accept(self.click("om_card1", "side"))
        await self.drain()
        return self.click("om_card2", "submit", prompt="如何验证这次改动？")

    async def test_side_form_keeps_original_target_and_accepts_only_one_submission(self):
        submit = await self.open_side_form()
        self.codex.list_threads.return_value = ThreadPage([ThreadSummary("c", "新项目", "other", 0)], False)
        await self.command("/list")
        self.assertEqual(self.state.target("ou_me", "oc_chat", 1)[0], "c")
        self.codex.side.return_value = "检查测试结果"
        await self.bridge.accept(submit)
        await self.bridge.accept(submit)
        await self.bridge.accept(replace(submit, event_id="double_click"))
        await self.drain()
        self.codex.side.assert_awaited_once_with("a", "如何验证这次改动？")
        self.assertFalse(list(buttons(self.views[submit.message_id])))
        self.feishu.reply_markdown.assert_awaited_once()
        self.assertEqual(self.feishu.reply_markdown.await_args.args[0], submit.message_id)
        self.assertIn("检查测试结果", self.feishu.reply_markdown.await_args.args[1])
        self.assert_main_untouched()

    async def test_side_never_runs_when_both_form_and_text_receipt_fail(self):
        submit = await self.open_side_form()
        self.feishu.patch_card.side_effect = FeishuError("patch failed")
        self.feishu.send.side_effect = FeishuError("text failed")
        with self.assertLogs(level="WARNING"):
            await self.bridge.accept(submit)
            await self.drain()
        self.feishu.send.assert_awaited()
        self.feishu.reply.assert_awaited_once()
        self.assertEqual(self.feishu.reply.await_args.args[0], submit.message_id)
        self.assertIn("未启动", self.feishu.reply.await_args.args[1])
        self.feishu.send.side_effect = None
        await self.bridge.accept(replace(submit, event_id="after_recovery"))
        await self.drain()
        self.codex.side.assert_not_called()
        self.assert_main_untouched()

    async def test_cancelled_side_form_rejects_late_submission(self):
        submit = await self.open_side_form()
        await self.bridge.accept(self.click(submit.message_id, "cancel"))
        await self.bridge.accept(submit)
        await self.drain()
        self.assertFalse(list(buttons(self.views[submit.message_id])))
        self.codex.side.assert_not_called()
        self.assert_main_untouched()

    async def test_expired_or_invalid_side_form_cannot_trigger_inference(self):
        submit = await self.open_side_form()
        await self.bridge.accept(replace(submit, operator_id="ou_other", event_id="other_user"))
        await self.bridge.accept(replace(submit, chat_id="oc_other", event_id="other_chat"))
        await self.bridge.accept(replace(submit, revision="old", event_id="old_revision"))
        future = time.time() + 15 * 86400
        with patch("feishu_codex_bridge.state.time") as clock:
            clock.time.return_value = future
            await self.bridge.accept(submit)
            await self.drain()
        self.codex.side.assert_not_called()
        self.assert_main_untouched()

    async def test_rapid_history_clicks_cannot_overwrite_each_other(self):
        self.codex.history.return_value = HistoryPage("测试", True)
        await self.command("/list")
        await self.bridge.accept(self.click("om_card0", "history", 2))
        await self.drain()
        await self.bridge.accept(self.click("om_card1", "next"))
        await self.bridge.accept(self.click("om_card1", "next"))
        await self.drain()
        self.assertEqual(self.codex.history.await_count, 2)
        self.feishu.patch_card.assert_awaited_once()
        await self.bridge.accept(self.click("om_card1", "prev"))
        await self.drain()
        self.codex.history.assert_awaited_with("b", 1, 5)
        self.assertFalse(self.bridge._updating)

    async def test_failed_final_patch_retries_without_resubmitting_task(self):
        patch = self.feishu.patch_card.side_effect

        async def transient_failure(key, view):
            self.feishu.patch_card.side_effect = patch
            raise FeishuError("temporarily unavailable")

        async def create(cwd, prompt, *, on_progress, on_question):
            on_progress(Progress("new-id", "turn", "completed"))
            return "新建结果"

        self.feishu.patch_card.side_effect = transient_failure
        self.codex.create.side_effect = create
        await self.command("/new 新任务")
        await self.drain()
        self.assertIn("已完成", str(self.views["om_card0"]))
        self.assertEqual(self.feishu.patch_card.await_count, 2)
        self.codex.create.assert_awaited_once()
        self.feishu.reply_markdown.assert_awaited_once()

    async def test_slow_card_patch_never_blocks_turn_and_coalesces_to_latest(self):
        updating, release = asyncio.Event(), asyncio.Event()
        patch = self.feishu.patch_card.side_effect

        async def slow_patch(key, view):
            updating.set()
            await release.wait()
            await patch(key, view)

        async def run(thread_id, prompt, *, started, on_progress, on_question):
            started.set()
            snapshot = replace(self.progress, thread_id=thread_id)
            on_progress(snapshot)
            await updating.wait()
            for i in range(40):
                on_progress(replace(snapshot, activity=str(i)))
            on_progress(replace(snapshot, status="completed"))
            return "完成"

        self.feishu.patch_card.side_effect = slow_patch
        self.codex.send.side_effect = run
        await self.command("/list")
        await self.command("/send 2 做测试")
        try:
            await asyncio.wait_for(updating.wait(), 2)
            await asyncio.sleep(0)
            self.feishu.reply_markdown.assert_awaited_once()
        finally:
            release.set()
        await self.drain()
        self.assertEqual(self.feishu.patch_card.await_count, 2)
        self.assertIn("已完成", str(self.views["om_card1"]))
        self.assertFalse(self.bridge.ui.live)

    async def test_failing_card_uses_text_without_restarting_task(self):
        self.feishu.send_card.side_effect = FeishuError("mock")
        self.codex.create.return_value = "完成"
        with self.assertLogs(level="WARNING"):
            await self.command("/list")
            await self.command("/status 2")
            await self.command("/new 做测试")
            await self.drain()
        self.feishu.send_post.assert_awaited_once()
        self.assertEqual(self.feishu.send.await_count, 2)
        self.codex.create.assert_awaited_once()
        self.feishu.reply_markdown.assert_awaited_once()
