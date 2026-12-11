"""Store recent-list routing and Feishu delivery IDs in SQLite."""

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType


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
                CREATE TABLE IF NOT EXISTS latest_lists (
                    owner_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    entries_json TEXT NOT NULL,
                    PRIMARY KEY (owner_id, chat_id)
                );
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
