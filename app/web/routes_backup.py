from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from starlette.requests import Request

from app.pipeline.service import ReadingStudioService
from app.storage.backup import (
    DB_SUFFIXES,
    MANIFEST,
    MAX_ENTRIES,
    MAX_MANIFEST,
    READ_BLOCK,
    README,
    UnsettledJobsError,
    check_member_name,
    excluded_diagnostic,
    prepare_workspace_snapshot,
)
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
    """Create individual SQLite snapshots and checksum the included artifacts.

    Source documents and generated material can contain sensitive information.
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
    except UnsettledJobsError as exc:
        archive_path.unlink(missing_ok=True)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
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
    if not root.is_dir() or root.is_symlink() or root.is_junction():
        return
    for folder, directories, filenames in os.walk(root, onerror=_scan_failed):
        current = Path(folder)
        directories[:] = sorted(
            d for d in directories
            if not d.startswith(".") and d.casefold() not in {"logs", "__pycache__", "node_modules", "raw_responses"}
            and not (current / d).is_symlink() and not (current / d).is_junction()
        )
        for filename in sorted(filenames):
            child = current / filename
            name = filename.casefold()
            if name.startswith(".") or child.is_symlink() or not child.is_file():
                continue
            if not child.resolve().is_relative_to(root.resolve()):
                continue
            if name.endswith(("-wal", "-shm", "-journal", ".tmp", ".upload", ".key",
                              ".pem", ".pfx", ".env", ".log", ".lock")):
                continue
            if name in {"credentials.json", "secrets.json", "secrets.yaml", "secrets.yml"}:
                continue
            if ".tmp." in name or ".log." in name:
                continue
            relative = child.relative_to(root).as_posix()
            if not excluded_diagnostic(relative):
                yield child, relative


def _scan_failed(error: OSError) -> None:
    raise error


def _write_archive(facts, archive, temporary, now):
    primary = facts["database"].resolve()
    databases, files = [], []
    used: set[str] = set()

    def add_file(path: Path, arcname: str, records: list):
        key = check_member_name(arcname)
        if key in used or len(used) >= MAX_ENTRIES - 2:
            raise ValueError("存在跨平台重名文件或超过备份文件数上限")
        used.add(key)
        checksum = hashlib.sha256()
        size = 0
        with path.open("rb") as stream, archive.open(arcname, "w", force_zip64=True) as out:
            start = os.fstat(stream.fileno())
            while chunk := stream.read(READ_BLOCK):
                checksum.update(chunk)
                out.write(chunk)
                size += len(chunk)
            end = os.fstat(stream.fileno())
        if (size != start.st_size or start.st_mtime_ns != end.st_mtime_ns
                or size != end.st_size or not os.path.samestat(end, path.stat())):
            raise ValueError("备份期间文件有改动，请停止写入后重试")
        records.append({"path": arcname, "bytes": size, "sha256": checksum.hexdigest()})

    def add_db(path: Path, arcname: str):
        target = temporary / f"db-{len(databases)}.sqlite3"
        _snapshot_database(path, target)
        if not target.exists():
            raise FileNotFoundError("备份期间数据库不可用，未生成备份包")
        if arcname == "state.db":
            prepare_workspace_snapshot(target)
        add_file(target, arcname, databases)
        target.unlink()

    add_db(primary, "state.db")
    for base in ("output", "input"):
        for path, relative in _archive_sources(facts[f"{base}_dir"]):
            if path.samefile(primary):
                continue
            name = f"{base}/{relative}"
            if path.suffix.casefold() in DB_SUFFIXES:
                add_db(path, name)
            else:
                add_file(path, name, files)
    manifest = json.dumps({
        "format": 3, "created": now.isoformat(), "primary": "state.db",
        "consistency": "per-database", "databases": databases, "files": files,
    }, ensure_ascii=False, indent=2).encode("utf-8")
    if len(manifest) > MAX_MANIFEST:
        raise ValueError("备份清单过大，请分开归档历史文件")
    archive.writestr(MANIFEST, manifest)
    archive.writestr(README, (
        "先停止所有写入再备份。每个数据库分别取得一致性快照，附件与各库的时间可能不同。\n"
        "在可信离线环境执行 python -m app.cli verify-backup 文件.zip --restore-to 新目录。\n"
        "本命令只在新目录还原核验过的文件，不切换运行中的服务。不要从未知来源恢复。\n"
        "停止网页和所有工作进程，保留原目录副本。把 state.db 映射至 database_path，"
        "将 input/、output/ 映射至对应目录。不要混入旧 WAL 或 SHM。核对记录与原文再启用。\n"
        "本包排除会话、限流状态、工作进程心跳、原始响应目录及小说临时运行配置。请重新登录。\n"
        "恢复会按摘要重绑受管原文。外部来源仍需人工核对，移动恢复目录后请重新绑定。\n"
        "本包包含源文件、学习历史及模型产物，请按敏感资料保管。请另行保留配置和运行日志。\n"
    ))
