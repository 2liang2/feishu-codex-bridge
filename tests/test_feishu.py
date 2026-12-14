import asyncio
import hashlib
import json
import sys
import unittest
from contextlib import aclosing
from pathlib import Path
from unittest.mock import AsyncMock, patch

from feishu_codex_bridge.cards import prompt_card
from feishu_codex_bridge.feishu import (
    CardAction, FeishuClient, FeishuError, Message, _parse_card_action, _parse_message, card_fits, markdown_fits,
)

_NORMALIZED = {
    "type": "im.message.receive_v1",
    "message_id": "om_sample",
    "chat_id": "oc_sample",
    "sender_id": "ou_sample",
    "chat_type": "p2p",
    "sender_type": "user",
    "message_type": "text",
    "content": "/help",
}

_CARD = {
    "type": "card.action.trigger",
    "host": "im_message",
    "message_id": "om_card",
    "event_id": "event-1",
    "chat_id": "oc_sample",
    "operator_id": "ou_sample",
    "action_tag": "button",
    "action_value": json.dumps({"action": "status", "revision": "3def5a231704feed", "index": 2}),
}


class MessageTests(unittest.TestCase):
    def assert_card_control(self, control, expected):
        raw = {
            "header": {"event_type": "card.action.trigger", "event_id": "event-1"},
            "event": {
                "host": "im_message", "operator": {"open_id": "ou_sample"},
                "context": {"open_message_id": "om_card", "open_chat_id": "oc_sample"},
                "action": control,
            },
        }
        flat = {k: v for k, v in _CARD.items() if not k.startswith("action_")}
        for key, value in control.items():
            if key in ("value", "form_value"):
                value = json.dumps(value)
            flat["action_" + key if key in ("tag", "name", "value") else key] = value
        for shape, payload in (("raw", raw), ("cli", flat)):
            with self.subTest(shape=shape):
                self.assertEqual(_parse_card_action(json.dumps(payload).encode()), expected)

    def test_model_picker_requires_named_dropdown_and_reads_standalone_option(self):
        value = {"action": "pick_model", "revision": "1704feed"}
        picker = {"tag": "select_static", "name": "model", "value": value, "option": "demo/model-1.0"}
        for model in ("demo/model-1.0", "x" * 256):
            self.assert_card_control({**picker, "option": model}, CardAction(
                "event-1", "om_card", "oc_sample", "ou_sample", "pick_model", "1704feed", fields={"model": model},
            ))
        for invalid in ("", "  ", "m\n", "\x00", "\ud800", "x" * 257, None, 2, ["model"]):
            with self.subTest(option=invalid):
                self.assert_card_control({**picker, "option": invalid}, None)
        for change in (
            {"tag": "button"}, {"tag": "multi_select_static"}, {"name": "sandbox"},
            {"form_value": {"model": "unexpected"}}, {"value": {**value, "index": 1}},
            {"value": {**value, "action": "reset_model"}}, {"value": {**value, "revision": ""}},
        ):
            with self.subTest(change=change):
                self.assert_card_control({**picker, **change}, None)

    def test_save_model_form_requires_exactly_two_short_nonempty_selections(self):
        button = {"tag": "button", "name": "save_model_1704feed", "value": {}}
        fields = {"effort": "high", "sandbox": "workspace-write"}
        self.assert_card_control({**button, "form_value": fields}, CardAction(
            "event-1", "om_card", "oc_sample", "ou_sample", "save_model", "1704feed", fields=fields,
        ))
        for form in (
            {}, {"sandbox": "workspace-write"}, {"effort": "high"}, {**fields, "model": "injected"},
            {**fields, "sandbox": None}, {**fields, "effort": ["high"]}, {**fields, "sandbox": " "},
            {**fields, "effort": ""}, {**fields, "sandbox": "x" * 65}, {**fields, "effort": "a\x00"},
        ):
            with self.subTest(form=form):
                self.assert_card_control({**button, "form_value": form}, None)

    def test_model_edit_and_task_submit_allow_optional_prompt_but_reject_extra_fields(self):
        for action in ("edit_model", "submit"):
            button = {"tag": "button", "name": f"{action}_1704feed"}
            for prompt in (None, "", " ", "  写代码\n跑测试  ", "中" * 1000):
                control = button if prompt is None else {**button, "value": {}, "form_value": {"prompt": prompt}}
                self.assert_card_control(control, CardAction(
                    "event-1", "om_card", "oc_sample", "ou_sample", action, "1704feed", prompt=prompt or "",
                ))
            for form in ({"prompt": None}, {"prompt": "x" * 1001}, {"prompt": "\ud800"}, {"sandbox": "full"}):
                self.assert_card_control({**button, "form_value": form}, None)

    def test_buttons_cannot_forge_model_selection_or_form_submit(self):
        reset = {"action": "reset_model", "revision": "1704feed"}
        self.assert_card_control({"tag": "button", "value": reset}, CardAction(
            "event-1", "om_card", "oc_sample", "ou_sample", "reset_model", "1704feed",
        ))
        for action in ("pick_model", "save_model", "edit_model", "submit", "submit_answer"):
            with self.subTest(action=action):
                self.assert_card_control({"tag": "button", "value": {**reset, "action": action}}, None)
        self.assert_card_control({"tag": "button", "name": "edit_model_1704feed", "value": reset}, None)
        self.assert_card_control({"tag": "button", "option": "fake-model", "value": reset}, None)

    def test_card_button_and_form_submission(self):
        expected = CardAction("event-1", "om_card", "oc_sample", "ou_sample", "status", "3def5a231704feed", 2)
        self.assertEqual(_parse_card_action(json.dumps(_CARD).encode()), expected)
        self.assertIsNone(_parse_message(json.dumps(_CARD).encode()))
        form = {
            **_CARD, "action_value": "", "action_name": "submit_3def5a231704feed",
            "form_value": json.dumps({"prompt": "更新文档\n运行测试"}),
        }
        self.assertEqual(_parse_card_action(json.dumps(form).encode()), CardAction(
            "event-1", "om_card", "oc_sample", "ou_sample", "submit", "3def5a231704feed", 0, "更新文档\n运行测试",
        ))

    def test_raw_card_event(self):
        payload = {
            "header": {"event_type": "card.action.trigger", "event_id": "e2"},
            "event": {
                "operator": {"open_id": "ou_sample"}, "host": "im_message",
                "context": {"open_message_id": "om_card", "open_chat_id": "oc_sample"},
                "action": {"tag": "button", "value": {"action": "next", "revision": "1704feed"}},
            },
        }
        self.assertEqual(_parse_card_action(json.dumps(payload).encode()), CardAction(
            "e2", "om_card", "oc_sample", "ou_sample", "next", "1704feed",
        ))
        answers = {"choice_0": "0", "text_0": "补充说明", "text_1": "其他答案"}
        payload["event"]["action"] = {"tag": "button", "name": "answer_1704feed", "form_value": answers}
        self.assertEqual(_parse_card_action(json.dumps(payload).encode()), CardAction(
            "e2", "om_card", "oc_sample", "ou_sample", "submit_answer", "1704feed", fields=answers,
        ))

    def test_answer_form_reads_cli_json_and_preserves_zero_and_free_text(self):
        answers = {"choice_0": "0", "text_0": "  第一行\n第二行  ", "choice_1": "12", "text_2": "📝" * 1000}
        payload = {
            **_CARD, "action_name": "answer_1704feed",
            "form_value": json.dumps({**answers, "text_1": "", "choice_2": None}),
        }
        del payload["action_value"]
        self.assertEqual(_parse_card_action(json.dumps(payload).encode()), CardAction(
            "event-1", "om_card", "oc_sample", "ou_sample", "submit_answer", "1704feed", fields=answers,
        ))
        # An empty form is omitted by the CLI. Let the question handler flag missing answers.
        del payload["form_value"]
        self.assertEqual(_parse_card_action(json.dumps(payload).encode()), CardAction(
            "event-1", "om_card", "oc_sample", "ou_sample", "submit_answer", "1704feed",
        ))

    def test_question_buttons_use_normal_callback_values(self):
        for action in ("answer", "cancel_question"):
            payload = {**_CARD, "action_value": json.dumps({"action": action, "revision": "1704feed"})}
            self.assertEqual(_parse_card_action(json.dumps(payload).encode()), CardAction(
                "event-1", "om_card", "oc_sample", "ou_sample", action, "1704feed",
            ))

    def test_answer_form_rejects_malformed_fields_and_forged_submissions(self):
        base = {**_CARD, "action_name": "answer_1704feed", "action_value": ""}
        for form in (
            "not JSON", "[]", {"prompt": "x"}, {"text_-1": "x"}, {"choice_00": "1"},
            {"choice_0": 0}, {"choice_0": True}, {"choice_0": "01"}, {"choice_0": "-1"},
            {"choice_0": "１２"}, {"choice_0": ["0"]}, {"text_0": {"value": "x"}},
            {"text_0": "a" * 1001}, {"text_0": "\x00"}, {"text_0": "\ud800"},
        ):
            with self.subTest(form=form):
                self.assertIsNone(_parse_card_action(json.dumps({**base, "form_value": form}).encode()))
        for fields in (
            {"action_tag": "select_static"}, {"action_name": "answer_"}, {"action_name": "answer_/x"},
            {"action_name": "", "action_value": {"action": "submit_answer", "revision": "1704feed"}},
            {"action_name": "", "action_value": _CARD["action_value"], "form_value": {"text_0": "x"}},
        ):
            with self.subTest(fields=fields):
                self.assertIsNone(_parse_card_action(json.dumps({**base, **fields}).encode()))

    def test_callback_rejects_wrong_host_missing_ids_and_invalid_controls(self):
        value = json.loads(_CARD["action_value"])
        for fields in (
            {"host": "im_top_notice"}, {"message_id": "other"}, {"chat_id": "ou_wrong"},
            {"operator_id": "bot"}, {"event_id": ""}, {"action_tag": "input"},
            {"action_value": "invalid"}, {"action_value": {"action": "new"}},
            {"action_value": {**value, "index": True}}, {"action_value": {**value, "index": -1}},
            {"action_value": {**value, "revision": "/.."}}, {"action_value": {**value, "action": "submit"}},
            {"action_name": "submit_1704feed", "form_value": {"prompt": "混合回调"}},
        ):
            with self.subTest(fields=fields):
                self.assertIsNone(_parse_card_action(json.dumps({**_CARD, **fields}).encode()))

    def test_parse_normalized_message(self):
        self.assertEqual(
            _parse_message(json.dumps(_NORMALIZED).encode()),
            Message("om_sample", "oc_sample", "ou_sample", "/help"),
        )

    def test_reject_non_direct_non_text_and_bot_messages(self):
        for fields in (
            {"chat_type": "group"}, {"message_type": "image"}, {"sender_type": "bot"},
            {"sender_id": "cli_sample"}, {"content": " "},
        ):
            with self.subTest(fields=fields):
                self.assertIsNone(_parse_message(json.dumps({**_NORMALIZED, **fields}).encode()))
        self.assertIsNone(_parse_message(b"invalid"))

    def test_parse_raw_message(self):
        event = {
            "header": {"event_type": "im.message.receive_v1"},
            "event": {
                "message": {
                    "message_id": "om_sample", "chat_id": "oc_sample", "chat_type": "p2p",
                    "msg_type": "text", "content": json.dumps({"text": "你好\n/help"}),
                },
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_sample"}},
            },
        }
        self.assertEqual(
            _parse_message(json.dumps(event).encode()),
            Message("om_sample", "oc_sample", "ou_sample", "你好\n/help"),
        )


class FeishuClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_card_and_patch_use_stdin_and_check_returned_id(self):
        client = FeishuClient("lark-cli")
        card = prompt_card("原会话", "3def5a231704feed")
        result = {"ok": True, "data": {"message_id": "om_card", "chat_id": "oc_sample"}}
        with patch.object(client, "_request", new_callable=AsyncMock, return_value=result) as request:
            message_id = await client.send_card("oc_sample", card, request_id="event-1")
            self.assertEqual(message_id, "om_card")
            await client.send_card("oc_sample", card, request_id="event-1")
            await client.send_card("oc_sample", card, request_id="event-2")
            await client.patch_card(message_id, card)
            first, retry, other, update = request.await_args_list
            self.assertEqual(first, retry)
            position = first.args.index("--idempotency-key") + 1
            self.assertNotEqual(first.args[position], other.args[position])
            self.assertEqual(first.args[:4], ("im", "+messages-send", "--as", "bot"))
            self.assertEqual(first.args[6:10], ("--msg-type", "interactive", "--content", "-"))
            self.assertEqual(json.loads(first.kwargs["stdin"]), card)
            self.assertEqual(update.args[:9], (
                "im", "messages", "patch", "--as", "bot", "--message-id", "om_card", "--data", "-",
            ))
            self.assertEqual(json.loads(json.loads(update.kwargs["stdin"])["content"]), card)

            for data in ({}, {"message_id": "wrong"}, {"message_id": "om_card", "chat_id": "oc_other"}):
                request.return_value = {"ok": True, "data": data}
                with self.assertRaises(FeishuError):
                    await client.send_card("oc_sample", card, request_id="om_sample")

    async def test_bad_card_id_or_oversized_content_rejected_locally(self):
        client = FeishuClient("lark-cli")
        card = prompt_card("原会话", "3def5a231704feed")
        self.assertTrue(card_fits(card))
        self.assertFalse(card_fits({"bad": float("nan")}))
        with patch.object(client, "_request", new_callable=AsyncMock) as request:
            with self.assertRaises(FeishuError):
                await client.patch_card("oc_chat", card)
            with self.assertRaises(FeishuError):
                await client.send_card("oc_sample", card, request_id="")
            card["header"]["title"]["content"] = "中" * 11_000
            self.assertFalse(card_fits(card))
            with self.assertRaises(FeishuError):
                await client.send_card("oc_sample", card, request_id="om_sample")
            with self.assertRaises(FeishuError):
                await client.patch_card("om_card", card)
            request.assert_not_called()

    async def test_send_targets_chat_and_uses_stdin_and_deterministic_keys(self):
        client = FeishuClient("lark-cli")
        with patch.object(client, "_request", new_callable=AsyncMock) as request:
            await client.send("oc_sample", "@file.txt\n- 文字", request_id="om_sample")
            await client.send("oc_sample", "retried", request_id="om_sample")
            await client.send("oc_sample", "second part", request_id="om_sample", key_suffix="part-2")
        first, second, third = request.await_args_list
        self.assertEqual(first.kwargs["stdin"], "@file.txt\n- 文字".encode("utf-8"))
        self.assertEqual(first.args[:2], ("im", "+messages-send"))
        self.assertEqual(first.args[first.args.index("--chat-id") + 1], "oc_sample")
        self.assertNotIn("--message-id", first.args)
        self.assertNotIn("om_sample", first.args)
        text_index = first.args.index("--text")
        key_index = first.args.index("--idempotency-key") + 1
        self.assertEqual(first.args[text_index + 1], "-")
        self.assertLessEqual(len(first.args[key_index]), 50)
        self.assertEqual(first.args[key_index], second.args[key_index])
        self.assertNotEqual(first.args[key_index], third.args[key_index])

    async def test_send_requires_valid_destination_and_request_id(self):
        client = FeishuClient("lark-cli")
        with patch.object(client, "_request", new_callable=AsyncMock) as request:
            with self.assertRaises(FeishuError):
                await client.send("ou_sample", "text", request_id="om_sample")
            with self.assertRaises(FeishuError):
                await client.send("oc_sample", "text", request_id="oc_sample")
        request.assert_not_called()

    async def test_reply_quotes_original_message_in_chat_with_distinct_part_keys(self):
        client = FeishuClient("lark-cli")
        with patch.object(client, "_request", new_callable=AsyncMock) as request:
            await client.reply("om_sample", "第一行\n  第二行", key_suffix="part-1")
            await client.reply("om_sample", "首段重试", key_suffix="part-1")
            await client.reply("om_sample", "第二段", key_suffix="part-2")
            await client.send("oc_sample", "独立消息", request_id="om_sample", key_suffix="part-1")
        first, retry, second, independent = request.await_args_list
        self.assertEqual(first.args[:8], (
            "im", "+messages-reply", "--as", "bot", "--message-id", "om_sample", "--text", "-",
        ))
        self.assertEqual(first.kwargs["stdin"], "第一行\n  第二行".encode("utf-8"))
        self.assertNotIn("--reply-in-thread", first.args)
        self.assertNotIn("--chat-id", first.args)
        key_position = first.args.index("--idempotency-key") + 1
        self.assertEqual(first.args[key_position], retry.args[key_position])
        self.assertNotEqual(first.args[key_position], second.args[key_position])
        self.assertNotEqual(first.args[key_position], independent.args[key_position])

    async def test_reply_rejects_invalid_message_id_or_blank_text(self):
        client = FeishuClient("lark-cli")
        with patch.object(client, "_request", new_callable=AsyncMock) as request:
            with self.assertRaises(FeishuError):
                await client.reply("oc_sample", "结果")
            with self.assertRaises(FeishuError):
                await client.reply("om_sample", " \n")
            with self.assertRaises(FeishuError):
                await client.reply_markdown("oc_sample", "结果")
            with self.assertRaises(FeishuError):
                await client.reply_markdown_file("oc_sample", "reply.md", "结果")
            with self.assertRaises(FeishuError):
                await client.reply_markdown_file("om_sample", "../reply.md", "结果")
            for text in (" \n", "\ud800", "中" * 11_000):
                self.assertFalse(markdown_fits(text))
                with self.assertRaises(FeishuError):
                    await client.reply_markdown("om_sample", text)
        request.assert_not_called()

    async def test_markdown_reply_preserves_model_output_in_post_without_resolving_images(self):
        client = FeishuClient("lark-cli")
        text = (
            "@./private.md\n# 标题\n\n\n  **内容**\n```\n  x = 1\n```\n"
            "![local](./secret.png)\n![remote](https://example.invalid/image.png)\n"
        )
        with patch.object(client, "_request", new_callable=AsyncMock) as request:
            await client.reply_markdown("om_sample", text)
        request.assert_awaited_once()
        call = request.await_args
        self.assertEqual(call.args[:10], (
            "im", "+messages-reply", "--as", "bot", "--message-id", "om_sample",
            "--msg-type", "post", "--content", "-",
        ))
        self.assertNotIn("--markdown", call.args)
        self.assertNotIn("--reply-in-thread", call.args)
        self.assertNotIn("private", " ".join(call.args))
        post = json.loads(call.kwargs["stdin"])
        self.assertEqual(post, {"zh_cn": {"content": [[{"tag": "md", "text": text}]]}})

    async def test_markdown_and_plain_replies_keep_mention_examples_inert(self):
        client = FeishuClient("lark-cli")
        text = '<at id=all></at> <at user_id="ou_sample">名字</at> <AT\nopen_id=all/> <attribute>'
        with patch.object(client, "_request", new_callable=AsyncMock) as request:
            await client.reply_markdown("om_sample", text)
            await client.reply("om_sample", text)
        rich, plain = request.await_args_list
        rendered = json.loads(rich.kwargs["stdin"])["zh_cn"]["content"][0][0]["text"]
        self.assertEqual(rendered.count("<\u200b"), 3)
        self.assertEqual(rendered.replace("\u200b", ""), text)
        self.assertEqual(plain.kwargs["stdin"].decode(), rendered)

    async def test_markdown_fits_counts_serialized_utf8_bytes_including_escaping(self):
        client = FeishuClient("lark-cli")
        text = '你好\n"标题" <at id=all>'
        with patch.object(client, "_request", new_callable=AsyncMock) as request:
            await client.reply_markdown("om_sample", text)
            size = len(request.await_args.kwargs["stdin"])
            with patch("feishu_codex_bridge.feishu._MAX_POST_BYTES", size):
                self.assertTrue(markdown_fits(text))
                self.assertFalse(markdown_fits(text + "a"))
                with self.assertRaises(FeishuError):
                    await client.reply_markdown("om_sample", text + "a")
            request.assert_awaited_once()

    async def test_markdown_replies_and_plain_fallback_share_deduplication_key(self):
        client = FeishuClient("lark-cli")
        with patch.object(client, "_request", new_callable=AsyncMock) as request:
            await client.reply_markdown("om_sample", "首次")
            await client.reply_markdown_file("om_sample", "reply.md", "重试")
            await client.reply("om_sample", "回退")
            await client.reply_markdown_file("om_sample", "reply.md", "第二次", key_suffix="event-2")
            await client.reply_markdown("om_sample", "第二次", key_suffix="event-2")
            await client.reply_markdown("om_other", "另一个请求")
        keys = [call.args[call.args.index("--idempotency-key") + 1] for call in request.await_args_list]
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(keys[0], keys[2])
        self.assertEqual(keys[3], keys[4])
        self.assertEqual(len(set(keys)), 3)

    async def test_send_post_preserves_markdown_and_sends_an_independent_message(self):
        client = FeishuClient("lark-cli")
        markdown = "| 项目 | 状态 |\n| --- | --- |\n| A\\|B | 空闲 |"
        with patch.object(client, "_request", new_callable=AsyncMock) as request:
            await client.send_post("oc_sample", "会话列表", markdown, request_id="om_sample")
        args = request.await_args.args
        self.assertEqual(args[args.index("--msg-type"):args.index("--content") + 2], ("--msg-type", "post", "--content", "-"))
        self.assertNotIn("--message-id", args)
        post = json.loads(request.await_args.kwargs["stdin"])
        self.assertEqual(post["zh_cn"], {"title": "会话列表", "content": [[{"tag": "md", "text": markdown}]]})

    async def test_markdown_upload_uses_private_relative_file_in_child_cwd(self):
        text = "# 会话\n\n  保留缩进\n\n```\nprivate\n<at id=all>\n```\n"
        code = """
import hashlib, json, os, pathlib, sys
path = pathlib.Path(sys.argv[sys.argv.index('--file') + 1])
assert hashlib.sha256(path.read_bytes()).hexdigest() == os.environ['EXPECTED_DIGEST']
if os.name == 'posix':
    assert os.stat('.').st_mode & 0o077 == 0
    assert path.stat().st_mode & 0o077 == 0
print(json.dumps({'ok': True}))
"""
        client = FeishuClient(sys.executable, env={"EXPECTED_DIGEST": hashlib.sha256(text.encode()).hexdigest()})
        original = Path.cwd()
        with patch.object(client, "_command", (sys.executable, "-c", code)), \
                patch.object(client, "_start", wraps=client._start) as start:
            await client.send_markdown("oc_sample", "file_历史-1.md", text, request_id="om_sample")
            await client.reply_markdown_file("om_sample", "codex-reply.md", text)
        sent, reply = start.await_args_list
        self.assertEqual(sent.args[:8], (
            "im", "+messages-send", "--as", "bot", "--chat-id", "oc_sample", "--file", "./file_历史-1.md",
        ))
        self.assertEqual(reply.args[:8], (
            "im", "+messages-reply", "--as", "bot", "--message-id", "om_sample", "--file", "./codex-reply.md",
        ))
        self.assertNotIn("--reply-in-thread", reply.args)
        for call in (sent, reply):
            self.assertNotIn("private", " ".join(call.args))
            self.assertFalse(Path(call.kwargs["cwd"]).exists())
        self.assertEqual(Path.cwd(), original)

    async def test_markdown_keys_deduplicate_retries_without_suppressing_history_card(self):
        client = FeishuClient("lark-cli")
        result = {"ok": True, "data": {"message_id": "om_card"}}
        with patch.object(client, "_request", new_callable=AsyncMock, return_value=result) as request:
            for event, suffix in (("event-1", "history"), ("event-1", "history"),
                                  ("event-2", "history"), ("event-1", "part-2")):
                await client.send_markdown("oc_sample", "history.md", "内容", request_id=event, key_suffix=suffix)
            await client.send_card("oc_sample", {}, request_id="event-1", key_suffix="history")
        keys = [call.args[call.args.index("--idempotency-key") + 1] for call in request.await_args_list]
        self.assertLessEqual(len(keys[0]), 50)
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(len(set(keys)), 4)

    async def test_markdown_temp_directory_cleaned_on_error_and_cancellation(self):
        client = FeishuClient("lark-cli")
        for error in (FeishuError("失败"), asyncio.CancelledError(), OSError("secret")):
            with patch.object(client, "_request", side_effect=error) as request:
                expected = asyncio.CancelledError if isinstance(error, asyncio.CancelledError) else FeishuError
                with self.assertRaises(expected) as raised:
                    await client.send_markdown("oc_sample", "history.md", "secret", request_id="event-1")
                self.assertNotIn("secret", str(raised.exception))
                self.assertFalse(Path(request.await_args.kwargs["cwd"]).exists())

    async def test_markdown_upload_timeout_stops_sender_and_removes_file(self):
        client = FeishuClient(sys.executable)
        sleeper = (sys.executable, "-c", "import time; time.sleep(10)")
        with patch.object(client, "_command", sleeper), \
                patch.object(client, "_start", wraps=client._start) as start, \
                patch("feishu_codex_bridge.feishu._UPLOAD_TIMEOUT", 0.05), \
                self.assertRaisesRegex(FeishuError, "超时"):
            await client.send_markdown("oc_sample", "history.md", "private", request_id="om_sample")
        self.assertFalse(Path(start.await_args.kwargs["cwd"]).exists())

    async def test_markdown_rejects_unsafe_paths_and_invalid_uploads_locally(self):
        client = FeishuClient("lark-cli")
        with patch.object(client, "_request", new_callable=AsyncMock) as request, \
                patch("feishu_codex_bridge.feishu._MAX_FILE_BYTES", 4):
            for filename in ("../x.md", "/x.md", "dir/x.md", "dir\\x.md", "https://host/x.md", "x.txt", "a\n.md"):
                with self.subTest(filename=filename), self.assertRaises(FeishuError):
                    await client.send_markdown("oc_sample", filename, "ok", request_id="om_sample")
            for chat, text, event in (("ou_user", "ok", "om_a"), ("oc_sample", "ok", ""),
                                      ("oc_sample", "  ", "om_a"), ("oc_sample", "超长", "om_a")):
                with self.subTest(chat=chat, text=text, event=event), self.assertRaises(FeishuError):
                    await client.send_markdown(chat, "history.md", text, request_id=event)
            request.assert_not_called()

    async def test_event_iterator_closes_its_process(self):
        code = "import sys; print(sys.argv[1], flush=True); sys.stdin.read()"
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "-c", code, json.dumps(_NORMALIZED),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        client = FeishuClient("lark-cli")
        with patch.object(client, "_start", new_callable=AsyncMock, return_value=process):
            async with aclosing(client.events()) as events:
                message = await asyncio.wait_for(anext(events), timeout=5)
                self.assertEqual(message.text, "/help")
        self.assertIsNotNone(process.returncode)

    async def test_two_listeners_keep_per_stream_order_and_close_both_processes(self):
        client = FeishuClient("lark-cli", cards_enabled=True)
        consumers = {}

        async def start(*args):
            self.assertEqual(args[:2], ("event", "consume"))
            self.assertEqual(args[3:], ("--as", "bot"))
            data = {
                "im.message.receive_v1": [_NORMALIZED, {**_NORMALIZED, "content": "/status 1"}],
                "card.action.trigger": [_CARD, {**_CARD, "event_id": "event-2"}],
            }[args[2]]
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-u", "-c", "import sys; print(sys.argv[1], flush=True); sys.stdin.read()",
                "\n".join(json.dumps(event) for event in data),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            consumers[args[2]] = process
            return process

        with patch.object(client, "_start", side_effect=start):
            async with aclosing(client.events()) as events:
                seen = [await asyncio.wait_for(anext(events), 5) for _ in range(4)]
        self.assertEqual([event.text for event in seen if isinstance(event, Message)], ["/help", "/status 1"])
        self.assertEqual([event.event_id for event in seen if isinstance(event, CardAction)], ["event-1", "event-2"])
        self.assertEqual(len(consumers), 2)
        self.assertTrue(all(proc.returncode is not None for proc in consumers.values()))

    async def test_card_listener_error_leaves_text_available(self):
        client = FeishuClient("lark-cli", cards_enabled=True)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "-c", "import sys; print(sys.argv[1], flush=True); sys.stdin.read()",
            json.dumps(_NORMALIZED), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )

        async def start(*args):
            if args[2] == "card.action.trigger":
                raise FeishuError("callback unavailable")
            return process

        with patch.object(client, "_start", side_effect=start), self.assertLogs(level="WARNING"):
            async with aclosing(client.events()) as events:
                self.assertEqual((await asyncio.wait_for(anext(events), 5)).text, "/help")
        self.assertIsNotNone(process.returncode)

    async def test_card_doctor_uses_separate_bot_preflight(self):
        client = FeishuClient("lark-cli")
        with patch.object(client, "_request", new_callable=AsyncMock, return_value={}) as request:
            with self.assertRaisesRegex(FeishuError, "card.action.trigger"):
                await client.doctor_cards()
            self.assertEqual(request.await_args.args, ("event", "consume", "card.action.trigger", "--as", "bot", "--dry-run"))

    async def test_doctor_requires_ready_decision(self):
        client = FeishuClient("lark-cli")
        payload = {"ok": True, "data": {"decision": {"status": "ready"}}}
        with patch.object(client, "_request", new_callable=AsyncMock, return_value=payload) as request:
            await client.doctor()
            self.assertIn("--dry-run", request.await_args.args)
            payload["data"]["decision"] = {
                "status": "blocked",
                "preconditions": [{"name": "console_event_published", "status": "missing"}],
            }
            with self.assertRaisesRegex(FeishuError, "console_event_published"):
                await client.doctor()
