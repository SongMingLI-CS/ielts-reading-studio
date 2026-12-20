"""Offline verification and staged recovery for Studio format 3 archives.

The manifest detects damage. It cannot authenticate an untrusted source.
"""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import unicodedata
import zipfile
import zlib
from contextlib import closing
from pathlib import Path, PureWindowsPath

MANIFEST = "BACKUP-MANIFEST.json"
README = "BACKUP-README.txt"
PRIMARY = "state.db"
DB_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})
MAX_MANIFEST = 32 * 1024 * 1024
MAX_ENTRIES = 100_000
READ_BLOCK = 1024 * 1024


def _reserved(part: str) -> bool:
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(part)
    return PureWindowsPath(part).is_reserved()


def check_member_name(name: str) -> str:
    """Use only portable relative names, also when verifying on Linux."""
    if not isinstance(name, str) or not name:
        raise ValueError("备份中存在空路径")
    if name not in (PRIMARY, MANIFEST, README) and not name.startswith(("input/", "output/")):
        raise ValueError("备份路径不在规定目录中")
    for part in name.split("/"):
        if (not part or part[0] == "." or part[-1] in " ."
                or re.search(r'[<>:"\\|?*\x00-\x1f]', part)
                or _reserved(part)):
            raise ValueError("备份中存在不可跨平台恢复的文件名")
    return unicodedata.normalize("NFC", name).casefold()


def _record(rows: dict, item: dict, is_db: bool) -> None:
    if not isinstance(item, dict):
        raise TypeError("备份清单记录无效")
    name = item.get("path")
    check_member_name(name)
    if (name in (MANIFEST, README) or name in rows
            or (Path(name).suffix.casefold() in DB_SUFFIXES) != is_db
            or type(item.get("bytes")) is not int or item["bytes"] < 0
            or not isinstance(item.get("sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", item["sha256"])):
        raise ValueError("备份清单存在重复、错类或不完整的条目")
    rows[name] = item


def _inspect(archive: zipfile.ZipFile) -> tuple[dict, dict]:
    names: set[str] = set()
    if len(archive.infolist()) > MAX_ENTRIES:
        raise ValueError("备份文件数超出校验上限")
    for member in archive.infolist():
        key = check_member_name(member.filename)
        if key in names or member.orig_filename != member.filename:
            raise ValueError("压缩包中存在重复或含歧义的文件路径")
        kind = stat.S_IFMT(member.external_attr >> 16)
        if member.is_dir() or kind not in (0, stat.S_IFREG) or member.flag_bits & 1:
            raise ValueError("压缩包包含非普通文件或加密项")
        names.add(key)
    actual = set(archive.namelist())
    if not {MANIFEST, PRIMARY, README} <= actual:
        raise ValueError("压缩包缺少主库、清单或说明文件")
    if archive.getinfo(MANIFEST).file_size > MAX_MANIFEST or archive.getinfo(README).file_size > 65536:
        raise ValueError("备份元数据超出校验上限")
    archive.read(README)  # Exercise CRC on the informational file as well.
    doc = json.loads(archive.read(MANIFEST))
    if not isinstance(doc, dict) or doc.get("format") != 3 or doc.get("primary") != PRIMARY:
        raise ValueError("需要格式 3 备份。旧包请按随附说明单独核验，不要覆盖原库")
    rows: dict[str, dict] = {}
    for group in ("databases", "files"):
        if not isinstance(doc.get(group), list):
            raise TypeError("缺少数据库或附件清单")
        for item in doc[group]:
            _record(rows, item, group == "databases")
    if PRIMARY not in rows or set(rows) != actual - {MANIFEST, README}:
        raise ValueError("清单与压缩包的文件集合不一致")
    for name, item in rows.items():
        if archive.getinfo(name).file_size != item["bytes"]:
            raise ValueError("有文件长度与清单不一致")
    return doc, rows


def _sqlite_check(path: Path, primary: bool) -> None:
    if path.stat().st_size < 100:
        raise ValueError("数据库快照为空或不完整")
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("快照未通过 SQLite 快速校验")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("快照包含无效的外键引用")
        if primary:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"corpora", "generation_units"} <= tables:
                raise ValueError("主库缺少学习工作室的核心表")


