"""Project App Server events onto a small, user-visible progress snapshot."""

from __future__ import annotations

import logging
import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any


@dataclass(frozen=True)
class Progress:
    thread_id: str
    turn_id: str | None
    status: str
    plan: tuple[tuple[str, str], ...] = ()
    commentary: str = ""
    activity: str = ""
    started_at: float | None = None
    updated_at: float | None = None


ProgressCallback = Callable[[Progress], None]
_ACTIVITIES = {
    "fileChange": "正在修改文件",
    "mcpToolCall": "正在调用工具",
    "dynamicToolCall": "正在调用工具",
    "webSearch": "正在搜索网页",
    "imageView": "正在查看图片",
    "imageGeneration": "正在生成图片",
}
_ACTIONS = {"read": "正在读取文件", "listFiles": "正在查看目录", "search": "正在搜索文件"}
_TEST_COMMAND = re.compile(
    r"^(?:pytest|python(?:3(?:\.\d+)?)? -m (?:unittest|pytest)|npm test|cargo test|go test)(?:\s|$)"
)


def _activity(item: dict[str, Any]) -> str:
    # Use an allowlist of labels. Do not forward commands, paths, arguments,
    # reasoning, tool output, or the names of unfamiliar item types.
    kind = item.get("type")
    if kind != "commandExecution":
        return _ACTIVITIES.get(kind, "") if isinstance(kind, str) else ""
    actions = item.get("commandActions")
    if isinstance(actions, list) and len(actions) == 1 and isinstance(actions[0], dict):
        action = actions[0].get("type")
        if isinstance(action, str) and action in _ACTIONS:
            return _ACTIONS[action]
    command = item.get("command")
    if isinstance(command, str):
        # App Server often reports an outer shell invocation. Only inspect
        # the single wrapped command, without evaluating its contents.
        if len(command) < 4096 and re.match(r"^(?:/\S*/)?(?:ba|z)?sh -l?c ", command):
            try:
                args = shlex.split(command)
            except ValueError:
                args = []
            if len(args) == 3:
                command = args[2]
        if _TEST_COMMAND.match(command):
            return "正在运行测试"
        if command.startswith("git "):
            return "正在执行 Git 操作"
    return "正在执行命令"


def _commentary(item: dict[str, Any]) -> str:
    text = item.get("text")
    if item.get("type") == "agentMessage" and item.get("phase") == "commentary" and isinstance(text, str):
        return text.strip()
    return ""


def _plan(entries: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(entries, list):
        return ()
    return tuple(
        (entry["step"].strip(), entry["status"])
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("step"), str) and entry["step"].strip()
        and entry.get("status") in ("pending", "inProgress", "completed")
    )


def _timestamp(value: Any, *, milliseconds: bool = False) -> float | None:
    # Exclude booleans, non-finite values, and dates beyond year 9999.
    scale = 1000 if milliseconds else 1
    return value / scale if type(value) in (int, float) and 0 < value < 253402300800 * scale else None


def thread_status(status: Any) -> str:
    if not isinstance(status, dict):
        return "unknown"
    kind = status.get("type")
    if kind == "active":
        flags = status.get("activeFlags")
        for flag in ("waitingOnApproval", "waitingOnUserInput"):
            if isinstance(flags, list) and flag in flags:
                return flag
    return kind if kind in ("active", "idle", "notLoaded") else "unknown"


def external_progress(
    thread_id: str, state: str, turn: dict[str, Any], items: list[dict[str, Any]],
) -> Progress:
    """Use only visible items of the identified active turn, oldest first."""
    activity = commentary = ""
    updated_at = None
    for item in items:
        note = _commentary(item)
        action = _activity(item) if item.get("status") == "inProgress" else ""
        if note or action:
            commentary = note or commentary
            activity = action or activity
            stamp = item.get("completedAtMs") or item.get("startedAtMs")
            updated_at = _timestamp(stamp, milliseconds=True) or updated_at
    return Progress(
        thread_id, turn["id"], state, plan=_plan(turn.get("plan")),
        commentary=commentary, activity=activity, started_at=_timestamp(turn.get("startedAt")), updated_at=updated_at,
    )


class TurnProgress:
    """One tracker per locally started turn. Callbacks must only enqueue work."""

    def __init__(self, thread_id: str, turn: dict[str, Any], callback: ProgressCallback | None):
        self._callback = callback
        self._running: dict[str, str] = {}
        now = time.time()
        self.snapshot = Progress(
            thread_id, turn["id"], "active", started_at=_timestamp(turn.get("startedAt")) or now, updated_at=now,
        )
        self._notify()

    def _notify(self) -> None:
        if self._callback is not None:
            try:
                self._callback(self.snapshot)
            except Exception:
                # A failure in the presentation layer must not kill the RPC reader.
                logging.getLogger(__name__).warning("Codex progress callback failed.")

    def _update(self, **changes: Any) -> None:
        next_snapshot = replace(self.snapshot, **changes)
        if next_snapshot != self.snapshot:
            self.snapshot = replace(next_snapshot, updated_at=time.time())
            self._notify()

    def record(self, method: str, params: dict[str, Any]) -> None:
        if method == "turn/plan/updated":
            self._update(plan=_plan(params.get("plan")))
        elif method == "thread/status/changed":
            status = thread_status(params.get("status"))
            # Only turn/completed can establish the final result.
            if status in ("active", "waitingOnApproval", "waitingOnUserInput"):
                self._update(status=status)
        elif method == "turn/started":
            turn = params.get("turn")
            if isinstance(turn, dict) and (started_at := _timestamp(turn.get("startedAt"))):
                self._update(started_at=started_at)
        elif method in ("item/started", "item/completed"):
            item = params.get("item")
            if not isinstance(item, dict):
                return
            key = item.get("id")
            if isinstance(key, str) and key:
                if method == "item/started":
                    if label := _activity(item):
                        self._running[key] = label
                else:
                    self._running.pop(key, None)
            note = _commentary(item) if method == "item/completed" else ""
            self._update(activity=next(reversed(self._running.values()), ""), commentary=note or self.snapshot.commentary)

    def finish(self, status: str) -> None:
        if status not in ("completed", "failed", "interrupted"):
            status = "unknown"
        self._update(status=status, activity="")
