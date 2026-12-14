"""Card JSON 2.0 views. User and model text always stays in plain_text."""

from __future__ import annotations

import time
from datetime import datetime, tzinfo
from typing import Any

from .codex import ThreadPage
from .presentation import MAX_PAGE, permission_label, session_status, session_title, single_line, thread_details
from .progress import Progress
from .questions import Question

_Element = dict[str, Any]
_ACTIVE = {"active", "waitingOnApproval", "waitingOnUserInput"}
_READ_ACTIONS = [("history", "历史"), ("summary", "摘要"), ("side", "侧聊")]
_STATUS = {
    "starting": ("启动中", "blue"),
    "active": ("运行中", "blue"),
    "waitingOnApproval": ("等待审批", "orange"),
    "waitingOnUserInput": ("等待输入", "orange"),
    "completed": ("已完成", "green"),
    "failed": ("执行失败", "red"),
    "interrupted": ("已停止", "grey"),
    "idle": ("空闲", "grey"),
    "notLoaded": ("未加载", "grey"),
    "unknown": ("状态未知", "grey"),
}


def _plain(text: str) -> _Element:
    return {"tag": "plain_text", "content": text}


def _text(text: str, *, caption: bool = False) -> _Element:
    content = _plain(text)
    if caption:
        content.update(text_size="notation", text_color="grey")
    return {"tag": "div", "text": content}


def _card(title: str, subtitle: str, elements: list[_Element], color: str = "blue") -> _Element:
    header = {
        "title": _plain(single_line(title, 70)),
        "template": color,
        "icon": {"tag": "standard_icon", "token": "ai-common_colorful"},
    }
    if subtitle:
        header["subtitle"] = _plain(single_line(subtitle, 90))
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "enable_forward": False, "width_mode": "default"},
        "header": header,
        "body": {
            "direction": "vertical", "padding": "12px 12px 20px 12px",
            "vertical_spacing": "12px", "elements": elements,
        },
    }


def _block(*elements: _Element, color: str = "grey") -> _Element:
    return {
        "tag": "column_set", "flex_mode": "none", "columns": [{
            "tag": "column", "width": "weighted", "weight": 1,
            "background_style": color + "-50", "vertical_spacing": "4px",
            "padding": "8px", "elements": list(elements),
        }],
    }


def _buttons(
    revision: str, actions: list[tuple[str, str]], index: int | None = None, *, primary: bool = True,
) -> _Element:
    # Only the bridge resolves a card + revision + row to an actual thread.
    columns = []
    for action, label in actions:
        value: _Element = {"revision": revision, "action": action}
        if index is not None:
            value["index"] = index
        style = "primary_filled" if primary and not columns and action != "cancel" else "default"
        if action in {"stop", "confirm_stop"}:
            style = "danger_filled" if action == "confirm_stop" else "danger"
        columns.append({
            "tag": "column", "width": "weighted", "weight": 1, "elements": [{
                "tag": "button", "type": style, "width": "fill",
                "size": "small" if len(actions) > 3 else "medium", "text": _plain(label),
                "behaviors": [{"type": "callback", "value": value}],
            }],
        })
    return {"tag": "column_set", "flex_mode": "none", "horizontal_spacing": "4px", "columns": columns}


def _navigation(page: int, has_more: bool) -> list[tuple[str, str]]:
    actions = []
    if page > 1:
        actions.append(("prev", "上一页"))
    if has_more and page < MAX_PAGE:
        actions.append(("next", "下一页"))
    return actions


def _thread_buttons(
    revision: str, *, active: bool, bound: bool, index: int | None = None, answerable: bool = False,
) -> list[_Element]:
    actions = []
    if index is None:
        actions.append(("refresh", "刷新"))
    elif active:
        actions.append(("status", "进度"))
    if answerable:
        actions.append(("answer", "回答"))
    elif not active or bound:
        actions.append(("send", "插话" if active else "续聊"))
    if active and bound:
        actions.append(("stop", "停止"))

    # Keep short list rows compact and split six controls into two rows on mobile.
    if index is not None and len(actions) == 1:
        return [_buttons(revision, [*actions, *_READ_ACTIONS], index)]
    return [_buttons(revision, actions, index), _buttons(revision, _READ_ACTIONS, index, primary=False)]


