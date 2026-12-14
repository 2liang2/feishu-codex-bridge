"""Route private Feishu commands to existing Codex conversations."""

import asyncio
import hashlib
import logging
import re
import secrets
import string
from collections.abc import Coroutine, Iterable, Iterator
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from datetime import datetime, tzinfo
from typing import Literal

from . import cards
from .card_ui import CardUI, LiveCard
from .codex import CodexClient, CodexError, ThreadPage, ThreadSummary
from .config import Settings
from .feishu import CardAction, FeishuClient, FeishuError, Message, card_fits, markdown_fits
from .model_ui import ModelUI
from .models import NewSettings
from .presentation import (
    MAX_PAGE, list_title, permission_label, session_status, session_title, single_line as _single_line,
    thread_details as _thread_details,
)
from .questions import AnswerError, QuestionRequest, answer_instructions, text_fields
from .state import CardBinding, State, Target

LOG = logging.getLogger(__name__)
MAX_REPLY_CHARS = 4000

_MARKDOWN_PUNCTUATION = re.compile(f"[{re.escape(string.punctuation)}]")
_HELP_ROWS = (
    ("/list [页码]", "查看运行状态、模型、思考强度和权限", "/list 2"),
    ("/status 序号", "查看本轮计划和最新进展，不调用模型", "/status 2"),
    ("/answer 序号", "打开待回答的问题，按卡片或文字提示提交", "/answer 2"),
    ("/history 序号 [页码]", "查看对话，长页自动发送 Markdown 文件", "/history 2 1"),
    ("/summary 序号", "用 Markdown 概括最近的对话", "/summary 2"),
    ("/side 序号 问题", "只读侧聊，单独调用模型回答，不打断原任务", "/side 2 这个方案有什么风险？"),
    ("/send 序号 消息", "空闲时续聊，运行中插话", "/send 2 先检查测试"),
    ("/model", "设置新会话的模型、思考强度和权限", "/model"),
    ("/new 消息", "按 /model 设置创建会话并发送消息", "/new 帮我检查测试"),
    ("/stop 序号", "取消待启动的续聊并停止当前轮次", "/stop 2"),
    ("/help", "查看帮助", "/help"),
)


class UsageError(ValueError):
    pass


def _destination_page(card: CardBinding, action: str) -> int:
    if action == "refresh":
        return card.page
    if action == "next" and card.has_more and card.page < MAX_PAGE:
        return card.page + 1
    if action == "prev" and card.page > 1:
        return card.page - 1
    raise UsageError("页码无效，请重新查看列表。")


def render_threads(result: ThreadPage, page: int, zone: tzinfo | None) -> str:
    lines = [f"Codex 会话 · 第 {page} 页"]
    for number, thread in enumerate(result.threads, 1):
        project, updated = _thread_details(thread, zone)
        details = " · ".join(filter(None, (project, updated)))
        lines.append(f"{number}. [{session_status(thread)}] {list_title(thread)} · {details}")
    if not result.threads:
        lines.append("这一页没有会话。")
    if result.has_more and page < MAX_PAGE:
        lines.append(f"\n下一页 /list {page + 1}")
    if result.threads:
        lines.append("\n可发送 /status 1、/history 1、/summary 1、/side 1 问题、/send 1 消息或 /stop 1。")
    return "\n".join(lines)


def _markdown_table(headers: tuple[str, ...], rows: Iterable[tuple[str, ...]]) -> str:
    return "\n".join("| " + " | ".join(row) + " |" for row in (headers, ("---",) * len(headers), *rows))


def render_help_table() -> str:
    rows = ((f"`{usage}`", purpose, f"`{example}`") for usage, purpose, example in _HELP_ROWS)
    return _markdown_table(("用法", "说明", "示例"), rows)


def _markdown_cell(text: str) -> str:
    return _MARKDOWN_PUNCTUATION.sub(lambda match: "\\" + match.group(), text)


def render_thread_table(result: ThreadPage, page: int, zone: tzinfo | None) -> str:
    rows = []
    for number, thread in enumerate(result.threads, 1):
        project, updated = _thread_details(thread, zone)
        permission = permission_label(thread)
        rows.append((
            str(number), session_status(thread), _markdown_cell(list_title(thread)),
            _markdown_cell(project), updated or "—",
            _markdown_cell(_single_line(thread.model or "—", 64)),
            _markdown_cell(_single_line(thread.reasoning_effort or "—", 24)),
            _markdown_cell(_single_line(permission, 64)),
        ))
    if rows:
        headers = ("序号", "状态", "会话", "项目", "更新时间", "模型", "思考强度", "权限")
        sections = [_markdown_table(headers, rows)]
    else:
        sections = ["这一页没有会话。"]
    if result.has_more and page < MAX_PAGE:
        sections.append(f"下一页 `/list {page + 1}`")
    if rows:
        sections.append("可发送 `/status 1`、`/history 1`、`/summary 1`、`/side 1 问题`、`/send 1 消息` 或 `/stop 1`。")
    return "\n\n".join(sections)


