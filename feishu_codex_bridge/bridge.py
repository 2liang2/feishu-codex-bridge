"""Route private Feishu commands to existing Codex conversations."""

import asyncio
import logging
import re
import string
from collections.abc import Iterable, Iterator
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime, tzinfo

from .codex import CodexClient, CodexError, ThreadPage, ThreadSummary
from .config import Settings
from .feishu import FeishuClient, FeishuError, Message
from .state import State

LOG = logging.getLogger(__name__)
MAX_REPLY_CHARS = 4000
MAX_PAGE = 100

_MARKDOWN_PUNCTUATION = re.compile(f"[{re.escape(string.punctuation)}]")
_PERMISSION_LABELS = {
    "dangerFullAccess": "完全访问",
    "danger-full-access": "完全访问",
    ":danger-full-access": "完全访问",
    "workspaceWrite": "工作区可写",
    "workspace-write": "工作区可写",
    ":workspace": "工作区可写",
    "readOnly": "只读",
    "read-only": "只读",
    ":read-only": "只读",
    "externalSandbox": "外部沙盒",
    "external-sandbox": "外部沙盒",
    "managed": "自定义沙盒",
}
_HELP_ROWS = (
    ("/list [页码]", "查看运行状态、模型、思考强度和权限", "/list 2"),
    ("/history 序号 [页码]", "查看原会话对话", "/history 2 1"),
    ("/summary 序号", "概括最近对话的主要内容", "/summary 2"),
    ("/send 序号 消息", "沿用会话设置续聊或补充当前轮次", "/send 2 先检查测试"),
    ("/new 消息", "以完全访问权限创建会话并发送消息", "/new 帮我检查测试"),
    ("/stop 序号", "停止当前轮次", "/stop 2"),
    ("/help", "查看帮助", "/help"),
)


class UsageError(ValueError):
    pass


def session_title(thread: ThreadSummary) -> str:
    return _single_line(thread.title, 70) or "未命名会话"


def session_status(thread: ThreadSummary) -> str:
    if thread.status == "active":
        if "waitingOnApproval" in thread.active_flags:
            return "等待审批"
        if "waitingOnUserInput" in thread.active_flags:
            return "等待输入"
        return "运行中"
    return {"idle": "空闲", "notLoaded": "未加载", "systemError": "异常"}.get(thread.status, "状态未知")


def _thread_details(thread: ThreadSummary, zone: tzinfo | None) -> tuple[str, str]:
    project = _single_line(thread.project, 36) or "未知项目"
    updated = ""
    if thread.updated_at > 0:
        updated = datetime.fromtimestamp(thread.updated_at, tz=zone).strftime("%m-%d %H:%M")
    return project, updated