def list_card(
    result: ThreadPage, page: int, zone: tzinfo | None, revision: str, *,
    stoppable: set[int] | None = None, answerable: set[str] | None = None,
) -> _Element:
    elements = []
    for index, thread in enumerate(result.threads, 1):
        project, updated = thread_details(thread, zone)
        details = " · ".join((
            single_line(thread.model or "—", 64),
            single_line(thread.reasoning_effort or "—", 24),
            single_line(permission_label(thread), 64),
        ))
        active = thread.status == "active"
        bound = stoppable is not None and index in stoppable
        elements.append(_block(
            _text(f"{index}. {session_title(thread)}"),
            _text(f"{session_status(thread)} · {project} · {updated or '—'}\n{details}", caption=True),
            *_thread_buttons(
                revision, active=active, bound=bound, index=index,
                answerable=answerable is not None and thread.thread_id in answerable,
            ),
            color="blue" if active else "grey",
        ))
    if not elements:
        elements.append(_block(_text("这一页没有会话。")))
    elements.append(_buttons(revision, [("new", "新建"), ("refresh", "刷新"), *_navigation(page, result.has_more)]))
    return _card("Codex 会话", f"第 {page} 页", elements)


def _timing(progress: Progress, zone: tzinfo | None) -> str:
    fields = []
    running = progress.status in _ACTIVE
    end = time.time() if running else progress.updated_at
    if end is not None and progress.started_at is not None and end >= progress.started_at:
        minutes, seconds = divmod(int(end - progress.started_at), 60)
        hours, minutes = divmod(minutes, 60)
        duration = f"{hours} 时 " if hours else ""
        duration += f"{minutes} 分 {seconds:02} 秒" if hours or minutes else f"{seconds} 秒"
        fields.append(("已运行 " if running else "用时 ") + duration)
    if progress.updated_at is not None:
        try:
            updated = datetime.fromtimestamp(progress.updated_at, tz=zone)
        except (OverflowError, OSError, ValueError):
            pass
        else:
            fields.append(f"更新于 {updated:%m-%d %H:%M:%S}")
    return " · ".join(fields)


def _plan(progress: Progress) -> str:
    # Keep the active step visible even in a long plan. Never infer completion.
    plan = progress.plan
    current = next((i for i, (_, status) in enumerate(plan) if status == "inProgress"), 0)
    start = max(0, min(current - 3, len(plan) - 8))
    lines = [f"… 前面还有 {start} 步"] if start else []
    for step, status in plan[start:start + 8]:
        mark = "✓" if status == "completed" else "○"
        if status == "inProgress" and progress.status in _ACTIVE:
            mark = "▶"
        lines.append(f"{mark}  {single_line(step, 120)}")
    if len(plan) > start + 8:
        lines.append(f"… 后面还有 {len(plan) - start - 8} 步")
    return "\n".join(lines)


def _sections(progress: Progress) -> list[tuple[str, str]]:
    sections = []
    if progress.activity:
        sections.append(("最近操作", single_line(progress.activity, 120)))
    if progress.plan:
        sections.append(("Codex 计划", _plan(progress)))
    if progress.commentary:
        sections.append(("最近说明", single_line(progress.commentary, 480)))
    if not sections and progress.status in _ACTIVE:
        sections.append(("当前进展", "暂时没有可显示的步骤或说明。"))
    return sections


def progress_text(title: str, progress: Progress, zone: tzinfo | None) -> str:
    label, _ = _STATUS.get(progress.status, _STATUS["unknown"])
    lines = [f"{single_line(title, 70)} · {label}", _timing(progress, zone)]
    lines.extend(f"\n{heading}\n{detail}" for heading, detail in _sections(progress))
    return "\n".join(filter(None, lines))


def progress_card(title: str, progress: Progress, zone: tzinfo | None, revision: str) -> _Element:
    label, color = _STATUS.get(progress.status, _STATUS["unknown"])
    elements = [_block(_text(single_line(title, 70) or "未命名会话"), color=color)]
    for heading, detail in _sections(progress):
        elements.append(_block(_text(heading, caption=True), _text(detail)))
    if progress.thread_id and progress.status != "starting":
        elements.extend(_thread_buttons(
            revision, active=progress.status in _ACTIVE, bound=bool(progress.turn_id),
            answerable=progress.status == "waitingOnUserInput" and bool(progress.turn_id),
        ))
    return _card(f"Codex · {label}", _timing(progress, zone), elements, color)


