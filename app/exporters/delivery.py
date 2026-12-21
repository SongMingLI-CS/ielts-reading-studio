"""Local export receipts. A file becomes downloadable only after the last write."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from app.storage.artifacts import ArtifactStore

RECEIPT = "studio-delivery.json"
LIMIT = 8 * 1024 * 1024
BLOCK = 128 * 1024


def linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def new_directory(output: Path, prefix: str) -> Path:
    root = output / "exports"
    root.mkdir(parents=True, exist_ok=True)
    if linked(root) or not root.is_dir() or prefix not in {"manual", "job"}:
        raise ValueError("导出目录不可用")
    directory = root / f"{prefix}-{uuid4().hex}"
    directory.mkdir()
    return directory


def _check_name(value: str) -> None:
    if (not isinstance(value, str) or value.casefold() == RECEIPT
            or not re.fullmatch(r"(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.(?:html|json|docx)", value)):
        raise ValueError("交付文件名无效")


def _entries(directory: Path, document: dict) -> dict[str, dict]:
    if (not isinstance(document, dict) or type(document.get("version")) is not int
            or document["version"] != 1 or document.get("batch") != directory.name
            or not isinstance(document.get("files"), list) or not document["files"]):
        raise ValueError("交付清单不完整")
    result, names = {}, set()
    for item in document["files"]:
        if not isinstance(item, dict):
            raise TypeError("交付条目无效")
        name = item.get("name")
        _check_name(name)
        if (name.casefold() in names or type(item.get("bytes")) is not int or item["bytes"] < 1
                or not isinstance(item.get("sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", item["sha256"])):
            raise ValueError("交付条目重复或缺少校验信息")
        names.add(name.casefold())
        result[name] = item
    return result


def register(directory: Path, paths: list[Path], *, job_id: str | None = None) -> None:
    """Commit only the paths returned by the exporter, never a directory scan."""
    receipt = directory / RECEIPT
    if (linked(directory.parent) or linked(directory) or linked(receipt) or receipt.exists()):
        raise ValueError("不能替换既有导出批次")
    rows = []
    for path in paths:
        name = path.relative_to(directory).as_posix()
        _check_name(name)
        if (linked(path) or not path.is_file() or any(linked(p) for p in path.parents
                if p.is_relative_to(directory)) or not path.resolve().is_relative_to(directory.resolve())):
            raise ValueError("交付文件位置无效")
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        rows.append({"name": name, "bytes": size, "sha256": checksum})
    document = {"version": 1, "batch": directory.name, "job_id": job_id, "files": rows}
    _entries(directory, document)
    if len(json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8")) + 1 > LIMIT:
        raise ValueError("交付清单过大，请分批导出")
    ArtifactStore(directory).write_json(RECEIPT, document)


def read_delivery(directory: Path) -> dict[str, dict]:
    receipt = directory / RECEIPT
    if (linked(directory.parent) or linked(directory) or linked(receipt)
            or not receipt.is_file() or receipt.stat().st_size > LIMIT):
        raise ValueError("缺少可信的交付清单，请重新导出")
    with receipt.open("rb") as source:
        raw = source.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("交付清单过大")
    return _entries(directory, json.loads(raw.decode("utf-8")))


def copy_verified(path: Path, entry: dict, target: BinaryIO) -> None:
    """Hash the exact bytes copied into the private download, in bounded memory."""
    checksum = hashlib.sha256()
    with path.open("rb") as source:
        remaining = entry["bytes"]
        while remaining:
            chunk = source.read(min(BLOCK, remaining))
            if not chunk:
                raise ValueError("交付文件不完整")
            checksum.update(chunk)
            target.write(chunk)
            remaining -= len(chunk)
        if source.read(1) or checksum.hexdigest() != entry["sha256"]:
            raise ValueError("交付文件已变化，请重新导出")