class UnsettledJobsError(ValueError):
    """An archived queue must not replay work on a new installation."""


def _unsettled(path: Path) -> int:
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        return db.execute(
            "SELECT count(*) FROM jobs WHERE status IN ('queued','running','paused','blocked')"
        ).fetchone()[0]


def excluded_diagnostic(relative: str) -> bool:
    parts = relative.casefold().split("/")
    return "raw_responses" in parts[:-1] or (
        "context-novel" in parts[:-1] and parts[-1].startswith("runtime-")
        and parts[-1].endswith((".yaml", ".yml"))
    )


def _owned_manifests(stage: Path, rows: dict) -> dict[str, list[tuple[Path, dict]]]:
    owners: dict[str, list[tuple[Path, dict]]] = {}
    for name in rows:
        parts = name.split("/")
        if len(parts) != 3 or parts[0] != "output" or parts[-1] != "manifest.json":
            continue
        try:
            data = json.loads((stage / name).read_bytes())
        except (ValueError, RecursionError):
            continue
        corpus = data.get("corpus") if isinstance(data, dict) else None
        cid = corpus.get("id") if isinstance(corpus, dict) else None
        if not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cid):
            continue
        if parts[1] == "corpus-" + cid or parts[1].endswith("-" + cid[:8]):
            owners.setdefault(cid, []).append((stage / name, data))
    return owners


def _rebind_sources(db: sqlite3.Connection, stage: Path, target: Path, rows: dict) -> tuple[int, int]:
    from app.storage.repositories import SYSTEM_CORPUS_ID

    owners = _owned_manifests(stage, rows)
    bound = manual = 0
    for cid, source_path, digest, payload in db.execute(
        "SELECT id,source_path,source_hash,payload FROM corpora WHERE id<>?", (SYSTEM_CORPUS_ID,)
    ).fetchall():
        item = json.loads(payload)
        if (not isinstance(item, dict) or item.get("id") != cid or item.get("source_hash") != digest
                or not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cid)
                or not isinstance(source_path, str) or item.get("source_path") != source_path):
            raise ValueError("备份中的材料身份或路径与索引不一致，请人工核对原库")
        relative = f"input/{cid}/{PureWindowsPath(source_path).name}"
        if relative not in rows:
            manual += 1
            continue
        if rows[relative]["sha256"] != digest:
            raise ValueError("归档原文与材料登记摘要不符，请核对来源后重新备份")
        canonical = f"output/corpus-{cid}/manifest.json"
        matches = [
            (path, doc) for path, doc in owners.get(cid, ())
            if doc["corpus"].get("source_hash") == digest
            and (canonical not in rows or path == stage / canonical)
            and isinstance(doc.get("units"), list)
            and all(isinstance(u, dict) and u.get("corpus_id") == cid for u in doc["units"])
        ]
        if len(matches) > 1 or (canonical in rows and not matches):
            raise ValueError("材料清单归属不明确，请人工核对原库")
        new_path = str(target / relative)
        item["source_path"] = new_path
        db.execute("UPDATE corpora SET source_path=?,payload=? WHERE id=?",
                   (new_path, json.dumps(item, ensure_ascii=False), cid))
        if matches:
            path, doc = matches[0]
            doc["corpus"]["source_path"] = new_path
            path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf8")
        bound += 1
    return bound, manual


