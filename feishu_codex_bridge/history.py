"""Keep public dialogue boundaries intact through chat previews and Markdown export."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class HistoryMessage:
    role: str
    text: str
    progress: bool = False


HistoryTurn = tuple[HistoryMessage, ...]


@dataclass(frozen=True)
class HistoryPage:
    text: str
    has_more: bool
    turns: tuple[HistoryTurn, ...] = ()
    notice: str = ""

    @classmethod
    def from_turns(cls, turns: Iterable[HistoryTurn], has_more: bool, notice: str = "") -> HistoryPage:
        ordered = tuple(turn for turn in turns if turn)
        # Keep the full dialogue for summaries and the length check.
        lines = [f"{msg.role}：{msg.text}" for turn in ordered for msg in turn]
        if notice:
            lines.append(notice)
        return cls("\n\n".join(lines), has_more, ordered, notice)

    def preview(self) -> str:
        if not self.turns:
            return self.text
        lines = []
        for turn in self.turns:
            progress = None
            for msg in turn:
                if msg.progress:
                    progress = msg.text
                else:
                    lines.append(f"{msg.role}：{msg.text}")
                    if msg.role == "Codex":
                        progress = None
            if progress:
                lines.append(f"最近进展：{progress}")
        if self.notice:
            lines.append(self.notice)
        return "\n\n".join(lines)

    def markdown(self, title: str, page: int, next_command: str = "") -> str:
        parts = [f"# 会话历史 · 第 {page} 页", title]
        notes = []
        for number, turn in enumerate(self.turns, 1):
            parts.append(f"## 对话 {number}")
            updates = []
            for msg in turn:
                if msg.progress:
                    updates.append(msg.text)
                else:
                    parts.extend((f"### {msg.role}", msg.text))
            if updates:
                notes.extend((f"### 对话 {number}", *updates))
                if all(msg.progress for msg in turn):
                    parts.append("本轮仅有进度说明，见文末。")
        if not self.turns:
            parts.append(self.text)
        elif self.notice:
            parts.append(self.notice)
        if notes:
            parts.extend(("---", "## 过程说明", *notes))
        if next_command:
            parts.append(f"查看更早的对话可发送 `{next_command}`（请先确认会话序号未变化）。")
        return "\n\n".join(parts) + "\n"