def _positive_int(value: str, label: str, maximum: int) -> int:
    if len(value) > len(str(maximum)) or not value.isascii() or not value.isdecimal():
        raise UsageError(f"{label}请输入 1 到 {maximum} 之间的整数。")
    number = int(value)
    if not 1 <= number <= maximum:
        raise UsageError(f"{label}请输入 1 到 {maximum} 之间的整数。")
    return number


def _reply_parts(text: str) -> Iterator[str]:
    while len(text) > MAX_REPLY_CHARS:
        end = text.rfind("\n", MAX_REPLY_CHARS // 2, MAX_REPLY_CHARS)
        if end < 0:
            end = MAX_REPLY_CHARS
        yield text[:end]
        text = text[end:].lstrip("\n")
    if text:
        yield text


def _reply_key(message: Message, suffix: str) -> str:
    # Multiple buttons on a single card can each trigger a separate result.
    return f"{message.event_id}:{suffix}" if message.event_id else suffix


@dataclass(frozen=True)
class Job:
    message: Message
    thread_id: str | None
    title: str
    kind: Literal["chat", "summary", "side"]
    prompt: str = ""
    expected_turn_id: str | None = None
    new_settings: NewSettings | None = None
    retry_target: str | None = None


@dataclass(eq=False)
class _Submission:
    # Signal the next sender once this input has been submitted, even if
    # the actual turn is still running. Only resume after unsubscribe.
    cancelled: bool = False
    owns_turn: bool = False
    started: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True)
class _Question:
    request: QuestionRequest
    owner: str
    chat: str
    title: str
    token: str = field(default_factory=lambda: "q" + secrets.token_hex(6))

    def available(self, message: Message) -> bool:
        return self.request.active and self.owner == message.sender_id and self.chat == message.chat_id