def prepare_workspace_snapshot(
    copy: Path, *, restore: tuple[Path, dict] | None = None,
) -> tuple[int, int]:
    """Operate exclusively on an unpublished, disposable copy of the primary DB."""
    if _unsettled(copy):
        raise UnsettledJobsError(
            "存在未结束任务。请等待完成或在原工作区明确取消后再备份。"
            "旧包请先离线核对任务、产物与费用，勿直接启动工作进程。"
        )
    counts = (0, 0)
    with closing(sqlite3.connect(copy)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA secure_delete=ON")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("worker_signals", "web_sessions", "rate_limit_hits"):
            if table in tables:
                db.execute(f"DELETE FROM {table}")
        if restore is not None:
            target, rows = restore
            counts = _rebind_sources(db, copy.parent, target, rows)
        db.commit()
        db.execute("VACUUM")
    _sqlite_check(copy, True)
    return counts


def _copy_verified(archive: zipfile.ZipFile, row: dict, path: Path | None) -> None:
    checksum = hashlib.sha256()
    size = 0
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
    with archive.open(row["path"]) as src:
        out = path.open("xb") if path else None
        try:
            while chunk := src.read(READ_BLOCK):
                size += len(chunk)
                if size > row["bytes"]:
                    raise ValueError("附件长度超出清单声明")
                checksum.update(chunk)
                if out:
                    out.write(chunk)
            if out:
                out.flush()
                os.fsync(out.fileno())
        finally:
            if out:
                out.close()
    if size != row["bytes"] or checksum.hexdigest() != row["sha256"]:
        raise ValueError("备份中的文件长度或摘要不匹配")


def verify_backup(source: Path, restore_to: Path | None = None) -> dict:
    """Check an archive and optionally stage its data under a *new* directory."""
    if restore_to is not None:
        if restore_to.is_symlink() or restore_to.exists():
            raise ValueError("恢复目录已存在，请提供尚不存在的新目录")
        if not restore_to.parent.is_dir():
            raise ValueError("请先创建恢复目录的父目录")
    parent = restore_to.parent if restore_to is not None else None
    try:
        with (zipfile.ZipFile(source) as archive,
              tempfile.TemporaryDirectory(dir=parent, prefix=".verify-backup-") as temp):
            doc, rows = _inspect(archive)
            db_names = {row["path"] for row in doc["databases"]}
            stage = Path(temp) / "recovered"
            stage.mkdir()
            total = sum(item["bytes"] for item in rows.values())
            needed = total if restore_to else max(rows[name]["bytes"] for name in db_names)
            if shutil.disk_usage(stage).free < needed:
                raise ValueError("临时或恢复磁盘空间不足")
            unsettled = bound = manual = discarded = 0
            for name, row in rows.items():
                path = stage / name
                diagnostic = excluded_diagnostic(name)
                materialize = (restore_to is not None and not diagnostic) or name in db_names
                _copy_verified(archive, row, path if materialize else None)
                if diagnostic:
                    discarded += 1
                if name in db_names:
                    _sqlite_check(path, name == PRIMARY)
                    if name == PRIMARY:
                        unsettled = _unsettled(path)
                    if restore_to is None or diagnostic:
                        path.unlink()
            if restore_to is not None:
                target = restore_to.parent.resolve(strict=True) / restore_to.name
                bound, manual = prepare_workspace_snapshot(stage / PRIMARY, restore=(target, rows))
                if restore_to.exists() or restore_to.is_symlink():
                    raise ValueError("恢复目标已被占用，未覆盖现有目录")
                stage.rename(restore_to)
            return {
                "databases": len(db_names), "files": len(rows) - len(db_names), "bytes": total,
                "unsettled": unsettled, "bound": bound, "manual": manual, "diagnostics": discarded,
            }
    except (OSError, TypeError, zipfile.BadZipFile, sqlite3.Error, EOFError, UnicodeError, zlib.error,
            json.JSONDecodeError, NotImplementedError, RecursionError) as exc:
        raise ValueError("备份无法读取或校验失败，请检查文件、磁盘空间及访问权限") from exc
