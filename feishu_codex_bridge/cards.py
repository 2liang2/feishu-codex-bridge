"""Card JSON 2.0 views. User and model text always stays in plain_text."""

from __future__ import annotations

import time
from collections import Counter
from datetime import datetime, tzinfo
from typing import Any

from .codex import ThreadPage
from .models import SANDBOX_LABELS, ModelOption, NewSettings
from .presentation import MAX_PAGE, list_title, permission_label, session_status, single_line, thread_details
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
            _text(f"{index}. {list_title(thread)}"),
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


def model_card(
    models: tuple[ModelOption, ...], selected: NewSettings, revision: str, *,
    editing_new: bool = False, resetting: bool = False, warning: str = "",
) -> _Element:
    current = next(item for item in models if item.model == selected.model)
    labels = [single_line(item.name or item.model, 90) for item in models]
    counts = Counter(labels)
    model_options = []
    for item, label in zip(models, labels):
        if counts[label] > 1:
            label = f"{single_line(label, 40)} · {single_line(item.model, 47)}"
        model_options.append({"text": _plain(label), "value": item.model})
    # Only the model triggers an immediate refresh. The form sends both dependent settings together.
    model = {
        "tag": "select_static", "name": "model", "width": "fill",
        "placeholder": _plain("选择模型"), "initial_option": selected.model, "options": model_options,
        "behaviors": [{"type": "callback", "value": {"action": "pick_model", "revision": revision}}],
    }
    effort = {
        "tag": "select_static", "name": "effort", "width": "fill", "required": True,
        "placeholder": _plain("选择思考强度"), "initial_option": selected.effort,
        "options": [{"text": _plain(value.capitalize()), "value": value} for value in current.efforts],
    }
    sandbox = {
        "tag": "select_static", "name": "sandbox", "width": "fill", "required": True,
        "placeholder": _plain("选择权限"), "initial_option": selected.sandbox,
        "options": [{"text": _plain(label), "value": value} for value, label in SANDBOX_LABELS.items()],
    }
    guidance = [_text("先选模型，再设置思考强度和权限。切换模型后，请等卡片刷新。")]
    if warning:
        guidance.insert(0, _text(warning))
    if resetting:
        guidance.append(_text("待恢复默认设置。模型和思考强度将跟随 Codex，权限恢复为完全访问。"))
    guidance.append(_text("点击「保存设置」后生效。" + ("返回新建时会保留草稿。" if editing_new else ""), caption=True))
    permissions = _block(
        _text("只读 · 只能查看文件\n工作区可写 · 可修改项目文件", caption=True),
        _text("完全访问 · 可修改工作区外的文件"),
        _text("执行命令时不会请求审批，受限操作会失败。", caption=True),
        color="orange",
    )
    form = {
        "tag": "form", "name": "settings", "elements": [
            _text("思考强度"), effort, _text("权限"), sandbox, permissions,
            _text(f"将保存的模型 · {current.name or current.model}", caption=True),
            _submit_button("save_model_" + revision, "保存设置"),
        ],
    }
    actions = [("reset_model", "恢复默认"), ("cancel", "返回新建" if editing_new else "取消")]
    return _card("新会话设置", "仅影响从飞书新建的会话，已有会话不受影响。", [
        _block(*guidance, color="blue"), model, form, _buttons(revision, actions, primary=False),
    ])


def prompt_card(
    title: str, revision: str, *, new: bool = False, supplement: bool = False, profile: str = "", draft: str = "",
) -> _Element:
    color = "blue"
    if new:
        heading, submit = "新建会话", "创建并发送"
        profile = profile or "模型和思考强度跟随 Codex · 完全访问"
        if profile.endswith(SANDBOX_LABELS["danger-full-access"]):
            color = "orange"
            hint = f"{profile}\n可修改工作区外的文件，执行命令时不会请求审批。"
        else:
            hint = f"{profile}\n执行命令时不会请求审批，受限操作会失败。"
    elif supplement:
        heading, submit = "向当前轮次插话", "发送插话"
        hint = "仅向当前轮次插话，若已结束或切换则不发送。"
    else:
        heading, submit = "继续对话", "发送"
        hint = "如有正在运行的轮次，消息将作为插话发送。"
    return _prompt_form(
        title, revision, heading, submit, hint, "输入任务内容，最多 1000 个字符", color=color, new=new, draft=draft,
    )


def side_card(title: str, revision: str) -> _Element:
    return _prompt_form(
        title, revision, "侧聊", "独立提问",
        "侧聊是单次问答，会在独立的只读会话中额外调用模型。不会把问答写入原会话，也不会打断当前任务。",
        "输入问题，最多 1000 个字符",
    )


def _submit_button(name: str, label: str, *, primary: bool = True) -> _Element:
    # Form submissions carry the button name and form_value, without behaviors.
    return {
        "tag": "button", "name": name, "form_action_type": "submit",
        "width": "fill", "type": "primary_filled" if primary else "default", "text": _plain(label),
    }


def _prompt_form(
    title: str, revision: str, heading: str, submit: str, hint: str, placeholder: str, *,
    color: str = "blue", new: bool = False, draft: str = "",
) -> _Element:
    # New chats can edit settings before writing anything. The bridge validates the actual send.
    field = {
        "tag": "input", "name": "prompt", "required": not new, "width": "fill",
        "input_type": "multiline_text", "rows": 4, "max_length": 1000,
        "placeholder": _plain(placeholder),
    }
    fields = [field, _submit_button("submit_" + revision, submit)]
    if new:
        if draft:
            field["default_value"] = draft
        fields.append(_submit_button("edit_model_" + revision, "修改配置", primary=False))
    form = {"tag": "form", "name": "conversation", "elements": fields}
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
