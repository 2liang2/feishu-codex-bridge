"""Check the structure and controls sent to Feishu Card 2.0 clients."""

import json
import unittest
from datetime import timezone
from unittest.mock import patch

from feishu_codex_bridge.cards import (
    confirm_stop_card, history_card, list_card, model_card, notice_card, progress_card, progress_text, prompt_card,
    question_card, side_card,
)
from feishu_codex_bridge.codex import ThreadPage, ThreadSummary
from feishu_codex_bridge.models import SANDBOX_LABELS, ModelOption, NewSettings
from feishu_codex_bridge.progress import Progress
from feishu_codex_bridge.questions import Choice, Question

REVISION = "12345678abcdef90"


def components(value, tag):
    if isinstance(value, dict):
        if value.get("tag") == tag:
            yield value
        for child in value.values():
            yield from components(child, tag)
    elif isinstance(value, list):
        for child in value:
            yield from components(child, tag)


def actions(card):
    return [
        behavior["value"]
        for button in components(card, "button")
        for behavior in button.get("behaviors", [])
        if behavior["type"] == "callback"
    ]


def content(card):
    return "\n".join(block["content"] for block in components(card, "plain_text"))


class CardTests(unittest.TestCase):
    def test_list_distinguishes_identical_truncated_titles_by_session_suffix(self):
        page = ThreadPage([
            ThreadSummary("private-prefix-00ab12", "同" * 80, "项目", 0, "active"),
            ThreadSummary("private-prefix-93cdef", "同" * 80, "项目", 0, "idle"),
        ], False)
        card = list_card(page, 2, None, REVISION)
        for index, suffix in enumerate(("00ab12", "93cdef"), 1):
            self.assertIn(f"{index}. " + "同" * 69 + f"… · {suffix}", content(card))
            self.assertNotIn(suffix, json.dumps(actions(card)))
        self.assertNotIn("private-prefix", json.dumps(card))

    def test_list_targets_are_opaque_and_use_card_row_numbers(self):
        page = ThreadPage([
            ThreadSummary("thread-secret-a", "**项目** <at id=all>", "开发", 100, "active",
                          ("waitingOnApproval",), "model-a", "high", "readOnly", "never"),
            ThreadSummary("thread-secret-b", "项目二", "测试", 100, "idle"),
        ], True)
        card = list_card(page, 2, timezone.utc, REVISION, stoppable={1})
        self.assertEqual(card["schema"], "2.0")
        self.assertFalse(card["config"]["enable_forward"])
        self.assertTrue(card["config"]["update_multi"])
        self.assertNotIn("thread-secret", json.dumps(card))
        self.assertFalse(list(components(card, "markdown")))
        self.assertIn("**项目** <at id=all>", content(card))
        self.assertIn("等待审批 · 开发 · 01-01 00:01", content(card))
        self.assertIn("model-a · high · 只读 · never", content(card))
        for value in actions(card):
            self.assertEqual(value["revision"], REVISION)
            self.assertLessEqual(value.keys(), {"revision", "action", "index"})
        first = {v["action"] for v in actions(card) if v.get("index") == 1}
        second = {v["action"] for v in actions(card) if v.get("index") == 2}
        self.assertEqual(first, {"status", "send", "stop", "history", "summary", "side"})
        self.assertEqual(second, first - {"stop", "status"})
        self.assertEqual({v["action"] for v in actions(card) if "index" not in v}, {"prev", "next", "new", "refresh"})

    def test_list_shows_side_for_every_row_and_progress_only_for_active_sessions(self):
        statuses = ("idle", "active", "notLoaded", "active", "unknown")
        rows = [ThreadSummary(str(i), status, "a", 0, status) for i, status in enumerate(statuses)]
        card = list_card(ThreadPage(rows, True), 1, None, REVISION, stoppable={2})
        for action, expected in (("side", [1, 2, 3, 4, 5]), ("status", [2, 4])):
            self.assertEqual([v["index"] for v in actions(card) if v["action"] == action], expected)
        sends = {
            value["index"]: content(button)
            for button in components(card, "button")
            for value in actions(button) if value["action"] == "send"
        }
        self.assertEqual(sends, {1: "续聊", 2: "插话", 3: "续聊", 5: "续聊"})
        for row in components(card, "column_set"):
            self.assertLessEqual(len(row["columns"]), 4)

    def test_list_answer_replaces_steer_only_for_pending_questions_even_without_turn_id(self):
        rows = [
            ThreadSummary("thread-1", "甲", "a", 0, "active", ("waitingOnUserInput",)),
            ThreadSummary("thread-2", "乙", "a", 0, "active"),
            ThreadSummary("thread-3", "丙", "a", 0, "active"),
            ThreadSummary("thread-4", "丁", "a", 0, "idle"),
        ]
        card = list_card(ThreadPage(rows, False), 1, None, REVISION,
                         stoppable={1, 2}, answerable={"thread-1", "thread-3"})
        answers = [value for value in actions(card) if value["action"] == "answer"]
        self.assertEqual(answers, [{"action": "answer", "revision": REVISION, "index": i} for i in (1, 3)])
        self.assertEqual([v["index"] for v in actions(card) if v["action"] == "send"], [2, 4])
        self.assertEqual([v["index"] for v in actions(card) if v["action"] == "stop"], [1, 2])
        self.assertEqual(content(card).count("回答"), 2)
        self.assertEqual(content(card).count("插话"), 1)
        self.assertNotIn("thread-", json.dumps(card))

    def test_stopping_and_supplementing_running_tasks_require_bound_turns(self):
        rows = [ThreadSummary(key, key, "a", 0, "active") for key in ("a", "b")]
        card = list_card(ThreadPage(rows, False), 1, None, REVISION, stoppable={2})
        for action in ("stop", "send"):
            self.assertEqual([item["index"] for item in actions(card) if item["action"] == action], [2])
        unbound = list_card(ThreadPage(rows, False), 1, None, REVISION)
        self.assertFalse({"send", "stop"} & {item["action"] for item in actions(unbound)})

    def test_large_list_and_history_pagination(self):
        long = "🚀" * 100
        row = ThreadSummary("id", long, long, 0, "active", (), long, long, long, long)
        page = ThreadPage([row] * 5, True)
        card = list_card(page, 99, None, REVISION, stoppable=set(range(1, 6)))
        self.assertLess(len(json.dumps(card, ensure_ascii=False).encode()), 30 * 1024)
        card = list_card(page, 100, None, REVISION)
        self.assertNotIn("next", [v["action"] for v in actions(card)])
        self.assertIn("这一页没有会话", content(list_card(ThreadPage([], False), 1, None, REVISION)))
        for page, more, expected in [(1, True, ["next"]), (2, True, ["prev", "next"]), (100, True, ["prev"])]:
            card = history_card("会话", page, "你：测试\n\nCodex：<b>完成</b>", more, REVISION)
            self.assertEqual([v["action"] for v in actions(card)], expected)
            self.assertIn("你：测试\n\nCodex：<b>完成</b>", content(card))

    @patch("feishu_codex_bridge.cards.time.time", return_value=4685)
    def test_status_uses_same_visible_progress_in_text_and_card(self, _now):
        p = Progress("thread-secret", "turn-secret", "active",
                     plan=(("定位", "completed"), ("测试", "inProgress"), ("发布", "pending")),
                     commentary="已修改代码", activity="正在运行测试", started_at=1000, updated_at=1100)
        card = progress_card("项目", p, timezone.utc, REVISION)
        for view in (content(card), progress_text("项目", p, timezone.utc)):
            for field in ("已运行 1 时 1 分 25 秒", "更新于 01-01 00:18:20", "正在运行测试", "已修改代码",
                          "✓  定位", "▶  测试", "○  发布"):
                self.assertIn(field, view)
        self.assertNotIn("secret", json.dumps(card))
        self.assertIn("插话", content(card))
        self.assertNotIn("补充", content(card))
        self.assertEqual({v["action"] for v in actions(card)}, {"refresh", "history", "summary", "send", "stop", "side"})

    def test_answer_button_on_progress_only_when_waiting_for_input_in_known_turn(self):
        for status, turn_id, show in (
            ("waitingOnUserInput", "turn", True), ("waitingOnApproval", "turn", False),
            ("waitingOnUserInput", None, False),
        ):
            card = progress_card("会话", Progress("thread", turn_id, status), None, REVISION)
            self.assertEqual("answer" in [v["action"] for v in actions(card)], show)

    def test_side_entry_on_progress_is_thread_scoped_and_fits_mobile(self):
        for status in ("active", "waitingOnApproval", "idle", "notLoaded", "completed", "failed", "interrupted"):
            with self.subTest(status=status):
                progress = Progress("thread", "turn" if status == "active" else None, status)
                card = progress_card("项目", progress, None, REVISION)
                side = [value for value in actions(card) if value["action"] == "side"]
                self.assertEqual(side, [{"action": "side", "revision": REVISION}])
                self.assertIn("侧聊", content(card))
                for row in components(card, "column_set"):
                    self.assertLessEqual(len(row["columns"]), 3)

    def test_question_card_collects_all_answers_in_one_form_with_separate_cancel(self):
        options = (Choice("中文", "简体中文"), Choice("英语", "英文版"))
        questions = (
            Question("private-id-a", "语言", "第一版使用哪种语言？", options),
            Question("private-id-b", "翻译", "需要翻译到哪种语言？", options, allow_other=True),
            Question("private-id-c", "收件人", "如何称呼收件人？"),
        )
        card = question_card("发布计划", questions, REVISION)
        self.assertEqual(card["schema"], "2.0")
        self.assertFalse(card["config"]["enable_forward"])
        self.assertNotIn("private-id-", json.dumps(card))
        self.assertIn("发布计划", content(card))
        self.assertIn("以输入内容为准", content(card))
        form, = components(card, "form")
        self.assertIn(form, card["body"]["elements"])
        for question in questions:
            self.assertIn(question.header, content(form))
            self.assertIn(question.question, content(form))
        fields = {field["name"]: field for field in form["elements"] if "name" in field}
        self.assertEqual(set(fields), {"choice_0", "choice_1", "text_1", "text_2", "answer_" + REVISION})
        for key in ("choice_0", "choice_1"):
            self.assertEqual(fields[key]["tag"], "select_static")
            self.assertEqual([option["value"] for option in fields[key]["options"]], ["0", "1"])
            self.assertEqual(fields[key]["required"], key == "choice_0")
        for key in ("text_1", "text_2"):
            self.assertEqual(fields[key]["tag"], "input")
            self.assertEqual(fields[key]["max_length"], 1000)
            self.assertEqual(fields[key]["required"], key == "text_2")
        submit, = components(form, "button")
        self.assertEqual(submit["name"], "answer_" + REVISION)
        self.assertEqual(submit["form_action_type"], "submit")
        self.assertTrue(all("behaviors" not in field for field in fields.values()))
        self.assertEqual(actions(card), [{"action": "cancel_question", "revision": REVISION}])

    def test_question_card_preserves_full_option_text_and_uses_unique_short_menu_labels(self):
        prefix = "**选项** <at id=all>" * 20
        choices = (Choice(prefix + "甲", "详细说明" * 100), Choice(prefix + "乙", ""))
        question = Question("private", "", "第一行\n第二行" * 80, choices)
        card = question_card("测试", (question,), REVISION)
        self.assertFalse(list(components(card, "markdown")))
        self.assertIn(question.question, content(card))
        for choice in choices:
            self.assertIn(choice.label, content(card))
            self.assertIn(choice.description, content(card))
        menu, = components(card, "select_static")
        first, second = (option["text"]["content"] for option in menu["options"])
        self.assertNotEqual(first, second)
        self.assertLess(len(first), 100)
        self.assertLess(len(json.dumps(card, ensure_ascii=False).encode()), 30 * 1024)

    def test_side_question_form_declares_scope_and_keeps_standard_submit_protocol(self):
        card = side_card("项目 A", REVISION)
        for text in ("项目 A", "单次", "只读", "独立提问", "额外调用模型", "不会把问答写入原会话"):
            self.assertIn(text, content(card))
        form, = components(card, "form")
        field, = components(form, "input")
        self.assertEqual(field["name"], "prompt")
        self.assertEqual(field["max_length"], 1000)
        self.assertTrue(field["required"])
        submit, = components(form, "button")
        self.assertEqual(submit["name"], "submit_" + REVISION)
        self.assertEqual(submit["form_action_type"], "submit")
        self.assertNotIn("behaviors", submit)
        self.assertEqual(actions(card), [{"action": "cancel", "revision": REVISION}])

    def test_no_manufactured_progress_or_unsafe_stop(self):
        starting = progress_card("项目", Progress("", None, "starting"), None, REVISION)
        self.assertEqual(actions(starting), [])
        unidentified = progress_card("项目", Progress("thread", None, "active"), None, REVISION)
        self.assertFalse({"stop", "send"} & {v["action"] for v in actions(unidentified)})
        self.assertNotIn("Codex 计划", content(unidentified))
        self.assertNotIn("已运行", content(unidentified))
        finished = Progress("thread", "turn", "interrupted", plan=(("任务", "inProgress"),),
                            started_at=100, updated_at=125)
        stopped = progress_card("项目", finished, timezone.utc, REVISION)
        self.assertIn("用时 25 秒", content(stopped))
        self.assertNotIn("▶", content(stopped))
        self.assertNotIn("stop", [v["action"] for v in actions(stopped)])

    def test_long_plan_preserves_current_step(self):
        plan = tuple((f"第 {n} 步", "inProgress" if n == 20 else "pending") for n in range(30))
        p = Progress("thread", "turn", "active", plan=plan, commentary="说明" * 3000)
        view = progress_text("测试", p, None)
        self.assertIn("▶  第 20 步", view)
        self.assertNotIn("第 1 步", view)
        self.assertLess(len(view), 4000)

    def test_model_refresh_is_separate_from_saving_effort_and_permissions(self):
        models = (
            ModelOption("fast", "快速", ("low", "medium"), "low"),
            ModelOption("deep", "深入", ("high", "ultra"), "high"),
        )
        for selected in models:
            profile = NewSettings(selected.model, selected.efforts[-1], "workspace-write")
            card = model_card(models, profile, REVISION)
            self.assertEqual(card["schema"], "2.0")
            self.assertFalse(card["config"]["enable_forward"])
            form, = components(card, "form")
            model, effort, sandbox = components(card, "select_static")
            self.assertIn(model, card["body"]["elements"])
            self.assertIn(form, card["body"]["elements"])
            self.assertEqual(model["name"], "model")
            self.assertEqual(model["initial_option"], selected.model)
            self.assertEqual([entry["value"] for entry in model["options"]], ["fast", "deep"])
            self.assertEqual(model["behaviors"], [
                {"type": "callback", "value": {"action": "pick_model", "revision": REVISION}},
            ])
            self.assertEqual(list(components(form, "select_static")), [effort, sandbox])
            for menu, name in ((effort, "effort"), (sandbox, "sandbox")):
                self.assertEqual(menu["name"], name)
                self.assertTrue(menu["required"])
                self.assertNotIn("behaviors", menu)
                self.assertEqual(menu["initial_option"], getattr(profile, name))
            self.assertEqual(tuple(entry["value"] for entry in effort["options"]), selected.efforts)
            self.assertEqual({entry["value"]: content(entry) for entry in sandbox["options"]}, SANDBOX_LABELS)
            submit, = components(form, "button")
            self.assertEqual(submit["name"], "save_model_" + REVISION)
            self.assertEqual(submit["form_action_type"], "submit")
            self.assertNotIn("behaviors", submit)
            self.assertEqual(actions(card), [
                {"action": "reset_model", "revision": REVISION}, {"action": "cancel", "revision": REVISION},
            ])
            for phrase in ("已有会话不受影响", "先选模型", "保存设置", "完全访问", "工作区外", "不会请求审批"):
                self.assertIn(phrase, content(card))
            self.assertNotIn("待恢复", content(card))

    def test_model_reset_is_a_preview_and_the_user_can_return_to_a_draft(self):
        models = tuple(ModelOption(key, "<at id=all>", ("medium",), "medium") for key in ("a", "b"))
        profile = NewSettings("a", "medium", "danger-full-access")
        card = model_card(models, profile, REVISION, editing_new=True, resetting=True)
        self.assertFalse(list(components(card, "markdown")))
        model = next(components(card, "select_static"))
        self.assertNotEqual(content(model["options"][0]), content(model["options"][1]))
        for phrase in ("待恢复默认设置", "跟随 Codex", "完全访问", "保存设置", "返回新建", "保留草稿"):
            self.assertIn(phrase, content(card))

    def test_new_chat_settings_button_preserves_raw_draft_and_respects_permissions(self):
        draft = "  第一行\n    <at id=all>  "
        for label in SANDBOX_LABELS.values():
            profile = f"测试模型 · Ultra · {label}"
            card = prompt_card("项目", REVISION, new=True, profile=profile, draft=draft)
            self.assertIn(profile, content(card))
            self.assertIn("不会请求审批", content(card))
            self.assertEqual("工作区外" in content(card), label == "完全访问")
            self.assertNotIn(draft, content(card))
            field, = components(card, "input")
            self.assertEqual(field["default_value"], draft)
            self.assertFalse(field["required"])
            self.assertEqual(field["max_length"], 1000)
        other = prompt_card("项目", REVISION, profile=profile, draft=draft)
        self.assertNotIn("default_value", next(components(other, "input")))
        self.assertNotIn(profile, content(other))

    def test_submit_has_form_name_and_cancel_is_separate(self):
        for new in (True, False):
            card = prompt_card("项目", REVISION, new=new)
            form, = components(card, "form")
            self.assertIn(form, card["body"]["elements"])
            field, = components(form, "input")
            self.assertEqual(field["name"], "prompt")
            self.assertEqual(field["input_type"], "multiline_text")
            self.assertEqual(field["required"], not new)
            submits = list(components(form, "button"))
            names = ["submit_" + REVISION] + (["edit_model_" + REVISION] if new else [])
            self.assertEqual([button["name"] for button in submits], names)
            for button in submits:
                self.assertNotIn("behaviors", button)
                self.assertEqual(button["form_action_type"], "submit")
            self.assertEqual("修改配置" in content(card), new)
            self.assertEqual(actions(card), [{"action": "cancel", "revision": REVISION}])
            self.assertEqual("完全访问" in content(card), new)

    def test_supplement_form_explains_strict_turn_binding(self):
        card = prompt_card("项目", REVISION, supplement=True)
        self.assertIn("仅向当前轮次插话，若已结束或切换则不发送。", content(card))
        self.assertIn("发送插话", content(card))
        self.assertIn("作为插话发送", content(prompt_card("项目", REVISION)))
        self.assertNotIn("创建并发送", content(card))

    def test_stop_confirmation_explicit_and_notices_are_inert(self):
        confirm = confirm_stop_card("项目", REVISION)
        self.assertEqual([v["action"] for v in actions(confirm)], ["cancel", "confirm_stop"])
        self.assertEqual(confirm["header"]["template"], "red")
        notice = notice_card("已结束", "结束")
        self.assertEqual(actions(notice), [])
