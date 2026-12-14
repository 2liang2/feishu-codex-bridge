"""Feishu messaging through the authenticated local lark-cli."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any

_EVENT_KEY = "im.message.receive_v1"
_CARD_KEY = "card.action.trigger"
_COMMAND_TIMEOUT = 30
_UPLOAD_TIMEOUT = 90
_MAX_REPLY_BYTES = 100 * 1024
_MAX_POST_BYTES = 30 * 1024
_MAX_FILE_BYTES = 30 * 1024 * 1024
_ID_SUFFIX = re.compile(r"[A-Za-z0-9_-]+")
_EVENT_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_ACTION = re.compile(r"[a-z][a-z0-9_]{0,39}")
_REVISION = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FORM_BUTTON = re.compile(r"(submit|answer|edit_model|save_model)_(.*)")
_ANSWER_FIELD = re.compile(r"(?:choice|text)_(?:0|[1-9][0-9]*)")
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
    event_id: str | None = None


@dataclass(frozen=True, slots=True)
class CardAction:
    event_id: str
    message_id: str
    chat_id: str
    operator_id: str
    action: str
    revision: str
    index: int = 0
    prompt: str = ""
    fields: dict[str, str] = field(default_factory=dict, hash=False, repr=False)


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


def _without_mentions(text: str) -> str:
    # lark-cli rewrites inline <at> tags even in raw post JSON. Keep them visible but inert.
    return re.sub(r"<(?=at[\s/>])", "<\u200b", text, flags=re.IGNORECASE)


def _text_payload(text: str) -> bytes:
    if not isinstance(text, str) or not text.strip():
        raise FeishuError("无法发送空白回复。")
    text = _without_mentions(text)
    if len(json.dumps({"text": text})) > _MAX_REPLY_BYTES:
        raise FeishuError("飞书回复过长，请缩短内容后重试。")
    try:
        return text.encode("utf-8")
    except UnicodeError:
        raise FeishuError("飞书回复内容无法编码。") from None


def _post_payload(text: str, *, title: str | None = None) -> bytes:
    if not isinstance(text, str) or not text.strip():
        raise FeishuError("无法发送空白回复。")
    # --markdown normalizes headings and may fetch and upload URLs from model output.
    locale: dict[str, Any] = {"content": [[{"tag": "md", "text": _without_mentions(text)}]]}
    if title is not None:
        locale["title"] = _without_mentions(title)
    try:
        content = json.dumps({"zh_cn": locale}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeError:
        raise FeishuError("飞书回复内容无法编码。") from None
    if len(content) > _MAX_POST_BYTES:
        raise FeishuError("飞书回复过长，请缩短内容后重试。")
    return content


def markdown_fits(text: str) -> bool:
    """Check the full UTF-8 payload of an untitled Markdown reply."""
    if not isinstance(text, str) or len(text) > _MAX_POST_BYTES:
        return False
    try:
        _post_payload(text)
    except FeishuError:
        return False
    return True


def _card_payload(card: dict[str, Any]) -> bytes:
    try:
        content = json.dumps(card, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError) as exc:
        raise FeishuError("飞书卡片内容无法编码。") from exc
    if len(content) > _MAX_POST_BYTES:
        raise FeishuError("飞书卡片超过大小限制，请缩短内容后重试。")
    return content


def card_fits(card: dict[str, Any]) -> bool:
    try:
        _card_payload(card)
    except FeishuError:
        return False
    return True


def _idempotency_key(destination: str, request_id: str, key_suffix: str) -> str:
    key = f"{destination}\x00{request_id}\x00{key_suffix}".encode("utf-8")
    return hashlib.sha256(key).hexdigest()[:40]


def _reply_target(message_id: str) -> tuple[str, ...]:
    if not _valid_id(message_id, "om_"):
        raise FeishuError("无效的飞书请求消息 ID。")
    return "im", "+messages-reply", "--as", "bot", "--message-id", message_id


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


def _action_fields(value: Any) -> dict[str, Any] | None:
    # lark-cli emits JSON strings, the unmodified v2 envelope uses objects.
    if value is None or value == "":
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value if isinstance(value, dict) else None


def _valid_form_text(value: Any) -> bool:
    return (
        isinstance(value, str) and len(value) <= 1000 and "\x00" not in value
        and not any("\ud800" <= char <= "\udfff" for char in value)
    )


def _valid_selection(value: Any, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable() and bool(value.strip())


def _answer_fields(form: dict[str, Any]) -> dict[str, str] | None:
    fields = {}
    for key, answer in form.items():
        if not _ANSWER_FIELD.fullmatch(key):
            return None
        if answer is None or answer == "":
            continue
        if not _valid_form_text(answer):
            return None
        if key.startswith("choice_") and not re.fullmatch(r"0|[1-9][0-9]*", answer):
            return None
        fields[key] = answer
    return fields


def _parse_card_action(line: bytes) -> CardAction | None:
    payload = _json_object(line)
    if payload.get("type") == _CARD_KEY:
        if payload.get("host") != "im_message":
            return None
        event_id, message_id = payload.get("event_id"), payload.get("message_id")
        chat_id, operator_id = payload.get("chat_id"), payload.get("operator_id")
        tag, option = payload.get("action_tag"), payload.get("option")
        name = payload.get("action_name")
        value = _action_fields(payload.get("action_value"))
        form = _action_fields(payload.get("form_value"))
    else:
        header, event = payload.get("header"), payload.get("event")
        if not isinstance(header, dict) or header.get("event_type") != _CARD_KEY or not isinstance(event, dict):
            return None
        control, context, operator = event.get("action"), event.get("context"), event.get("operator")
        if not isinstance(control, dict) or not isinstance(context, dict) or not isinstance(operator, dict):
            return None
        if event.get("host") != "im_message":
            return None
        event_id, message_id = header.get("event_id"), context.get("open_message_id")
        chat_id, operator_id = context.get("open_chat_id"), operator.get("open_id")
        tag, option = control.get("tag"), control.get("option")
        name = control.get("name")
        value = _action_fields(control.get("value"))
        form = _action_fields(control.get("form_value"))

    if value is None or form is None or not (
        isinstance(event_id, str) and _EVENT_ID.fullmatch(event_id)
        and _valid_id(message_id, "om_") and _valid_id(chat_id, "oc_") and _valid_id(operator_id, "ou_")
    ):
        return None

    index = 0
    prompt = ""
    fields: dict[str, str] = {}
    if tag == "select_static":
        if (name != "model" or form or value.keys() != {"action", "revision"}
                or value["action"] != "pick_model" or not _valid_selection(option, 256)):
            return None
        action, revision = "pick_model", value["revision"]
        fields = {"model": option}
    elif tag != "button" or option not in (None, ""):
        return None
    elif isinstance(name, str) and (button := _FORM_BUTTON.fullmatch(name)):
        # Card 2.0 form buttons encode their action and revision in the name alone.
        if value:
            return None
        action, revision = button.groups()
        if action == "answer":
            action = "submit_answer"
            answers = _answer_fields(form)
            if answers is None:
                return None
            fields = answers
        elif action == "save_model":
            if form.keys() != {"effort", "sandbox"} or not all(_valid_selection(v, 64) for v in form.values()):
                return None
            fields = form
        else:
            # Only the stored card binding distinguishes a new task from a continuation.
            prompt = form.get("prompt", "")
            if form.keys() - {"prompt"} or not _valid_form_text(prompt):
                return None
    else:
        action, revision, index = value.get("action"), value.get("revision"), value.get("index", 0)
        if form or action in ("submit", "submit_answer", "edit_model", "save_model", "pick_model"):
            return None
    if not (
        isinstance(action, str) and _ACTION.fullmatch(action)
        and isinstance(revision, str) and _REVISION.fullmatch(revision)
        and type(index) is int and 0 <= index <= 20
    ):
        return None
    return CardAction(event_id, message_id, chat_id, operator_id, action, revision, index, prompt, fields)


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
        cards_enabled: bool = False,
    ) -> None:
        self.cards_enabled = cards_enabled
        self.cards_pending = False
        self._retry_after = 0.0
        self._cards_ready = asyncio.Event()
        self._command = (executable, "--profile", profile) if profile else (executable,)
        self._env = {**os.environ, **env} if env is not None else None

    async def _start(self, *args: str, cwd: str | None = None) -> asyncio.subprocess.Process:
        try:
            # A live stdin keeps an unbounded event consumer connected under a service.
            return await asyncio.create_subprocess_exec(
                *self._command, *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=self._env,
                cwd=cwd,
                limit=1024 * 1024,
            )
        except OSError as exc:
            raise FeishuError("无法启动 lark-cli，请检查程序路径和执行权限。") from exc

    async def events(self) -> AsyncIterator[Message | CardAction]:
        # The CLI accepts one event key per consumer. Both consumers share
        # its event bus and profile, with independent reconnect/backoff.
        queue: asyncio.Queue[Message | CardAction | Exception] = asyncio.Queue(maxsize=32)
        keys = (_EVENT_KEY, _CARD_KEY) if self.cards_enabled or self.cards_pending else (_EVENT_KEY,)
        listeners = [asyncio.create_task(self._listen(key, queue)) for key in keys]
        try:
            while True:
                event = await queue.get()
                if isinstance(event, Exception):
                    raise event
                yield event
        finally:
            for listener in listeners:
                listener.cancel()
            await asyncio.gather(*listeners, return_exceptions=True)

    async def _listen(self, key: str, queue: asyncio.Queue[Message | CardAction | Exception]) -> None:
        if key == _CARD_KEY and not self.cards_enabled:
            await self._cards_ready.wait()
        loop = asyncio.get_running_loop()
        delay = 1
        while True:
            connected_at = loop.time()
            try:
                status = await self._consume(key, queue)
            except Exception as exc:
                if key == _EVENT_KEY:
                    await queue.put(exc)
                    return
                # Callback setup failures must leave normal chat operational.
                status = type(exc).__name__
            if loop.time() - connected_at >= 60:
                delay = 1
            _LOG.warning("飞书监听 %s 退出（状态 %s），%s 秒后重连。", key, status, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _consume(self, key: str, queue: asyncio.Queue[Message | CardAction | Exception]) -> int:
        parse = _parse_card_action if key == _CARD_KEY else _parse_message
        process = await self._start("event", "consume", key, "--as", "bot")
        try:
            assert process.stdout is not None
            while True:
                try:
                    line = await process.stdout.readline()
                except ValueError:
                    _LOG.warning("已忽略超过读取大小限制的飞书事件。")
                    continue
                if not line:
                    return await process.wait()
                event = parse(line)
                if event is not None:
                    await queue.put(event)
        finally:
            await _stop_process(process)

    async def _request(
        self, *args: str, operation: str, stdin: bytes | None = None,
        cwd: str | None = None, timeout: float = _COMMAND_TIMEOUT,
    ) -> dict[str, Any]:
        process = await self._start(*args, cwd=cwd)
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(stdin), timeout=timeout)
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
        await self._request(
            *_reply_target(message_id), "--text", "-",
            "--idempotency-key", _idempotency_key("reply", message_id, key_suffix),
            "--format", "json", operation="飞书消息回复", stdin=_text_payload(text),
        )

    async def reply_markdown(self, message_id: str, text: str, *, key_suffix: str = "reply") -> None:
        await self._request(
            *_reply_target(message_id), "--msg-type", "post", "--content", "-",
            "--idempotency-key", _idempotency_key("reply", message_id, key_suffix),
            "--format", "json", operation="飞书消息回复", stdin=_post_payload(text),
        )

    async def reply_markdown_file(
        self, message_id: str, filename: str, text: str, *, key_suffix: str = "reply",
    ) -> None:
        await self._upload_markdown(
            _reply_target(message_id), filename, text, _idempotency_key("reply", message_id, key_suffix),
        )

    async def send_post(self, chat_id: str, title: str, markdown: str, *, request_id: str) -> None:
        content = _post_payload(markdown, title=title)
        await self._send_message(chat_id, request_id, "reply", ("--msg-type", "post", "--content", "-"), content)

    async def send_markdown(
        self, chat_id: str, filename: str, text: str, *, request_id: str, key_suffix: str = "history",
    ) -> None:
        """Upload a Markdown file without putting the conversation in the command line."""
        if not _valid_id(chat_id, "oc_"):
            raise FeishuError("无法发送到无效的飞书会话 ID。")
        if not isinstance(request_id, str) or not _EVENT_ID.fullmatch(request_id):
            raise FeishuError("无效的飞书文件请求 ID。")
        # A history card and its file can share both the event ID and key suffix.
        await self._upload_markdown(
            ("im", "+messages-send", "--as", "bot", "--chat-id", chat_id),
            filename, text, _idempotency_key(chat_id, request_id, f"file:{key_suffix}"),
        )

    async def _upload_markdown(self, target: tuple[str, ...], filename: str, text: str, key: str) -> None:
        if not isinstance(filename, str) or not re.fullmatch(r"\w[\w -]*\.md", filename):
            raise FeishuError("无效的 Markdown 文件名。")
        if not isinstance(text, str) or not text.strip():
            raise FeishuError("无法发送空白文件。")
        try:
            content = text.encode("utf-8")
            if len(content) > _MAX_FILE_BYTES:
                raise FeishuError("飞书文件超过 30 MB，请缩短内容后重试。")
            # lark-cli only accepts cwd-relative paths. Change cwd for this child alone.
            with tempfile.TemporaryDirectory(prefix="feishu-codex-") as directory:
                path = os.path.join(directory, filename)
                with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
                    stream.write(content)
                await self._request(
                    *target, "--file", f"./{filename}", "--idempotency-key", key, "--format", "json",
                    operation="飞书文件发送", cwd=directory, timeout=_UPLOAD_TIMEOUT,
                )
        except (OSError, UnicodeError):
            raise FeishuError("无法处理飞书临时文件。") from None

    async def send_card(
        self, chat_id: str, card: dict[str, Any], *, request_id: str, key_suffix: str = "card",
    ) -> str:
        if not isinstance(request_id, str) or not _EVENT_ID.fullmatch(request_id):
            raise FeishuError("无效的飞书卡片请求 ID。")
        response = await self._send_message(
            chat_id, request_id, key_suffix, ("--msg-type", "interactive", "--content", "-"),
            _card_payload(card), from_card=True,
        )
        data = response.get("data")
        if not isinstance(data, dict) or not _valid_id(data.get("message_id"), "om_"):
            raise FeishuError("飞书未返回有效的卡片消息 ID。")
        if data.get("chat_id", chat_id) != chat_id:
            raise FeishuError("飞书返回的卡片会话 ID 与目标不一致。")
        return data["message_id"]

    async def patch_card(self, message_id: str, card: dict[str, Any]) -> None:
        if not _valid_id(message_id, "om_"):
            raise FeishuError("无效的飞书卡片消息 ID。")
        body = json.dumps({"content": _card_payload(card).decode()}, ensure_ascii=False).encode()
        await self._request(
            "im", "messages", "patch", "--as", "bot", "--message-id", message_id, "--data", "-",
            "--format", "json", operation="飞书卡片更新", stdin=body,
        )

    async def _send_message(
        self, chat_id: str, request_id: str, key_suffix: str, content_args: tuple[str, ...], content: bytes,
        *, from_card: bool = False,
    ) -> dict[str, Any]:
        if not _valid_id(chat_id, "oc_"):
            raise FeishuError("无法发送到无效的飞书会话 ID。")
        if not from_card and not _valid_id(request_id, "om_"):
            raise FeishuError("无效的飞书请求消息 ID。")
        return await self._request(
            "im", "+messages-send", "--as", "bot", "--chat-id", chat_id,
            *content_args, "--idempotency-key", _idempotency_key(chat_id, request_id, key_suffix),
            "--format", "json",
            operation="飞书消息发送", stdin=content,
        )

    async def doctor(self) -> None:
        await self._check_event(_EVENT_KEY)

    async def doctor_cards(self) -> None:
        await self._check_event(_CARD_KEY)

    async def retry_cards(self) -> bool:
        """Allow a newly published callback to take effect on the next /list."""
        now = asyncio.get_running_loop().time()
        if not self.cards_pending or now < self._retry_after:
            return False
        self._retry_after = now + 30
        try:
            await self.doctor_cards()
        except FeishuError:
            return False
        self.cards_enabled = True
        self.cards_pending = False
        self._cards_ready.set()
        _LOG.info("卡片回调预检已通过，开始监听。")
        return True

    async def _check_event(self, key: str) -> None:
        payload = await self._request("event", "consume", key, "--as", "bot", "--dry-run", operation="飞书接收事件预检")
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
        raise FeishuError(f"飞书事件 {key} 暂未就绪，请检查机器人配置和事件订阅。{detail}")
