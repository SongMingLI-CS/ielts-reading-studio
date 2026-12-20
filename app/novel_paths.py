"""Resolve the current book without modifying legacy or per-book artifacts."""

import json
import re
from pathlib import Path

from app.config import AppConfig


def current_novel_root(config: AppConfig) -> Path | None:
    root = config.output_dir / "context-novel"
    index = config.input_dir / "context-novel" / "books.json"
    if not index.exists():
        return root
    try:
        record = json.loads(index.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or not isinstance(record.get("books"), dict):
            return None
        books = record["books"]
        active = record.get("active")
        if not active and books:
            active = max(books, key=lambda name: str(books[name].get("imported_at") or ""))
        if (not isinstance(active, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", active)
                or active not in books or not isinstance(books[active], dict)):
            return None
        base = root.resolve()
        selected = (root / "books" / active).resolve()
        return selected if selected == base / "books" / active else None
    except (OSError, RuntimeError, ValueError, AttributeError):
        return None
