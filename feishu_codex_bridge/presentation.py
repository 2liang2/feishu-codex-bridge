"""Session labels shared by the plain, rich-text and interactive views."""

from datetime import datetime, tzinfo

from .codex import ThreadSummary

MAX_PAGE = 100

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


def permission_label(thread: ThreadSummary) -> str:
    permission = _PERMISSION_LABELS.get(thread.permission_mode, thread.permission_mode) or "—"
    if thread.approval_policy:
        permission += f" · {thread.approval_policy}"
    return permission


def single_line(value: str, limit: int) -> str:
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def session_title(thread: ThreadSummary) -> str:
    return single_line(thread.title, 70) or "未命名会话"


def list_title(thread: ThreadSummary) -> str:
    """Match the short ID in Feishu notifications, even for truncated titles."""
    return f"{session_title(thread)} · {thread.thread_id[-6:]}"


def session_status(thread: ThreadSummary) -> str:
    if thread.status == "active":
        if "waitingOnApproval" in thread.active_flags:
            return "等待审批"
        if "waitingOnUserInput" in thread.active_flags:
            return "等待输入"
        return "运行中"
    return {"idle": "空闲", "notLoaded": "未加载", "systemError": "异常"}.get(thread.status, "状态未知")


def thread_details(thread: ThreadSummary, zone: tzinfo | None) -> tuple[str, str]:
    project = single_line(thread.project, 36) or "未知项目"
    updated = ""
    if thread.updated_at > 0:
        updated = datetime.fromtimestamp(thread.updated_at, tz=zone).strftime("%m-%d %H:%M")
    return project, updated