class Bridge:
    def __init__(self, settings: Settings, state: State, feishu: FeishuClient, codex: CodexClient) -> None:
        self.settings = settings
        self.state = state
        self.feishu = feishu
        self.codex = codex
        self.models = ModelUI(state, codex, settings.new_thread_cwd)
        self._jobs: set[asyncio.Task[None]] = set()
        self._updating: set[str] = set()
        self._sending: dict[str, list[_Submission]] = {}
        self._questions: dict[str, _Question] = {}
        self._opening: set[str] = set()
        self._history_limit = asyncio.Semaphore(2)
        enabled = settings.cards_enabled and getattr(feishu, "cards_enabled", False)
        self.ui = CardUI(feishu, state, settings.timezone) if enabled else None

    async def run(self) -> None:
        try:
            await self._listen()
        finally:
            pending = tuple(self._jobs)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._sending.clear()

    async def _listen(self) -> None:
        async with aclosing(self.feishu.events()) as messages:
            async for message in messages:
                await self.accept(message)

    async def accept(self, message: Message | CardAction) -> None:
        if isinstance(message, CardAction):
            await self._accept_action(message)
            return
        if message.sender_id != self.settings.owner_open_id:
            return
        if self.settings.chat_id is not None and message.chat_id != self.settings.chat_id:
            return
        if not self.state.claim(message.message_id):
            return

        try:
            await self._dispatch(message)
        except (UsageError, AnswerError, CodexError) as error:
            await self._report_error(message, error)
        except FeishuError:
            LOG.warning("The Feishu reply could not be confirmed.")

    async def _dispatch(self, message: Message) -> None:
        parts = message.text.split(maxsplit=1)
        command = parts[0].lower() if parts else ""
        rest = parts[1] if len(parts) > 1 else ""
        if command == "/help" and not rest:
            await self.feishu.send_post(
                message.chat_id, "飞书 Codex 命令", render_help_table(), request_id=message.message_id,
            )
            return
        if command in ("/list", "/model"):
            if self.ui is None and self.settings.cards_enabled and getattr(self.feishu, "cards_pending", False):
                if await self.feishu.retry_cards():
                    self.ui = CardUI(self.feishu, self.state, self.settings.timezone)
            if command == "/model":
                if rest:
                    raise UsageError("请发送 /model 打开新会话设置。")
                await self.models.open(message, self.ui)
                return
            page = _positive_int(rest.strip(), "页码", MAX_PAGE) if rest else 1
            await self._publish_list(message, page)
            return
        if command == "/new":
            if not (prompt := rest.strip()):
                raise UsageError("新建命令用法为 /new 消息。")
            selected, version = self.state.new_settings(message.sender_id, message.chat_id)
            # A redelivered request must not inherit a later permission grant.
            target_key = f"/new@{version}"
            retry = self.state.take_retry_target(message.message_id)
            if retry is not None and retry != target_key:
                raise UsageError("回执失败后新会话设置已变化，未执行任务。请核对 /model 后重新发送。")
            self._start_job(Job(message, None, "新会话", "chat", prompt, new_settings=selected, retry_target=target_key))
            return
        if command not in {"/status", "/history", "/summary", "/side", "/send", "/stop", "/answer"}:
            raise UsageError("请输入 /help 查看可用命令。")

        args = rest.split(maxsplit=1)
        if command == "/answer" and args and args[0].startswith("q"):
            if len(args) != 2:
                raise UsageError("请在问题代号后填写答案。")
            question = self._get_question(message, args[0])
            fields = None if args[1].strip() == "/cancel" else text_fields(question.questions, args[1])
            self._track(asyncio.create_task(self._submit_answer(message, question, fields)))
            return
        if command == "/side" and len(args) < 2:
            raise UsageError("侧聊用法为 /side 序号 问题。例如 /side 2 这个方案有什么风险？")
        if not args:
            raise UsageError(f"请先用 /list 查看序号，再发送 {command} 2。发送任务需要附上消息内容。")
        number = _positive_int(args[0], "序号", self.settings.page_size)
        tail = args[1].strip() if len(args) > 1 else ""
        target = self.state.target(message.sender_id, message.chat_id, number)
        retry_target = self.state.take_retry_target(message.message_id)
        if retry_target is not None and (target is None or target[0] != retry_target):
            raise UsageError("回执失败后会话序号已变化，本次没有执行。请刷新 /list 后重新发送。")
        if target is None:
            raise UsageError("最新列表里没有这个序号，请先发 /list 再试。")
        thread_id, title = target

        if command == "/answer":
            if tail:
                raise UsageError("请先用 /answer 序号 打开问题，再按提示提交。")
            self._open_question(message, Target(thread_id, title))
            return

        if command == "/status":
            if tail:
                raise UsageError("进度命令用法为 /status 序号。")
            self._start_status(message, Target(thread_id, title))
            return

        if command == "/stop":
            if tail:
                raise UsageError("停止命令用法为 /stop 序号。")
            await self._stop(message, thread_id, title)
            return

        if command == "/history":
            page = _positive_int(tail, "页码", MAX_PAGE) if tail else 1
            self._start_history(message, Target(thread_id, title), page, number)
            return

        if command == "/summary" and tail:
            raise UsageError("摘要命令用法为 /summary 序号。")
        if command == "/send" and not tail:
            raise UsageError("发送命令用法为 /send 序号 消息。")
        if command == "/side":
            self._start_job(Job(message, thread_id, title, "side", tail))
        elif command == "/summary":
            self._start_job(Job(message, thread_id, title, "summary"))
        else:
            self._start_job(Job(message, thread_id, title, "chat", tail))

    def _start_job(self, job: Job) -> None:
        slot = None
        if job.thread_id is not None and job.kind == "chat":
            # Register in receive order, before any task can issue a status RPC.
            slot = _Submission()
            self._sending.setdefault(job.thread_id, []).append(slot)
        self._track(asyncio.create_task(self._run_job(job, slot)))

    def _track(self, task: asyncio.Task[None]) -> None:
        self._jobs.add(task)
        task.add_done_callback(self._job_done)

    def _job_done(self, task: asyncio.Task[None]) -> None:
        self._jobs.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            LOG.error("A Feishu job failed unexpectedly.", exc_info=error)

    async def _accept_action(self, event: CardAction) -> None:
        ui = self.ui
        if ui is None or event.operator_id != self.settings.owner_open_id:
            return
        if self.settings.chat_id is not None and event.chat_id != self.settings.chat_id:
            return
        binding = self.state.card(event.message_id, event.operator_id, event.chat_id)
        if binding is None or not self.state.claim("action:" + event.event_id):
            return
        message = Message(event.message_id, event.chat_id, event.operator_id, "", event.event_id)
        try:
            if binding.revision != event.revision:
                raise UsageError("卡片内容已变化，请使用最新的按钮。")
            await self._act(message, binding, event)
        except (UsageError, AnswerError, CodexError) as error:
            await self._report_error(message, error)
        except FeishuError:
            await self._report_error(message, UsageError("卡片操作未能确认，请用 /list 或 /status 序号 核对。"))

    async def _act(self, message: Message, card: CardBinding, event: CardAction) -> None:
        ui = self.ui
        assert ui is not None
        action = event.action
        if card.kind == "list" and not event.index:
            if action == "new":
                await self.models.open(message, ui, new=True)
            elif action in ("prev", "next", "refresh"):
                # An older card may still operate on its own threads, but it
                # must never silently change numbering in a more recent list.
                if not self.state.is_current_list(message.message_id):
                    raise UsageError("已有更新的列表，请用最新列表翻页或重新发送 /list。")
                await self._publish_list(message, _destination_page(card, action), update=True)
            return

        if card.kind == "list":
            if not 1 <= event.index <= len(card.targets):
                return
            target = card.targets[event.index - 1]
        elif event.index:
            return
        elif card.kind in ("model", "new_model") or (card.kind == "form" and not card.targets):
            selected = await self.models.action(ui, message, card, event)
            if selected is not None:
                self._start_job(Job(message, None, "新会话", "chat", event.prompt.strip(), new_settings=selected))
            return
        elif card.kind == "question":
            if action in {"submit_answer", "cancel_question"}:
                question = self._get_question(message, card.revision)
                fields = event.fields if action == "submit_answer" else None
                self._track(asyncio.create_task(self._submit_answer(message, question, fields)))
            return
        elif card.kind in ("form", "side", "confirm"):
            # Consume even across restarts and double clicks with different event IDs.
            if action == "cancel":
                self.state.forget_card(message.message_id)
                await ui.notice(message, "已取消", "没有执行任何操作。")
            elif card.kind in ("form", "side") and action == "submit":
                if not 0 < len(event.prompt.strip()) <= 1000:
                    raise UsageError("请填写 1000 字以内的内容。")
                if not card.targets:
                    raise UsageError("表单已失效，请重新打开会话列表。")
                self.state.forget_card(message.message_id)
                target = card.targets[0]
                if card.kind == "side":
                    self._start_job(Job(message, target.thread_id, target.title, "side", event.prompt.strip()))
                    return
                self._start_job(Job(
                    message, target.thread_id, target.title, "chat", event.prompt.strip(), target.turn_id,
                ))
            elif card.kind == "confirm" and action == "confirm_stop":
                self.state.forget_card(message.message_id)
                target = card.targets[0]
                if not target.turn_id:
                    raise UsageError("无法确认目标轮次，请刷新进度。")
                try:
                    stopped = await self.codex.stop_if_running(target.thread_id, expected_turn_id=target.turn_id)
                except CodexError as error:
                    await ui.notice(message, target.title, str(error), error=True)
                    return
                detail = "已请求停止该轮次。" if stopped else "该轮次已结束。"
                await ui.notice(message, target.title, detail)
            return
        elif card.kind == "history":
            if action in ("prev", "next", "refresh"):
                page = _destination_page(card, action)
                target = card.targets[0]
                self._start_history(message, target, page, update=True)
            return
        elif card.kind == "progress":
            target = card.targets[0]
            if action == "refresh":
                live = ui.live.get(message.message_id)
                if live:
                    live.refresh()
                else:
                    self._start_status(message, target, update=True)
                return
        else:
            return

        if action == "answer" and target.turn_id:
            self._open_question(message, target)
        elif action == "side":
            form = CardBinding("side", (Target(target.thread_id, target.title),))
            await ui.show(message, form, cards.side_card(target.title, form.revision))
        elif action == "status" and card.kind == "list" and target.active:
            self._start_status(message, target)
        elif action == "history":
            self._start_history(message, target, 1)
        elif action == "summary":
            if not self.state.claim(f"summary:{card.revision}:{event.index}"):
                raise UsageError("此按钮已生成或正在生成摘要，请刷新后重试。")
            self._start_job(Job(message, target.thread_id, target.title, "summary"))
        elif action == "send":
            if target.active and not target.turn_id:
                raise UsageError("无法确认目标轮次，请刷新进度。")
            form = CardBinding("form", (target,))
            view = cards.prompt_card(target.title, form.revision, supplement=bool(target.turn_id))
            await ui.show(message, form, view)
        elif action == "stop":
            if not target.turn_id or await self.codex.active_turn_id(target.thread_id) != target.turn_id:
                raise UsageError("该轮次已变化或无法确认，请刷新进度后重试。")
            confirm = CardBinding("confirm", (target,))
            await ui.show(message, confirm, cards.confirm_stop_card(target.title, confirm.revision))

    def _get_question(self, message: Message, token: str) -> QuestionRequest:
        entry = self._questions.get(token)
        if entry is None or not entry.available(message):
            raise AnswerError("问题已处理或已失效，请刷新 /list。")
        return entry.request

    def _offer_question(self, message: Message, title: str, request: QuestionRequest) -> None:
        entry = _Question(request, message.sender_id, message.chat_id, title)
        self._questions[entry.token] = entry
        self._track(asyncio.create_task(self._present_question(message, entry, initial=True)))

    async def _submit_answer(
        self, message: Message, request: QuestionRequest, fields: dict[str, str] | None,
    ) -> None:
        try:
            await request.submit(fields)
            if not message.event_id:
                await self._send(message, request.outcome)
        except (AnswerError, CodexError) as error:
            await self._report_error(message, error)
        except FeishuError:
            LOG.warning("Could not confirm the text answer. The request will not be retried.")

    async def _present_question(self, message: Message, entry: _Question, *, initial: bool = False) -> None:
        request, token = entry.request, entry.token
        # A turn may ask multiple times, and a list can reopen an existing
        # question. Each delivery needs its own idempotency key.
        delivery = f"{message.event_id or message.message_id}:{token}"
        source = replace(message, event_id=hashlib.sha256(delivery.encode()).hexdigest())
        message_id = None
        try:
            if not request.active:
                return
            if self.ui:
                view = cards.question_card(entry.title, request.questions, token)
                if card_fits(view):
                    try:
                        message_id = await self.ui.show(source, CardBinding("question", revision=token), view)
                    except FeishuError:
                        LOG.warning("Question card unavailable. Sending text.")
            if not message_id and request.active:
                try:
                    await self._send_long(source, answer_instructions(entry.title, request.questions, token))
                except FeishuError:
                    LOG.warning("Question delivery unconfirmed. The owner can reopen it from /list.")
            await request.closed.wait()
            if message_id and self.ui:
                try:
                    await self.ui.notice(replace(message, message_id=message_id), entry.title, request.outcome)
                except FeishuError:
                    LOG.warning("Could not replace an expired question card.")
                else:
                    self.state.forget_card(message_id)
        finally:
            if initial:
                self._questions.pop(token, None)

    def _open_question(self, message: Message, target: Target) -> None:
        pending = [entry for entry in self._questions.values()
                   if entry.request.thread_id == target.thread_id and entry.available(message)
                   and (target.turn_id is None or entry.request.turn_id == target.turn_id)]
        if pending:
            for entry in pending:
                self._track(asyncio.create_task(self._present_question(message, entry)))
        elif target.thread_id not in self._opening:
            self._opening.add(target.thread_id)
            self._track(asyncio.create_task(self._replay_question(message, target)))
        else:
            raise UsageError("正在读取问题，请稍候。")

    async def _replay_question(self, message: Message, target: Target) -> None:
        try:
            turn_id = target.turn_id or await self.codex.active_turn_id(target.thread_id)
            if not turn_id or not self.settings.codex_socket:
                raise UsageError("没有可在飞书回答的问题，请在原客户端查看。")
            await self.codex.replay_question(
                target.thread_id, turn_id, lambda request: self._offer_question(message, target.title, request),
            )
        except (CodexError, UsageError) as error:
            await self._report_error(message, error)
        finally:
            self._opening.discard(target.thread_id)

    def _start_view(self, message: Message, view: Coroutine[None, None, None], *, update: bool) -> None:
        # Two clicks on the same revision can arrive before the first patch.
        # Avoid out-of-order writes to the same card, leaving other cards free.
        if update and message.message_id in self._updating:
            view.close()
            return
        task = asyncio.create_task(view)
        if update:
            self._updating.add(message.message_id)
            task.add_done_callback(lambda _: self._updating.discard(message.message_id))
        self._track(task)

    def _start_status(self, message: Message, target: Target, *, update: bool = False) -> None:
        self._start_view(message, self._status(message, target, update=update), update=update)

    async def _status(self, message: Message, target: Target, *, update: bool) -> None:
        try:
            progress = await self.codex.status(target.thread_id)
            if self.ui:
                try:
                    await self.ui.status(message, target.title, progress, update=update)
                    return
                except FeishuError:
                    LOG.warning("Progress card unavailable. Sending text.")
            await self._send_long(message, cards.progress_text(target.title, progress, self.settings.timezone))
        except CodexError as error:
            await self._report_error(message, error, target.title)
        except FeishuError:
            LOG.warning("The Feishu progress reply could not be delivered.")

    async def _list_target(self, thread: ThreadSummary) -> Target:
        turn_id = None
        if thread.status == "active":
            try:
                turn_id = await self.codex.active_turn_id(thread.thread_id)
            except CodexError:
                pass  # Keep the row but omit stop if the turn is ambiguous.
        return Target(thread.thread_id, session_title(thread), turn_id, thread.status == "active")

    async def _publish_list(self, message: Message, page: int, *, update: bool = False) -> None:
        size = min(self.settings.page_size, 5) if self.ui else self.settings.page_size
        result = await self.codex.list_threads(page, size)
        entries = [(thread.thread_id, session_title(thread)) for thread in result.threads]
        if self.ui:
            targets = await asyncio.gather(*(self._list_target(thread) for thread in result.threads))
            binding = CardBinding("list", tuple(targets), page, result.has_more)
            stoppable = {i for i, target in enumerate(targets, 1) if target.turn_id}
            pending = {(e.request.thread_id, e.request.turn_id) for e in self._questions.values() if e.available(message)}
            answerable = {
                t.thread_id for t, thread in zip(targets, result.threads)
                if t.turn_id and ((t.thread_id, t.turn_id) in pending
                                  or (self.settings.codex_socket and "waitingOnUserInput" in thread.active_flags
                                      and "waitingOnApproval" not in thread.active_flags))
            }
            view = cards.list_card(
                result, page, self.settings.timezone, binding.revision, stoppable=stoppable, answerable=answerable,
            )
            self.state.invalidate_list(message.sender_id, message.chat_id)
            try:
                await self.ui.show(message, binding, view, update=update)
            except FeishuError:
                LOG.warning("List card unavailable. Sending rich text.")
            else:
                self.state.save_list(message.sender_id, message.chat_id, entries)
                return

        # If delivery is uncertain, require a new list before routing numbered commands.
        markdown = render_thread_table(result, page, self.settings.timezone)
        self.state.invalidate_list(message.sender_id, message.chat_id)
        if message.event_id:
            await self._send(message, render_threads(result, page, self.settings.timezone))
        else:
            await self.feishu.send_post(
                message.chat_id, f"Codex 会话 · 第 {page} 页", markdown, request_id=message.message_id,
            )
        self.state.save_list(message.sender_id, message.chat_id, entries)

    def _start_history(
        self, message: Message, target: Target, page: int, number: int = 0, *, update: bool = False,
    ) -> None:
        self._start_view(message, self._history(message, target, number, page, update=update), update=update)

    async def _history(self, message: Message, target: Target, number: int, page: int, *, update: bool) -> None:
        try:
            async with self._history_limit:
                history = await self.codex.history(target.thread_id, page, self.settings.history_page_size)
                more = history.has_more and page < MAX_PAGE
                next_command = f"/history {number} {page + 1}" if number and more else ""
                header = f"{target.title} · 历史第 {page} 页\n\n"
                footer = f"\n\n下一页 {next_command}（请确认列表尚未刷新）" if next_command else ""
                limit = self.settings.history_file_threshold
                budget = limit - len(header) - len(footer)
                body = history.preview() or "这一页没有可显示的对话。"
                binding = CardBinding("history", (target,), page, history.has_more)
                view = cards.history_card(target.title, page, body, history.has_more, binding.revision) if self.ui else None
                as_file = len(history.text) > limit or len(body) > (limit if view else budget)
                if as_file or (view and not card_fits(view)):
                    stamp = datetime.now(self.settings.timezone).strftime("%Y%m%d-%H%M%S")
                    filename = f"会话历史-{stamp}-第{page}页.md"
                    document = history.markdown(_markdown_cell(target.title), page, next_command)
                    try:
                        await self.feishu.send_markdown(
                            message.chat_id, filename, document, request_id=message.event_id or message.message_id,
                        )
                    except FeishuError:
                        LOG.warning("Could not confirm history file delivery. Showing a bounded preview.")
                        warning = "Markdown 文件发送未确认，请重试或检查机器人上传权限。\n\n"
                        preview_limit = min(budget, MAX_REPLY_CHARS - len(header) - len(footer))
                        if len(warning) + len(body) > preview_limit:
                            warning += "以下仅展示本页末尾。\n…\n"
                            body = body[-max(1, preview_limit - len(warning)):]
                        body = warning + body
                        retry = True
                    else:
                        # A single-page export needs no additional message.
                        if not self.ui or (not update and page == 1 and not more):
                            return
                        body = f"本页已发送为 Markdown 文件。\n{filename}"
                        retry = False
                    view = cards.history_card(target.title, page, body, history.has_more, binding.revision, retry=retry)
                if self.ui and view:
                    try:
                        await self.ui.show(message, binding, view, update=update)
                        return
                    except FeishuError:
                        LOG.warning("History card unavailable. Sending text.")
                await self._send_long(message, header + body + footer)
        except CodexError as error:
            await self._report_error(message, error, target.title)
        except FeishuError:
            LOG.warning("The Feishu history reply could not be delivered.")

    async def _stop(self, message: Message, thread_id: str, title: str) -> None:
        cancelled = False
        starting = None
        for slot in self._sending.get(thread_id, ()):
            if slot.started.is_set():
                continue
            if slot.owns_turn:
                starting = slot.started
            else:
                slot.cancelled = cancelled = True

        # A turn/start already in flight may have taken effect. Wait for its
        # identity (or failure), never for completion of an active turn.
        if starting is not None:
            await starting.wait()
        stopped = await self.codex.stop_if_running(thread_id)
        status = "已取消待启动的续聊。" if cancelled else ""
        if stopped:
            status += "已发送停止当前轮次的请求。"
        await self._send(message, f"{title} · {status or '当前没有正在运行的轮次。'}")

    async def _acknowledge(
        self, job: Job, text: str, live: LiveCard | None, slot: _Submission | None = None,
    ) -> bool:
        if slot and slot.cancelled:
            return False
        if job.kind == "side" and job.message.event_id and self.ui:
            try:
                await self.ui.notice(job.message, f"侧聊 · {job.title}", f"{job.prompt}\n\n已收到，回答将引用这张卡片。")
                return True
            except FeishuError:
                LOG.warning("Could not replace side chat form. Falling back to a text receipt.")
        if live:
            try:
                await live.open()
                return slot is None or not slot.cancelled
            except FeishuError:
                LOG.warning("Couldn't open a live card. Falling back to a text receipt.")
        try:
            await self._send(job.message, text, key_suffix="accepted", slot=slot)
        except FeishuError:
            if job.message.event_id:
                # A consumed form must never become actionable again.
                raise CodexError("回执未确认，本次未启动。请重新操作。") from None
            elif slot is None or not slot.cancelled:
                self.state.release_unsubmitted(job.message.message_id, job.retry_target or job.thread_id)
                LOG.warning("Receipt failed before Codex submission. Redelivery is allowed.")
            return False
        return slot is None or not slot.cancelled

    async def _run_job(self, job: Job, slot: _Submission | None) -> None:
        live = LiveCard(self.ui, job.message, job.title) if self.ui and job.kind == "chat" else None
        reason = "本轮已结束。"
        cancelled = False
        try:
            if job.thread_id is None:
                assert job.kind == "chat" and job.prompt
                if job.new_settings and not job.message.event_id:
                    await self.models.validate(job.new_settings)
                if not await self._acknowledge(job, "已收到，正在创建新会话。", live):
                    return
                options = {"on_progress": live.publish} if live else {}
                if job.new_settings is not None:
                    options["settings"] = job.new_settings
                result = await self.codex.create(
                    self.settings.new_thread_cwd, job.prompt,
                    on_question=lambda req: self._offer_question(job.message, f"新会话 · {req.thread_id[-6:]}", req),
                    **options,
                )
                label = "Codex 回复"
            elif job.kind == "side":
                if not await self._acknowledge(job, f"已收到，正在为「{job.title}」单独回答侧聊问题。", None):
                    return
                result = await self.codex.side(job.thread_id, job.prompt)
                label = "侧聊回答"
            elif job.kind == "summary":
                if not await self._acknowledge(job, f"已收到，正在为「{job.title}」生成摘要。", None):
                    return
                result = await self.codex.summarize(job.thread_id, self.settings.summary_turns)
                label = "会话摘要"
            else:
                assert slot is not None
                result = await self._continue_thread(job, slot, live)
                if result is None:
                    reason = "已取消待启动的续聊。" if slot.cancelled else "已向当前轮次插话。"
                    return
                label = "Codex 回复"
            await self._send_result(job, label, result)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except CodexError as error:
            reason = _single_line(str(error), 380)
            await self._report_error(job.message, error, job.title)
        except FeishuError:
            LOG.warning("The Feishu task result could not be delivered.")
        finally:
            if live:
                await live.close(reason, cancel=cancelled)

    async def _continue_thread(self, job: Job, slot: _Submission, live: LiveCard | None) -> str | None:
        thread_id, prompt = job.thread_id, job.prompt
        assert thread_id is not None and prompt is not None
        queue = self._sending[thread_id]
        try:
            index = queue.index(slot)
            if index:
                await queue[index - 1].started.wait()
            if slot.cancelled:
                return None
            if await self._steer(job, slot):
                return None

            # Another sender may have finished its turn but still be
            # unsubscribing, even if intervening steers have already returned.
            active = next((other for other in queue if other.owns_turn), None)
            if active is not None:
                await active.finished.wait()
            if not await self._acknowledge(job, f"已收到，正在续聊「{job.title}」。", live, slot):
                return None
            if await self._steer(job, slot):
                return None
            if slot.cancelled:
                return None
            slot.owns_turn = True
            options = {"on_progress": live.publish} if live else {}
            return await self.codex.send(
                thread_id, prompt, started=slot.started,
                on_question=lambda req: self._offer_question(job.message, job.title, req), **options,
            )
        finally:
            slot.started.set()
            slot.finished.set()
            queue.remove(slot)
            if not queue:
                del self._sending[thread_id]

    async def _send_result(self, job: Job, label: str, result: str) -> None:
        """Choose a representation once, independently of model execution."""
        message = job.message
        limit = (self.settings.summary_file_threshold if job.kind == "summary"
                 else self.settings.reply_file_threshold)
        # Only count the model output, excluding bridge UI such as the /new hint.
        hint = "\n\n发送 /list 即可查看会话序号。" if job.thread_id is None else ""
        heading = f"{_markdown_cell(job.title)} · {label}"
        markdown = f"**{heading}**\n\n{result}{hint}"
        key = _reply_key(message, "part-1")
        try:
            if len(result) > limit or not markdown_fits(markdown):
                stamp = datetime.now(self.settings.timezone).strftime("%Y%m%d-%H%M%S")
                await self.feishu.reply_markdown_file(
                    message.message_id, f"{label}-{stamp}.md", f"# {heading}\n\n{result}{hint}\n", key_suffix=key,
                )
            else:
                await self.feishu.reply_markdown(message.message_id, markdown, key_suffix=key)
        except FeishuError:
            # Reuse the idempotency key for the first part on uncertain delivery.
            LOG.warning("Markdown delivery could not be confirmed. Falling back to quoted text.")
            await self._send_long(message, f"{job.title} · {label}\n\n{result}{hint}", quote_original=True)

    async def _send(
        self, message: Message, text: str, *, key_suffix: str = "reply", quote_original: bool = False,
        slot: _Submission | None = None,
    ) -> None:
        key_suffix = _reply_key(message, key_suffix)
        # Retry only Feishu delivery, keeping the same per-part idempotency key.
        for attempt in range(2):
            if slot is not None and slot.cancelled:
                return
            try:
                if quote_original:
                    await self.feishu.reply(message.message_id, text, key_suffix=key_suffix)
                else:
                    await self.feishu.send(message.chat_id, text, request_id=message.message_id, key_suffix=key_suffix)
                return
            except FeishuError:
                if attempt:
                    raise
                await asyncio.sleep(0.25)

    async def _steer(self, job: Job, slot: _Submission) -> bool:
        assert job.thread_id is not None and job.prompt is not None
        options = {"expected_turn_id": job.expected_turn_id} if job.expected_turn_id else {}
        if not await self.codex.steer_if_running(job.thread_id, job.prompt, **options):
            if job.expected_turn_id:
                raise CodexError("目标轮次已结束，本次插话未提交。")
            return False
        slot.started.set()
        await self._send(job.message, f"{job.title} · 已向当前轮次插话。", key_suffix="steered")
        return True

    async def _send_long(self, message: Message, text: str, *, quote_original: bool = False) -> None:
        for number, part in enumerate(_reply_parts(text), 1):
            await self._send(message, part, key_suffix=f"part-{number}", quote_original=quote_original)

    async def _report_error(self, message: Message, error: Exception, title: str | None = None) -> None:
        detail = _single_line(str(error), 380) or "命令执行失败。"
        text = f"{title} · {detail}" if title else detail
        try:
            await self._send(message, text, key_suffix="error", quote_original=title is not None)
        except FeishuError:
            LOG.warning("The Feishu error reply could not be delivered.")
