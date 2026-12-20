from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from starlette.requests import Request

from app.pipeline.service import ReadingStudioService
from app.storage.snapshot import snapshot_database

from .dependencies import get_service
from .templating import templates

router = APIRouter()
TEMPLATES = templates()


def _path_size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    if not path.is_dir():
        return 0
    return sum(child.stat().st_size for child in path.rglob("*") if child.is_file())


def _file_count(path: Path) -> int:
    if not path.is_dir():
        return 0
    return sum(1 for child in path.rglob("*") if child.is_file())


def _backup_facts(service: ReadingStudioService) -> dict[str, Any]:
    database = service.config.database_path
    output_dir = service.config.output_dir
    input_dir = service.config.input_dir
    return {
        "database": database,
        "database_bytes": _path_size(database),
        "output_dir": output_dir,
        "output_bytes": _path_size(output_dir),
        "output_files": _file_count(output_dir),
        "input_dir": input_dir,
        "input_bytes": _path_size(input_dir),
        "input_files": _file_count(input_dir),
        "total_bytes": _path_size(database) + _path_size(output_dir) + _path_size(input_dir),
    }


def _clean_stale_archives(max_age_seconds: int = 3600) -> None:
    """Drop temp archives left behind by interrupted downloads."""
    cutoff = dt.datetime.now(dt.UTC).timestamp() - max_age_seconds
    for pattern in ("ielts-backup-*.zip", "ielts-export-*.zip"):
        for path in Path(tempfile.gettempdir()).glob(pattern):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue


def _snapshot_database(database: Path, target: Path) -> None:
    """Copy the SQLite file through the backup API so WAL content is included."""
    snapshot_database(database, target)


@router.get("/backup")
def backup_page(
    request: Request,
    service: Annotated[ReadingStudioService, Depends(get_service)],
):
    facts = _backup_facts(service)
    return TEMPLATES.TemplateResponse(
        request,
        "backup/index.html",
        {
            "facts": facts,
            "total_mb": round(facts["total_bytes"] / 1024 / 1024, 1),
            "database_mb": round(facts["database_bytes"] / 1024 / 1024, 1),
            "output_mb": round(facts["output_bytes"] / 1024 / 1024, 1),
            "input_mb": round(facts["input_bytes"] / 1024 / 1024, 1),
        },
    )


@router.get("/backup/download")
def backup_download(
    background: BackgroundTasks,
    service: Annotated[ReadingStudioService, Depends(get_service)],
):
    """Stream one zip with a consistent database snapshot plus every artifact.

    Secrets are deliberately outside the archive: only state.db, output/ and
    input/ are included, never .env or .env.web.
    """
    del background
    facts = _backup_facts(service)
    _clean_stale_archives()
    now = dt.datetime.now(dt.UTC)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    handle, name = tempfile.mkstemp(prefix="ielts-backup-", suffix=".zip")
    os.close(handle)
    archive_path = Path(name)

    try:
        with (
            tempfile.TemporaryDirectory(prefix="ielts-backup-snapshot-") as tmp,
            zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive,
        ):
            _write_archive(facts, archive, Path(tmp), now)
    except BaseException:
        archive_path.unlink(missing_ok=True)
        raise

    return FileResponse(
        archive_path,
        media_type="application/zip",
        filename=f"ielts-reading-studio-{stamp}.zip",
        background=BackgroundTask(archive_path.unlink, missing_ok=True),
    )


def _archive_sources(root: Path):
    if not root.is_dir() or root.is_symlink():
        return
    for child in sorted(root.rglob("*")):
        relative = child.relative_to(root)
        if not child.is_file() or child.is_symlink() or not child.resolve().is_relative_to(root.resolve()):
            continue
        if any(part.startswith(".") for part in relative.parts):
            continue
        name = child.name.casefold()
        if name.endswith(("-wal", "-shm", "-journal", ".tmp", ".upload", ".key", ".pem", ".pfx", ".env")):
            continue
        if name in {"credentials.json", "secrets.json", "secrets.yaml"} or ".tmp." in name:
            continue
        yield child, relative.as_posix()


def _write_archive(facts, archive, temporary, now):
    primary = facts["database"].resolve()
    databases = []

    def add_db(path: Path, arcname: str):
        target = temporary / f"db-{len(databases)}.sqlite3"
        _snapshot_database(path, target)
        if not target.exists():
            raise FileNotFoundError("备份期间数据库不可用，未生成备份包")
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("数据库快照校验未通过，请检查磁盘和原数据库")
        with target.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        databases.append({"path": arcname, "bytes": target.stat().st_size, "sha256": digest})
        archive.write(target, arcname)

    add_db(primary, "state.db")
    for base in ("output", "input"):
        for path, relative in _archive_sources(facts[f"{base}_dir"]):
            if path.samefile(primary):
                continue
            name = f"{base}/{relative}"
            if path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
                add_db(path, name)
            else:
                archive.write(path, name)
    archive.writestr("BACKUP-MANIFEST.json", json.dumps({
        "format": 2, "created": now.isoformat(), "primary": "state.db",
        "consistency": "per-database", "databases": databases,
    }, ensure_ascii=False, indent=2))
    archive.writestr("BACKUP-README.txt", (
        "每个数据库分别通过 SQLite 备份和快速校验。各库与附件的快照时间可能不同。\n"
        "恢复前先停止网页、命令行和所有工作进程，保留原目录副本。解压至空目录，"
        "按 BACKUP-MANIFEST.json 校验长度、摘要和数据库完整性。\n"
        "把 state.db 放到目标配置的 database_path，映射 input/、output/ 到对应配置目录。"
        "不得把旧 WAL 或 SHM 与快照混用。检查记录、原文和分书产物后再启用写入。\n"
        "本包包含源文件、学习历史及模型产物，请按敏感资料保管。\n"
    ))
