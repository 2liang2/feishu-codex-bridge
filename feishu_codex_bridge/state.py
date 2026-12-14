"""Store recent-list routing and Feishu delivery IDs in SQLite."""

import json
import os
import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import TracebackType

from .models import NewSettings


@dataclass(frozen=True)
class Target:
    thread_id: str
    title: str
    turn_id: str | None = None
    active: bool = False


@dataclass(frozen=True)
class CardBinding:
    """Only server-side bindings decide what a button can operate on."""

    kind: str
    targets: tuple[Target, ...] = ()
    page: int = 1
    has_more: bool = False
    revision: str = field(default_factory=lambda: secrets.token_hex(8))
    selection: NewSettings | None = None
    settings_version: int = 0
    resetting: bool = False


class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._db: sqlite3.Connection | None = None

    def __enter__(self) -> "State":
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        db = sqlite3.connect(self.path)
        try:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS processed_messages (
                    message_id TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS retry_targets (
                    message_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS latest_lists (
                    owner_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    entries_json TEXT NOT NULL,
                    PRIMARY KEY (owner_id, chat_id)
                );
                CREATE TABLE IF NOT EXISTS new_chat_settings (
                    owner_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    model TEXT,
                    effort TEXT,
                    sandbox TEXT,
                    PRIMARY KEY (owner_id, chat_id)
                );
                CREATE TABLE IF NOT EXISTS card_bindings (
                    message_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    binding TEXT NOT NULL,
                    current_list INTEGER NOT NULL,
                    expires INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS card_expiry ON card_bindings(expires);
                """
            )
        except BaseException:
            db.close()
            raise
        self._db = db
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.db.close()
        self._db = None

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            raise RuntimeError("State is closed")
        return self._db

    def claim(self, message_id: str) -> bool:
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO processed_messages (message_id) VALUES (?)",
                (message_id,),
            )
        return cursor.rowcount == 1

    def release_unsubmitted(self, message_id: str, thread_id: str | None) -> None:
        """Only a failed receipt before Codex submission permits redelivery."""
        with self.db:
            if thread_id is not None:
                self.db.execute(
                    "INSERT OR REPLACE INTO retry_targets VALUES (?, ?)", (message_id, thread_id),
                )
            self.db.execute("DELETE FROM processed_messages WHERE message_id = ?", (message_id,))

    def take_retry_target(self, message_id: str) -> str | None:
        with self.db:
            row = self.db.execute(
                "SELECT thread_id FROM retry_targets WHERE message_id = ?", (message_id,),
            ).fetchone()
            if row is not None:
                self.db.execute("DELETE FROM retry_targets WHERE message_id = ?", (message_id,))
                return row[0]
        return None

    @contextmanager
    def running_instance(self) -> Iterator[None]:
        # Keep this lock in a separate database so normal state writes can commit independently.
        path = self.path.with_suffix(self.path.suffix + ".lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        lock = sqlite3.connect(path, timeout=0)
        try:
            try:
                lock.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as error:
                if str(error) == "database is locked":
                    raise OSError("这个状态目录已有一个桥接进程在运行。") from error
                raise
            yield
        finally:
            lock.close()

    def invalidate_list(self, owner_id: str, chat_id: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE card_bindings SET current_list = 0 WHERE owner_id = ? AND chat_id = ? AND current_list = 1",
                (owner_id, chat_id),
            )
            self.db.execute(
                "DELETE FROM latest_lists WHERE owner_id = ? AND chat_id = ?",
                (owner_id, chat_id),
            )

    def save_list(self, owner_id: str, chat_id: str, entries: list[tuple[str, str]]) -> None:
        with self.db:
            self.db.execute(
                """
                INSERT INTO latest_lists (owner_id, chat_id, entries_json) VALUES (?, ?, ?)
                ON CONFLICT (owner_id, chat_id) DO UPDATE SET entries_json = excluded.entries_json
                """,
                (owner_id, chat_id, json.dumps(entries, ensure_ascii=False)),
            )

    def target(self, owner_id: str, chat_id: str, number: int) -> tuple[str, str] | None:
        row = self.db.execute(
            "SELECT entries_json FROM latest_lists WHERE owner_id = ? AND chat_id = ?",
            (owner_id, chat_id),
        ).fetchone()
        if row is None:
            return None
        entries = json.loads(row[0])
        if not 1 <= number <= len(entries):
            return None
        thread_id, title = entries[number - 1]
        return thread_id, title

    def new_settings(self, owner_id: str, chat_id: str) -> tuple[NewSettings | None, int]:
        row = self.db.execute(
            "SELECT model, effort, sandbox, version FROM new_chat_settings WHERE owner_id=? AND chat_id=?",
            (owner_id, chat_id),
        ).fetchone()
        if row is None:
            return None, 0
        return (NewSettings(*row[:3]) if row[0] is not None else None), row[3]

    def save_new_settings(
        self, owner_id: str, chat_id: str, settings: NewSettings | None, expected_version: int,
    ) -> bool:
        # Reset keeps the version counter so older cards cannot overwrite it.
        values = (settings.model, settings.effort, settings.sandbox) if settings else (None, None, None)
        with self.db:
            if expected_version == 0:
                result = self.db.execute(
                    "INSERT OR IGNORE INTO new_chat_settings (owner_id,chat_id,version,model,effort,sandbox) "
                    "VALUES (?,?,1,?,?,?)", (owner_id, chat_id, *values),
                )
            else:
                result = self.db.execute(
                    "UPDATE new_chat_settings SET model=?, effort=?, sandbox=?, version=version+1 "
                    "WHERE owner_id=? AND chat_id=? AND version=?",
                    (*values, owner_id, chat_id, expected_version),
                )
            return result.rowcount == 1

    def save_card(self, message_id: str, owner_id: str, chat_id: str, card: CardBinding) -> None:
        now = int(time.time())
        with self.db:
            self.db.execute("DELETE FROM card_bindings WHERE expires <= ?", (now,))
            self.db.execute(
                """
                INSERT INTO card_bindings (message_id, owner_id, chat_id, binding, current_list, expires)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    binding = excluded.binding, current_list = excluded.current_list
                """,
                (message_id, owner_id, chat_id, json.dumps(asdict(card), ensure_ascii=False),
                 card.kind == "list", now + 14 * 86400),
            )

    def card(self, message_id: str, owner_id: str, chat_id: str) -> CardBinding | None:
        row = self.db.execute(
            "SELECT binding FROM card_bindings WHERE message_id=? AND owner_id=? AND chat_id=? AND expires>?",
            (message_id, owner_id, chat_id, int(time.time())),
        ).fetchone()
        if row is None:
            return None
        data = json.loads(row[0])
        data["targets"] = tuple(Target(**entry) for entry in data["targets"])
        if data.get("selection") is not None:
            data["selection"] = NewSettings(**data["selection"])
        return CardBinding(**data)

    def is_current_list(self, message_id: str) -> bool:
        return bool(self.db.execute(
            "SELECT 1 FROM card_bindings WHERE message_id=? AND current_list=1", (message_id,),
        ).fetchone())

    def forget_card(self, message_id: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM card_bindings WHERE message_id=?", (message_id,))
