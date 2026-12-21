"""Crash-safe, book-local accounting of provider responses."""

from __future__ import annotations

import json
import sqlite3
import warnings
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from ielts_novel.models import UsageRecord
from ielts_novel.storage.atomic import atomic_write_text


def read_receipt(row, chapter_id: int) -> UsageRecord | None:
    """Never generate a new timestamp or zero-token receipt for incomplete evidence."""
    if not isinstance(row, dict) or row.get("chapter_id") != chapter_id:
        return None
    if not all(row.get(k) for k in ("request_time", "model", "status")):
        return None
    if any(type(row.get(k)) is not int or row[k] < 0 for k in ("input_tokens", "output_tokens", "retry_count")):
        return None
    try:
        return UsageRecord.model_validate(row)
    except ValueError:
        return None


def _key(row):
    if not isinstance(row, dict):
        return None
    if isinstance(row.get("request_id"), str) and row["request_id"]:
        return ("id", row["request_id"])
    # Before request IDs, the exact timestamp plus all persisted call metadata
    # linked a checkpoint row to its report. Leave ambiguous history untouched.
    if not isinstance(row.get("request_time"), str):
        return None
    timestamp = row["request_time"].removesuffix("Z") + ("+00:00" if row["request_time"].endswith("Z") else "")
    return ("legacy", timestamp, json.dumps([row.get(k) for k in (
        "chapter_id", "model", "input_tokens", "output_tokens",
        "retry_count", "status", "error_type",
    )], sort_keys=True))


def write_usage(path: Path, records: list[UsageRecord]) -> None:
    """Serialize read/merge/replace across processes using the existing book database."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path.parent.parent / "state.sqlite3", timeout=30)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = {"input_tokens": 0, "output_tokens": 0, "requests": []}
        if path.exists():
            saved = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or not isinstance(saved.get("requests", []), list):
                raise ValueError("invalid usage report")
            current.update(saved)
        seen = {_key(row): row for row in current["requests"]}
        changed = not path.exists()
        for record in records:
            row = record.model_dump(mode="json", exclude={"request_id"} if not record.request_id else set())
            key = _key(row)
            if key in seen:
                if record.request_id and any(seen[key].get(k) != v for k, v in row.items()):
                    raise ValueError("conflicting provider receipts")
                continue
            seen[key] = row
            current["requests"].append(row)
            current["input_tokens"] += record.input_tokens
            current["output_tokens"] += record.output_tokens
            changed = True
        if changed:
            current["updated_at"] = datetime.now(UTC).isoformat()
            atomic_write_text(path, json.dumps(current, ensure_ascii=False, indent=2))


def reconcile_receipts(output: Path, chapter_id: int) -> None:
    """Recover the gap between an atomic raw response and the usage report.

    Process failed attempts and superseded model versions too. Older raw wrappers
    without call IDs may already have been billed via a checkpoint, so never
    infer another charge from them.
    """
    receipts = []
    # A previous version may have checkpointed a confirmed response without
    # publishing usage yet. Reconcile it before a new model replaces the file.
    for path in sorted((output / "chunk_checkpoints").glob(f"chapter_{chapter_id:04d}_chunk_[0-9]*.json")):
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            warnings.warn("Unreadable checkpoint. Usage may be incomplete.", RuntimeWarning, stacklevel=2)
            continue
        if not isinstance(saved, dict) or not isinstance(saved.get("chapter"), dict):
            continue
        if saved["chapter"].get("chapter_id") != chapter_id or not isinstance(saved.get("usage"), list):
            continue
        for row in saved["usage"]:
            receipt = read_receipt(row, chapter_id)
            if receipt is not None:
                receipts.append(receipt)
    for path in sorted((output / "raw_responses").glob(f"chapter_{chapter_id:04d}_*attempt_*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            warnings.warn("Unreadable saved response. Usage may be incomplete.", RuntimeWarning, stacklevel=2)
            continue
        if not isinstance(raw, dict) or not raw.get("request_id"):
            continue
        receipt = read_receipt(raw, chapter_id)
        if receipt is None:
            warnings.warn("Incomplete provider receipt. Usage is unknown.", RuntimeWarning, stacklevel=2)
            continue
        receipts.append(receipt)
    if receipts:
        write_usage(output / "reports" / "usage.json", receipts)
