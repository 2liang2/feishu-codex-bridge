"""Validate Codex questions and map Feishu form fields back to the original options."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

MAX_QUESTIONS = 10


class AnswerError(ValueError):
    """An invalid or stale reply, safe to explain to the user."""


@dataclass(frozen=True)
class Choice:
    label: str
    description: str = ""


@dataclass(frozen=True)
class Question:
    id: str
    header: str
    question: str
    options: tuple[Choice, ...] = ()
    allow_other: bool = False


def parse_questions(items: Any, *, asynchronous: bool = False) -> tuple[Question, ...]:
    """Reject the entire set if any part is unsafe or can't be faithfully represented."""
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_QUESTIONS:
        return ()
    questions = []
    seen = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict) or item.get("isSecret", False) is not False:
            return ()
        key = str(index) if asynchronous else item.get("id")
        title = item.get("title" if asynchronous else "question")
        header = item.get("header", "")
        if not (isinstance(key, str) and key.strip() and key not in seen and isinstance(header, str)
                and isinstance(title, str) and title.strip()):
            return ()
        if key.startswith(("mcp_tool_call_approval_", "codex-mcp-conversation-grant-", "skill_mcp_dependency_install")):
            return ()
        seen.add(key)
        options = item.get("options")
        if options is None:
            options = []
        if not isinstance(options, list) or len(options) > 20:
            return ()
        choices = []
        for option in options:
            if asynchronous and isinstance(option, str):
                option = {"label": option}
            if not isinstance(option, dict):
                return ()
            label, description = option.get("label"), option.get("description", "")
            if not isinstance(label, str) or not label.strip() or not isinstance(description, str):
                return ()
            choices.append(Choice(label, description))
        # Connectors can use requestUserInput for an action approval.
        labels = {choice.label.strip().casefold() for choice in choices}
        if {"accept", "decline"} <= labels or len({choice.label.strip() for choice in choices}) != len(choices):
            return ()
        questions.append(Question(key, header, title, tuple(choices), asynchronous or item.get("isOther") is True))
    return tuple(questions)


def answers_from_form(questions: tuple[Question, ...], fields: dict[str, str]) -> dict[str, str]:
    remaining = fields.copy()
    answers = {}
    for index, item in enumerate(questions):
        choice = remaining.pop(f"choice_{index}", "")
        text = remaining.pop(f"text_{index}", "").strip()
        options = {str(i): opt.label for i, opt in enumerate(item.options)}
        if choice and choice not in options:
            raise AnswerError(f"第 {index + 1} 题的选项无效，请重新选择。")
        if text and item.options and not item.allow_other:
            raise AnswerError(f"第 {index + 1} 题只能选择给出的选项。")
        if len(text) > 1000 or "\x00" in text:
            raise AnswerError(f"第 {index + 1} 题请填写 1000 字以内的有效文本。")
        if not choice and not text:
            raise AnswerError(f"请先回答第 {index + 1} 题。")
        answers[item.id] = text or options[choice]
    if remaining:
        raise AnswerError("题目与表单不符，请重新打开问题。")
    return answers


@dataclass(eq=False)
class QuestionRequest:
    """A one-shot response on the connection that delivered the question."""

    thread_id: str
    turn_id: str
    questions: tuple[Question, ...]
    respond: Callable[[dict[str, str]], Awaitable[None]] = field(repr=False)
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    outcome: str = "问题已失效或已在其他端处理。"
    _submitting: bool = False

    @property
    def active(self) -> bool:
        return not self._submitting and not self.closed.is_set()

    def expire(self) -> None:
        if self.active:
            self.closed.set()

    async def submit(self, fields: dict[str, str] | None) -> None:
        if not self.active:
            raise AnswerError("问题已处理或已失效，请刷新 /list。")
        answers = answers_from_form(self.questions, fields) if fields is not None else {}
        self._submitting = True
        try:
            await self.respond(answers)
        except BaseException:
            self.outcome = "未能确认提交结果，请查看原会话。"
            raise
        else:
            self.outcome = "已提交回答。" if answers else "已取消回答。"
        finally:
            self.closed.set()


QuestionCallback = Callable[[QuestionRequest], None]


def answer_instructions(title: str, questions: tuple[Question, ...], token: str) -> str:
    parts = [f"Codex 等你回答 · {title}"]
    for i, item in enumerate(questions, 1):
        parts.append(f"第 {i} 题 · {item.question}")
        for j, choice in enumerate(item.options, 1):
            parts.append(f"{j}. {choice.label}" + (f" · {choice.description}" if choice.description else ""))
        if item.options and item.allow_other:
            parts.append("也可直接填写其他答案。")
    parts.extend((f"发送 /answer {token} 答案", "选项填序号，多题按顺序每行一题。", f"取消回答请发 /answer {token} /cancel"))
    return "\n".join(parts)


def text_fields(questions: tuple[Question, ...], text: str) -> dict[str, str]:
    lines = text.splitlines() if len(questions) > 1 else [text]
    if len(lines) != len(questions):
        raise AnswerError(f"请按顺序回答全部 {len(questions)} 题，每题一行。")
    fields = {}
    for i, (question, line) in enumerate(zip(questions, lines)):
        value = line.strip()
        if question.options and value.isdecimal():
            if value not in {str(k + 1) for k in range(len(question.options))}:
                raise AnswerError(f"第 {i + 1} 题的选项序号无效。")
            fields[f"choice_{i}"] = str(int(value) - 1)
        else:
            fields[f"text_{i}"] = value
    return fields
