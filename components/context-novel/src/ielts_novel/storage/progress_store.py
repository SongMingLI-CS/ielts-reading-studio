from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

from ielts_novel.storage.atomic import atomic_write_text

_STORE_LOCK = threading.Lock()


class ProgressStore:
    def __init__(self, db_path: str | Path, snapshot_path: str | Path):
        self.db_path = Path(db_path)
        self.snapshot_path = Path(snapshot_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.db_path, timeout=30)
        self._claims = {}
        with _STORE_LOCK:
            self.connection.execute("PRAGMA busy_timeout=30000")
            self.connection.execute("PRAGMA journal_mode=WAL")
            self.connection.execute(
                """CREATE TABLE IF NOT EXISTS chapter_progress (
                    chapter_id INTEGER PRIMARY KEY,
                    status TEXT NOT NULL,
                    inserted_count INTEGER NOT NULL DEFAULT 0,
                    error_type TEXT,
                    updated_at TEXT NOT NULL
                )"""
            )
            self.connection.commit()

    def _lock(self, chapter_id: int):
        # OS locks disappear on process death. Another live process keeps its claim.
        folder = self.db_path.parent / f".{self.db_path.name}.claims"
        folder.mkdir(parents=True, exist_ok=True)
        handle = (folder / f"{int(chapter_id)}.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return None
        return handle

    def _release(self, chapter_id: int):
        handle = self._claims.pop(chapter_id, None)
        if handle is not None:
            handle.close()

    def claim(self, chapter_id: int, *, allow_failed: bool = True) -> bool:
        if chapter_id in self._claims:
            return False
        handle = self._lock(chapter_id)
        if handle is None:
            return False
        self._claims[chapter_id] = handle
        try:
            with self.connection:
                updated = self.connection.execute(
                    "INSERT INTO chapter_progress(chapter_id,status,updated_at) VALUES(?, 'running', ?) "
                    "ON CONFLICT(chapter_id) DO UPDATE SET status='running', error_type=NULL, "
                    "updated_at=excluded.updated_at WHERE chapter_progress.status <> 'completed' "
                    "AND (? OR chapter_progress.status <> 'failed')",
                    (chapter_id, datetime.now(UTC).isoformat(), int(allow_failed)),
                )
            if updated.rowcount != 1:
                self._release(chapter_id)
                return False
            self._snapshot()
            return True
        except BaseException:
            self._release(chapter_id)
            raise

    def complete(self, chapter_id: int, inserted_count: int = 0) -> None:
        self._set(chapter_id, "completed", inserted_count, None)

    def fail(self, chapter_id: int, error_type: str) -> None:
        self._set(chapter_id, "failed", 0, error_type)

    def _set(self, chapter_id: int, status: str, inserted_count: int, error_type: str | None) -> None:
        if chapter_id not in self._claims:
            raise RuntimeError("chapter has not been claimed by this store")
        now = datetime.now(UTC).isoformat()
        with self.connection:
            self.connection.execute(
                "INSERT INTO chapter_progress(chapter_id,status,inserted_count,error_type,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(chapter_id) DO UPDATE SET status=excluded.status, inserted_count=excluded.inserted_count, error_type=excluded.error_type, updated_at=excluded.updated_at",
                (chapter_id, status, inserted_count, error_type, now),
            )
        self._release(chapter_id)
        self._snapshot()

    def _ids(self, status: str) -> list[int]:
        return [row[0] for row in self.connection.execute("SELECT chapter_id FROM chapter_progress WHERE status=? ORDER BY chapter_id", (status,))]

    def completed_ids(self) -> list[int]:
        return self._ids("completed")

    def failed_ids(self) -> list[int]:
        return self._ids("failed")

    def _snapshot(self) -> None:
        # Several chapter workers share one snapshot path. Serialising both the
        # database reads and atomic replace prevents workers from racing on the
        # same temporary file or replacing a newer snapshot with stale state.
        with _STORE_LOCK:
            payload = {
                "completed": self.completed_ids(),
                "failed": self.failed_ids(),
                "running": self._ids("running"),
                "updated_at": datetime.now(UTC).isoformat(),
            }
            atomic_write_text(
                self.snapshot_path,
                json.dumps(payload, ensure_ascii=False, indent=2),
            )

    def close(self) -> None:
        for chapter_id in list(self._claims):
            self._release(chapter_id)
        self.connection.close()


__all__ = ["ProgressStore"]