def history_card(title: str, page: int, text: str, has_more: bool, revision: str, *, retry: bool = False) -> _Element:
    elements = [_block(_text(text or "这一页没有可显示的对话。"))]
    actions = _navigation(page, has_more)
    if retry:
        actions.insert(0, ("refresh", "重试发送"))
    if actions:
        elements.append(_buttons(revision, actions))
    return _card(f"会话历史 · 第 {page} 页", title, elements)


def prompt_card(title: str, revision: str, *, new: bool = False, supplement: bool = False) -> _Element:
    if new:
        heading, submit = "新建会话", "创建并发送"
        hint = "新会话使用完全访问权限，Codex 不会弹出命令审批提示。"
    elif supplement:
        heading, submit = "向当前轮次插话", "发送插话"
        hint = "仅向当前轮次插话，若已结束或切换则不发送。"
    else:
        heading, submit = "继续对话", "发送"
        hint = "如有正在运行的轮次，消息将作为插话发送。"
    return _prompt_form(
        title, revision, heading, submit, hint, "输入任务内容，最多 1000 个字符", color="orange" if new else "blue",
    )


def side_card(title: str, revision: str) -> _Element:
    return _prompt_form(
        title, revision, "侧聊", "独立提问",
        "侧聊是单次问答，会在独立的只读会话中额外调用模型。不会把问答写入原会话，也不会打断当前任务。",
        "输入问题，最多 1000 个字符",
    )


def _submit_button(name: str, label: str) -> _Element:
    # Form submissions carry the button name and form_value, without behaviors.
    return {
        "tag": "button", "name": name, "form_action_type": "submit",
        "width": "fill", "type": "primary_filled", "text": _plain(label),
    }


def _prompt_form(
    title: str, revision: str, heading: str, submit: str, hint: str, placeholder: str, *, color: str = "blue",
) -> _Element:
    form = {
        "tag": "form", "name": "conversation", "elements": [
            {
                "tag": "input", "name": "prompt", "required": True, "width": "fill",
                "input_type": "multiline_text", "rows": 4, "max_length": 1000,
                "placeholder": _plain(placeholder),
            },
            _submit_button("submit_" + revision, submit),
        ],
    }
    elements = [_block(_text(hint), color=color), form, _buttons(revision, [("cancel", "取消")])]
    return _card(heading, title, elements)


def question_card(title: str, questions: tuple[Question, ...], revision: str) -> _Element:
    fields = []
    for index, item in enumerate(questions):
        heading = f"第 {index + 1} 题"
        if item.header:
            heading += f" · {item.header}"
        details = [_text(heading, caption=True), _text(item.question)]
        if item.options:
            # The dropdown can clip long labels on mobile. Show every option in full above it.
            labels = [
                f"{i}. {choice.label}" + (f" · {choice.description}" if choice.description else "")
                for i, choice in enumerate(item.options, 1)
            ]
            details.append(_text("\n".join(labels), caption=True))
        fields.append(_block(*details))
        if item.options:
            fields.append({
                "tag": "select_static", "name": f"choice_{index}", "width": "fill",
                "required": not item.allow_other, "placeholder": _plain("请选择一项"),
                "options": [
                    {"text": _plain(f"{i + 1}. {single_line(choice.label, 60)}"), "value": str(i)}
                    for i, choice in enumerate(item.options)
                ],
            })
        if item.allow_other or not item.options:
            if item.options:
                fields.append(_text("也可直接输入答案。两者都填时，以输入内容为准。", caption=True))
            fields.append({
                "tag": "input", "name": f"text_{index}", "width": "fill",
                "required": not item.options, "placeholder": _plain("输入其他答案" if item.options else "请输入答案"),
                "input_type": "multiline_text", "rows": 2, "max_length": 1000,
            })
    fields.append(_submit_button("answer_" + revision, "提交回答"))
    form = {"tag": "form", "name": "questions", "elements": fields}
    cancel = _buttons(revision, [("cancel_question", "取消")], primary=False)
    return _card("Codex 等你回答", title, [
        form, _text("取消仅跳过这组问题。停止任务请用「停止」。", caption=True), cancel,
    ])


def confirm_stop_card(title: str, revision: str) -> _Element:
    return _card("停止当前轮次？", title, [
        _block(_text("已完成的操作不会撤销。会话和历史消息将保留。"), color="red"),
        _buttons(revision, [("cancel", "取消"), ("confirm_stop", "确认停止")]),
    ], "red")


def notice_card(title: str, text: str, *, error: bool = False) -> _Element:
    color = "red" if error else "blue"
    return _card(title, "", [_block(_text(text), color=color)], color)
