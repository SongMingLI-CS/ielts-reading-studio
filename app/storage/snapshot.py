"""Consistent, no-clobber SQLite snapshots for the web and CLI."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path


def _check_target(path: Path) -> None:
    if path.exists() or path.is_symlink():
        raise FileExistsError("目标已存在，请指定新的快照文件名")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError("快照目标存在旧的数据库辅助文件，请换用全新路径")


def snapshot_database(database: str | Path, target: str | Path) -> bool:
    """Publish a checked copy without replacing any existing file.

    A missing source returns False. The target filesystem must support hard
    links to publish without a race between checking a name and creating it.
    """
    source_path = Path(database)
    target_path = Path(target)
    if not source_path.exists():
        return False
    if source_path.resolve() == target_path.resolve():
        raise ValueError("快照目标不能与数据库文件相同")
    if target_path.name.casefold().endswith(("-wal", "-shm", "-journal")):
        raise ValueError("快照不能使用数据库辅助文件名")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    _check_target(target_path)
    with tempfile.TemporaryDirectory(dir=target_path.parent, prefix=".snapshot-") as tmp:
        staged = Path(tmp) / "snapshot.db"
        uri = source_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(staged)) as dest:
            source.backup(dest)
            dest.execute("PRAGMA journal_mode=DELETE")
            if dest.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("数据库快照校验未通过")
        with staged.open("rb+") as stream:
            os.fsync(stream.fileno())
        _check_target(target_path)
        try:
            os.link(staged, target_path)
        except FileExistsError:
            raise
        except OSError as exc:
            raise OSError("快照发布失败，请检查目标磁盘剩余空间、权限和硬链接支持") from exc
    return True
