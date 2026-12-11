"""Feishu messaging through the authenticated local lark-cli."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any

_EVENT_KEY = "im.message.receive_v1"
_EVENT_ARGS = ("event", "consume", _EVENT_KEY, "--as", "bot")
_COMMAND_TIMEOUT = 30
_MAX_REPLY_BYTES = 100 * 1024
_MAX_POST_BYTES = 30 * 1024
_ID_SUFFIX = re.compile(r"[A-Za-z0-9_-]+")
_STATUS_NAME = re.compile(r"[A-Za-z0-9_ -]{1,60}")
_LOG = logging.getLogger(__name__)


class FeishuError(Exception):
    """A Feishu command could not be started or completed."""


@dataclass(frozen=True, slots=True)
class Message:
    message_id: str
    chat_id: str
    sender_id: str
    text: str


def _valid_id(value: Any, prefix: str) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(prefix)
        and _ID_SUFFIX.fullmatch(value[len(prefix):]) is not None
    )


def _build_message(message_id: Any, chat_id: Any, sender_id: Any, text: Any) -> Message | None:
    if not (
        _valid_id(message_id, "om_")
        and _valid_id(chat_id, "oc_")
        and _valid_id(sender_id, "ou_")
        and isinstance(text, str)
        and text.strip()
    ):
        return None
    return Message(message_id, chat_id, sender_id, text)


def _json_object(data: str | bytes) -> dict[str, Any]:
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _text_payload(text: str) -> bytes:
    if not text.strip():
        raise FeishuError("无法发送空白回复。")
    if len(json.dumps({"text": text})) > _MAX_REPLY_BYTES:
        raise FeishuError("飞书回复过长，请缩短内容后重试。")
    return text.encode("utf-8")


def _idempotency_key(destination: str, request_id: str, key_suffix: str) -> str:
    key = f"{destination}\x00{request_id}\x00{key_suffix}".encode("utf-8")
    return hashlib.sha256(key).hexdigest()[:40]


def _parse_message(line: bytes) -> Message | None:
    payload = _json_object(line)
    if payload.get("type") == _EVENT_KEY:
        if (payload.get("chat_type"), payload.get("message_type"), payload.get("sender_type")) != (
            "p2p", "text", "user",
        ):
            return None
        return _build_message(
            payload.get("message_id") or payload.get("id"),
            payload.get("chat_id"),
            payload.get("sender_id"),
            payload.get("content"),
        )

    header = payload.get("header")
    event = payload.get("event")
    if not isinstance(header, dict) or header.get("event_type") != _EVENT_KEY or not isinstance(event, dict):
        return None
    message, sender = event.get("message"), event.get("sender")
    if not isinstance(message, dict) or not isinstance(sender, dict):
        return None
    if (message.get("chat_type"), message.get("msg_type"), sender.get("sender_type")) != (
        "p2p", "text", "user",
    ):
        return None
    sender_id, content = sender.get("sender_id"), message.get("content")
    if not isinstance(sender_id, dict) or not isinstance(content, str):
        return None
    return _build_message(
        message.get("message_id"), message.get("chat_id"), sender_id.get("open_id"),
        _json_object(content).get("text"),
    )


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    if process.stdin is not None:
        process.stdin.close()
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(process.communicate(), timeout=5)
    except asyncio.TimeoutError:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.communicate()


class FeishuClient:
    def __init__(
        self,
        executable: str,
        *,
        profile: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._command = (executable, "--profile", profile) if profile else (executable,)
        self._env = {**os.environ, **env} if env is not None else None

    async def _start(self, *args: str) -> asyncio.subprocess.Process:
        try:
            # A live stdin keeps an unbounded event consumer connected under a service.
            return await asyncio.create_subprocess_exec(
                *self._command, *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=self._env,
                limit=1024 * 1024,
            )
        except OSError as exc:
            raise FeishuError("无法启动 lark-cli，请检查程序路径和执行权限。") from exc

    async def events(self) -> AsyncIterator[Message]:
        loop = asyncio.get_running_loop()
        delay = 1
        while True:
            process = await self._start(*_EVENT_ARGS)
            connected_at = loop.time()
            assert process.stdout is not None
            try:
                while True:
                    try:
                        line = await process.stdout.readline()
                    except ValueError:
                        _LOG.warning("已忽略超过读取大小限制的飞书事件。")
                        continue
                    if not line:
                        break
                    message = _parse_message(line)
                    if message is not None:
                        yield message
                await process.wait()
            finally:
                await _stop_process(process)

            if loop.time() - connected_at >= 60:
                delay = 1
            _LOG.warning("飞书监听退出（状态 %s），%s 秒后重连。", process.returncode, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _request(self, *args: str, operation: str, stdin: bytes | None = None) -> dict[str, Any]:
        process = await self._start(*args)
        try:
            stdout, _ = await asyncio.wait_for(
                process.communicate(stdin), timeout=_COMMAND_TIMEOUT,
            )
        except asyncio.TimeoutError as exc:
            raise FeishuError(f"{operation}超时。") from exc
        finally:
            if process.returncode is None:
                await _stop_process(process)
        payload = _json_object(stdout)
        if process.returncode or payload.get("ok") is not True:
            if process.returncode:
                raise FeishuError(f"{operation}失败（lark-cli 退出码 {process.returncode}）。")
            raise FeishuError(f"{operation}未返回成功状态。")
        return payload

    async def send(self, chat_id: str, text: str, *, request_id: str, key_suffix: str = "reply") -> None:
        await self._send_message(chat_id, request_id, key_suffix, ("--text", "-"), _text_payload(text))

    async def reply(self, message_id: str, text: str, *, key_suffix: str = "reply") -> None:
        if not _valid_id(message_id, "om_"):
            raise FeishuError("无效的飞书请求消息 ID。")
        await self._request(
            "im", "+messages-reply", "--as", "bot", "--message-id", message_id,
            "--text", "-", "--idempotency-key", _idempotency_key("reply", message_id, key_suffix),
            "--format", "json", operation="飞书消息回复", stdin=_text_payload(text),
        )

    async def send_post(self, chat_id: str, title: str, markdown: str, *, request_id: str) -> None:
        post = {"zh_cn": {"title": title, "content": [[{"tag": "md", "text": markdown}]]}}
        content = json.dumps(post, ensure_ascii=False).encode("utf-8")
        if len(content) > _MAX_POST_BYTES:
            raise FeishuError("飞书回复过长，请缩短内容后重试。")
        await self._send_message(chat_id, request_id, "reply", ("--msg-type", "post", "--content", "-"), content)

    async def _send_message(
        self, chat_id: str, request_id: str, key_suffix: str, content_args: tuple[str, ...], content: bytes,
    ) -> None:
        if not _valid_id(chat_id, "oc_"):
            raise FeishuError("无法发送到无效的飞书会话 ID。")
        if not _valid_id(request_id, "om_"):
            raise FeishuError("无效的飞书请求消息 ID。")
        await self._request(
            "im", "+messages-send", "--as", "bot", "--chat-id", chat_id,
            *content_args, "--idempotency-key", _idempotency_key(chat_id, request_id, key_suffix),
            "--format", "json",
            operation="飞书消息发送", stdin=content,
        )

    async def doctor(self) -> None:
        payload = await self._request(*_EVENT_ARGS, "--dry-run", operation="飞书接收事件预检")
        data = payload.get("data")
        decision = data.get("decision") if isinstance(data, dict) else None
        if isinstance(decision, dict) and decision.get("status") == "ready":
            return
        failed = []
        checks = decision.get("preconditions") if isinstance(decision, dict) else None
        if isinstance(checks, list):
            for check in checks:
                if not isinstance(check, dict) or check.get("status") == "ok":
                    continue
                name = check.get("name")
                if isinstance(name, str) and _STATUS_NAME.fullmatch(name):
                    failed.append(name)
        detail = f" 检查项 {'、'.join(failed)}。" if failed else ""
        raise FeishuError(f"飞书事件暂未就绪，请检查机器人配置和事件订阅。{detail}")
