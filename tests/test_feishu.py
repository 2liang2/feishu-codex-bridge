import asyncio
import json
import sys
import unittest
from contextlib import aclosing
from unittest.mock import AsyncMock, patch

from feishu_codex_bridge.feishu import FeishuClient, FeishuError, Message, _parse_message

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


class MessageTests(unittest.TestCase):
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
        request.assert_not_called()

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
