"""Codex Desktop's async question replies travel as a single user text input."""

from __future__ import annotations

import json

from .questions import MAX_QUESTIONS, AnswerError, Question


_START = "<send_user_message_question_reply>"
_END = "</send_user_message_question_reply>"
_TOOL = "request_user_input_async"
_MAX_BYTES = 512  # UTF-8 limit for question identities and titles in Codex's AnsweredQuestion.


def encode_reply(item_id: str, questions: tuple[Question, ...], answers: dict[str, str]) -> str:
    """Build one reply in original question order, using Desktop's JSON.stringify IDs."""
    if not isinstance(item_id, str) or not item_id.strip() or not 1 <= len(questions) <= MAX_QUESTIONS:
        raise AnswerError("问题标识无效，请在原会话中回答。")
    if len(questions) != len(answers):
        raise AnswerError("回答与原问题不符，请重新打开问题。")
    replies = []
    for index, question in enumerate(questions):
        answer = answers.get(question.id)
        if question.id != str(index) or not isinstance(answer, str) or not answer.strip():
            raise AnswerError("回答与原问题不符，请重新打开问题。")
        key = json.dumps([_TOOL, item_id, index], ensure_ascii=False, separators=(",", ":"))
        if len(key.encode()) > _MAX_BYTES:
            raise AnswerError("问题标识过长，请在原会话中回答。")
        title = question.question.encode()[:_MAX_BYTES].decode(errors="ignore")
        replies.append({
            "questionItemId": key,
            "question": title.replace("\n", " ").replace("\r", " "),
            "answer": answer,
        })
    # Keep embedded closing tags in titles and answers inside the JSON payload.
    body = json.dumps(replies, ensure_ascii=False, separators=(",", ":"))
    body = body.replace("<", r"\u003c").replace(">", r"\u003e")
    return f"{_START}\n{body}\n{_END}"


def _source_id(key: str) -> str | None:
    if not key.strip() or len(key.encode()) > _MAX_BYTES:
        return None
    if not key.lstrip().startswith("["):
        # Older replies can refer to the entire message by its original item ID.
        return key
    identity = json.loads(key)
    if not isinstance(identity, list) or len(identity) != 3:
        return None
    tool, item_id, index = identity
    if (tool == _TOOL and isinstance(item_id, str) and item_id.strip()
            and type(index) is int and 0 <= index < MAX_QUESTIONS):
        return item_id
    return None


def replied_items(item: dict) -> set[str]:
    """Identify already answered cards, ignoring quoted envelopes and mixed messages."""
    content = item.get("content")
    if item.get("type") != "userMessage" or not isinstance(content, list):
        return set()
    parts = [p for p in content if not isinstance(p, dict) or p.get("type") not in ("skill", "mention")]
    if len(parts) != 1 or not isinstance(parts[0], dict) or parts[0].get("type") != "text":
        return set()
    text = parts[0].get("text")
    if not isinstance(text, str):
        return set()
    text = text.strip()
    if text.startswith("# Context from my IDE setup:\n"):
        text = text.rpartition("\n## My request for Codex:\n")[2].strip()
    if not text.startswith(_START) or not text.endswith(_END):
        return set()
    try:
        replies = json.loads(text[len(_START):-len(_END)])
        if isinstance(replies, dict):
            replies = [replies]
        if not isinstance(replies, list):
            return set()
        items = set()
        for reply in replies:
            fields = ("questionItemId", "question", "answer")
            if not isinstance(reply, dict) or not all(isinstance(reply.get(k), str) for k in fields):
                return set()
            item_id = _source_id(reply["questionItemId"])
            if item_id is None:
                return set()
            items.add(item_id)
        return items
    except (ValueError, RecursionError):
        return set()
