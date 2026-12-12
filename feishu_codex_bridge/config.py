"""Load portable configuration without reading or copying CLI credentials."""

import json
import os
from dataclasses import dataclass, fields
from datetime import tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_MAX_FILE_THRESHOLD = 30_000


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    owner_open_id: str
    chat_id: str | None
    lark_cli: str
    lark_profile: str | None
    codex: str
    codex_args: tuple[str, ...]
    codex_home: Path | None
    codex_socket: Path | None
    new_thread_cwd: Path
    state_db: Path
    timezone: tzinfo | None
    page_size: int
    history_page_size: int
    summary_turns: int
    request_timeout: float
    turn_timeout: float | None
    cards_enabled: bool = True
    history_file_threshold: int = 1000
    summary_file_threshold: int = 4000
    reply_file_threshold: int = 4000

    @property
    def codex_command(self) -> tuple[str, ...]:
        return (self.codex, *self.codex_args)

    def codex_environment(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.codex_home is not None:
            env["CODEX_HOME"] = str(self.codex_home)
        return env


def load_settings(path: Path) -> Settings:
    path = path.expanduser().resolve()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ConfigError(f"无法读取配置 {path}：{error}") from error
    if not isinstance(data, dict):
        raise ConfigError("配置文件的顶层必须是 JSON 对象。")
    unknown = data.keys() - {field.name for field in fields(Settings)}
    if unknown:
        raise ConfigError(f"配置包含未知字段：{', '.join(sorted(unknown))}")

    def string(key: str, default: str | None = None) -> str | None:
        value = data.get(key, default)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ConfigError(f"{key} 必须是非空字符串。")
        return value

    def bounded_int(key: str, default: int, maximum: int) -> int:
        value = data.get(key, default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ConfigError(f"{key} 必须是 1 到 {maximum} 之间的整数。")
        return value

    def timeout(key: str, value: object) -> float:
        if type(value) not in (int, float) or not 1 <= value <= 86400:
            raise ConfigError(f"{key} 必须是 1 到 86400 之间的秒数。")
        return float(value)

    def local_path(value: str) -> Path:
        return (path.parent / Path(value).expanduser()).resolve()

    def executable(key: str, default: str) -> str:
        value = string(key, default) or default
        if value.startswith("~") or "/" in value or "\\" in value:
            return str(local_path(value))
        return value

    owner = string("owner_open_id")
    if owner is None or not owner.startswith("ou_") or len(owner) <= 3:
        raise ConfigError("请在 owner_open_id 中填写当前飞书应用下你本人的 ou_ ID。")
    chat = string("chat_id")
    if chat is not None and (not chat.startswith("oc_") or len(chat) <= 3):
        raise ConfigError("chat_id 必须是 oc_ 开头的飞书会话 ID。")

    args = data.get("codex_args", ["app-server", "--listen", "stdio://"])
    if not isinstance(args, list) or not args or any(not isinstance(arg, str) or not arg for arg in args):
        raise ConfigError("codex_args 必须是由非空字符串组成的参数数组。")

    zone_name = string("timezone")
    try:
        zone = ZoneInfo(zone_name) if zone_name else None
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise ConfigError(f"无法加载时区 {zone_name}。可以省略该字段以使用本机时区。") from error

    home = string("codex_home")
    socket = string("codex_socket")
    new_thread_cwd = local_path(string("new_thread_cwd") or ".")
    if not new_thread_cwd.is_dir():
        raise ConfigError(f"new_thread_cwd 指向的目录不存在：{new_thread_cwd}")
    turn_timeout = data.get("turn_timeout")
    cards_enabled = data.get("cards_enabled", True)
    if type(cards_enabled) is not bool:
        raise ConfigError("cards_enabled 必须为 true 或 false。")
    return Settings(
        owner_open_id=owner,
        chat_id=chat,
        lark_cli=executable("lark_cli", "lark-cli"),
        lark_profile=string("lark_profile"),
        codex=executable("codex", "codex"),
        codex_args=tuple(args),
        codex_home=local_path(home) if home else None,
        # A managed daemon may update its stable socket symlink on restart.
        codex_socket=Path(os.path.abspath(path.parent / Path(socket).expanduser())) if socket else None,
        new_thread_cwd=new_thread_cwd,
        state_db=local_path(string("state_db") or ".bridge/state.sqlite3"),
        timezone=zone,
        page_size=bounded_int("page_size", 10, 20),
        history_page_size=bounded_int("history_page_size", 5, 20),
        summary_turns=bounded_int("summary_turns", 20, 50),
        request_timeout=timeout("request_timeout", data.get("request_timeout", 20)),
        turn_timeout=None if turn_timeout is None else timeout("turn_timeout", turn_timeout),
        cards_enabled=cards_enabled,
        history_file_threshold=bounded_int(
            "history_file_threshold", Settings.history_file_threshold, _MAX_FILE_THRESHOLD,
        ),
        summary_file_threshold=bounded_int(
            "summary_file_threshold", Settings.summary_file_threshold, _MAX_FILE_THRESHOLD,
        ),
        reply_file_threshold=bounded_int(
            "reply_file_threshold", Settings.reply_file_threshold, _MAX_FILE_THRESHOLD,
        ),
    )