def render_threads(result: ThreadPage, page: int, zone: tzinfo | None) -> str:
    lines = [f"Codex 会话 · 第 {page} 页"]
    for number, thread in enumerate(result.threads, 1):
        project, updated = _thread_details(thread, zone)
        details = " · ".join(filter(None, (project, updated)))
        lines.append(f"{number}. [{session_status(thread)}] {session_title(thread)} · {details}")
    if not result.threads:
        lines.append("这一页没有会话。")
    if result.has_more and page < MAX_PAGE:
        lines.append(f"\n下一页 /list {page + 1}")
    if result.threads:
        lines.append("\n可发送 /history 1、/summary 1、/send 1 消息或 /stop 1。")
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
        permission = _PERMISSION_LABELS.get(thread.permission_mode, thread.permission_mode) or "—"
        if thread.approval_policy:
            permission += f" · {thread.approval_policy}"
        rows.append((
            str(number), session_status(thread), _markdown_cell(session_title(thread)),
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
        sections.append("可发送 `/history 1`、`/summary 1`、`/send 1 消息` 或 `/stop 1`。")
    return "\n\n".join(sections)


def _single_line(value: str, limit: int) -> str:
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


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


@dataclass(frozen=True)
class Job:
    message: Message
    thread_id: str | None
    title: str
    prompt: str | None = None


@dataclass
class _SendingTurn:
    started: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)


class Bridge:
    def __init__(self, settings: Settings, state: State, feishu: FeishuClient, codex: CodexClient) -> None:
        self.settings = settings
        self.state = state
        self.feishu = feishu
        self.codex = codex
        self._jobs: set[asyncio.Task[None]] = set()
        self._sending: dict[str, _SendingTurn] = {}

    async def run(self) -> None:
        try:
            await self._listen()
        finally:
            pending = tuple(self._jobs)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _listen(self) -> None:
        async with aclosing(self.feishu.events()) as messages:
            async for message in messages:
                await self.accept(message)

    async def accept(self, message: Message) -> None:
        if message.sender_id != self.settings.owner_open_id:
            return
        if self.settings.chat_id is not None and message.chat_id != self.settings.chat_id:
            return
        if not self.state.claim(message.message_id):
            return

        try:
            await self._dispatch(message)
        except (UsageError, CodexError) as error:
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
        if command == "/list":
            page = _positive_int(rest.strip(), "页码", MAX_PAGE) if rest else 1
            await self._publish_list(message, page)
            return
        if command == "/new":
            if not (prompt := rest.strip()):
                raise UsageError("新建命令用法为 /new 消息。")
            self._start_job(Job(message, None, "新会话", prompt))
            return
        if command not in {"/history", "/summary", "/send", "/stop"}:
            raise UsageError("请输入 /help 查看可用命令。")

        args = rest.split(maxsplit=1)
        if not args:
            raise UsageError(f"请先用 /list 查看序号，再发送 {command} 2。发送任务需要附上消息内容。")
        number = _positive_int(args[0], "序号", self.settings.page_size)
        tail = args[1].strip() if len(args) > 1 else ""
        target = self.state.target(message.sender_id, message.chat_id, number)
        if target is None:
            raise UsageError("最新列表里没有这个序号，请先发 /list 再试。")
        thread_id, title = target

        if command == "/stop":
            if tail:
                raise UsageError("停止命令用法为 /stop 序号。")
            stopped = await self.codex.stop_if_running(thread_id)
            status = "已发送停止当前轮次的请求。" if stopped else "当前没有正在运行的轮次。"
            await self._send(message, f"{title} · {status}")
            return

        if command == "/history":
            page = _positive_int(tail, "页码", MAX_PAGE) if tail else 1
            history = await self.codex.history(thread_id, page, self.settings.history_page_size)
            text = f"{title} · 历史第 {page} 页\n\n{history.text or '这一页没有可显示的对话。'}"
            if history.has_more and page < MAX_PAGE:
                text += f"\n\n下一页 /history {number} {page + 1}（请确认列表尚未刷新）"
            await self._send_long(message, text)
            return

        if command == "/summary" and tail:
            raise UsageError("摘要命令用法为 /summary 序号。")
        if command == "/send" and not tail:
            raise UsageError("发送命令用法为 /send 序号 消息。")
        self._start_job(Job(message, thread_id, title, tail if command == "/send" else None))

    def _start_job(self, job: Job) -> None:
        task = asyncio.create_task(self._run_job(job))
        self._jobs.add(task)
        task.add_done_callback(self._job_done)

    def _job_done(self, task: asyncio.Task[None]) -> None:
        self._jobs.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            LOG.error("A Feishu job failed unexpectedly.", exc_info=error)

    async def _publish_list(self, message: Message, page: int) -> None:
        result = await self.codex.list_threads(page, self.settings.page_size)
        markdown = render_thread_table(result, page, self.settings.timezone)
        entries = [(thread.thread_id, session_title(thread)) for thread in result.threads]

        # If delivery is uncertain, require a new list before routing numbered commands.
        self.state.invalidate_list(message.sender_id, message.chat_id)
        await self.feishu.send_post(
            message.chat_id, f"Codex 会话 · 第 {page} 页", markdown, request_id=message.message_id,
        )
        self.state.save_list(message.sender_id, message.chat_id, entries)

    async def _run_job(self, job: Job) -> None:
        try:
            if job.thread_id is None:
                assert job.prompt is not None
                await self._send(job.message, "已收到，正在创建新会话。", key_suffix="accepted")
                result = await self.codex.create(self.settings.new_thread_cwd, job.prompt)
                label = "Codex 回复"
                result += "\n\n发送 /list 即可查看会话序号。"
            elif job.prompt is None:
                await self._send(job.message, f"已收到，正在为「{job.title}」生成摘要。", key_suffix="accepted")
                result = await self.codex.summarize(job.thread_id, self.settings.summary_turns)
                label = "会话摘要"
            else:
                result = await self._continue_thread(job)
                if result is None:
                    return
                label = "Codex 回复"
            await self._send_long(job.message, f"{job.title} · {label}\n\n{result}", quote_original=True)
        except CodexError as error:
            await self._report_error(job.message, error, job.title)
        except FeishuError:
            LOG.warning("The Feishu task result could not be delivered.")

    async def _continue_thread(self, job: Job) -> str | None:
        thread_id, prompt = job.thread_id, job.prompt
        assert thread_id is not None and prompt is not None
        while True:
            previous = self._sending.get(thread_id)
            if previous is not None:
                await previous.started.wait()
            if await self._steer(job, thread_id, prompt):
                return None
            if previous is not None:
                # Let the original send finish unsubscribing before another resume.
                await previous.finished.wait()
                continue
            if thread_id not in self._sending:
                turn = self._sending[thread_id] = _SendingTurn()
                break

        try:
            await self._send(job.message, f"已收到，正在续聊「{job.title}」。", key_suffix="accepted")
            if await self._steer(job, thread_id, prompt):
                return None
            return await self.codex.send(thread_id, prompt, started=turn.started)
        finally:
            del self._sending[thread_id]
            turn.started.set()
            turn.finished.set()

    async def _steer(self, job: Job, thread_id: str, prompt: str) -> bool:
        if not await self.codex.steer_if_running(thread_id, prompt):
            return False
        await self._confirm_steer(job.message, job.title)
        return True

    async def _send(
        self, message: Message, text: str, *, key_suffix: str = "reply", quote_original: bool = False,
    ) -> None:
        if quote_original:
            await self.feishu.reply(message.message_id, text, key_suffix=key_suffix)
        else:
            await self.feishu.send(message.chat_id, text, request_id=message.message_id, key_suffix=key_suffix)

    async def _confirm_steer(self, message: Message, title: str) -> None:
        await self._send(message, f"{title} · 已补充到正在运行的轮次。", key_suffix="steered")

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
