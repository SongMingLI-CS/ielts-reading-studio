from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from ielts_novel.models import VocabularyItem
from ielts_novel.storage.atomic import atomic_write_text

_STORE_LOCK = threading.Lock()


class GlossaryStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.db_path, timeout=30)
        with _STORE_LOCK:
            self.connection.execute("PRAGMA busy_timeout=30000")
            self.connection.execute("PRAGMA journal_mode=WAL")
            self.connection.execute(
                """CREATE TABLE IF NOT EXISTS glossary (
                    lemma TEXT PRIMARY KEY,
                    payload TEXT NOT NULL
                )"""
            )
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS chapter_terms (chapter_id INTEGER, lemma TEXT, "
                "n INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(chapter_id, lemma))"
            )
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS glossary_baseline (lemma TEXT PRIMARY KEY, payload TEXT)"
            )
            self.connection.execute("CREATE INDEX IF NOT EXISTS terms_by_lemma ON chapter_terms(lemma)")
            self.connection.commit()

    def seen_except(self, chapter_id: int) -> set[str]:
        """Omit this chapter's own contributions, retaining older aggregate history."""
        rows = self.connection.execute(
            """SELECT g.lemma FROM glossary g
               WHERE NOT EXISTS (SELECT 1 FROM chapter_terms t
                                 WHERE t.chapter_id = ? AND t.lemma = g.lemma)
                  OR EXISTS (SELECT 1 FROM chapter_terms t
                             WHERE t.chapter_id <> ? AND t.lemma = g.lemma)
                  OR EXISTS (SELECT 1 FROM glossary_baseline b
                             WHERE b.lemma = g.lemma AND b.payload IS NOT NULL)""",
            (chapter_id, chapter_id),
        )
        return {row[0] for row in rows}

    def record_chapter(self, chapter_id: int, items: list[VocabularyItem]) -> None:
        """Replace one chapter's contributions in a single transaction.

        Historical aggregates lack chapter-level detail. Preserve each as a fixed
        baseline once, then calculate new contributions from the per-chapter ledger.
        """
        entries = {}
        counts = {}
        for item in items:
            entries[item.lemma] = item.model_dump_json()
            counts[item.lemma] = counts.get(item.lemma, 0) + 1
        db = self.connection
        with db:
            db.execute("BEGIN IMMEDIATE")
            affected = set(entries) | {row[0] for row in db.execute(
                "SELECT lemma FROM chapter_terms WHERE chapter_id=?", (chapter_id,)
            )}
            db.execute("DELETE FROM chapter_terms WHERE chapter_id=?", (chapter_id,))
            db.executemany(
                "INSERT INTO chapter_terms(chapter_id,lemma,n,payload) VALUES(?,?,?,?)",
                [(chapter_id, key, counts[key], value) for key, value in entries.items()],
            )
            for lemma in sorted(affected):
                db.execute(
                    "INSERT OR IGNORE INTO glossary_baseline(lemma,payload) "
                    "VALUES(?,(SELECT payload FROM glossary WHERE lemma=?))", (lemma, lemma),
                )
                raw = db.execute("SELECT payload FROM glossary_baseline WHERE lemma=?", (lemma,)).fetchone()[0]
                baseline = VocabularyItem.model_validate_json(raw) if raw else None
                rows = db.execute(
                    "SELECT chapter_id,n,payload FROM chapter_terms WHERE lemma=? ORDER BY chapter_id", (lemma,)
                ).fetchall()
                if not rows and baseline is None:
                    db.execute("DELETE FROM glossary WHERE lemma=?", (lemma,))
                    continue
                if rows:
                    item = VocabularyItem.model_validate_json(rows[-1][2])
                    first, last = rows[0][0], rows[-1][0]
                    total = sum(row[1] for row in rows)
                    if baseline:
                        total += baseline.occurrence_count
                        first = min(first, baseline.first_chapter or first)
                        last = max(last, baseline.last_chapter or last)
                    item = item.model_copy(update={
                        "first_chapter": first, "last_chapter": last, "occurrence_count": total,
                        "review_schedule": [first + 1, first + 3, first + 7],
                    })
                else:
                    item = baseline
                db.execute(
                    "INSERT INTO glossary(lemma,payload) VALUES(?,?) "
                    "ON CONFLICT(lemma) DO UPDATE SET payload=excluded.payload",
                    (lemma, item.model_dump_json()),
                )

    def record_occurrence(self, item: VocabularyItem, chapter_id: int) -> VocabularyItem:
        existing = self.get(item.lemma)
        if existing:
            item = existing.model_copy(update={
                "word": item.word,
                "meaning": item.meaning,
                "last_chapter": chapter_id,
                "occurrence_count": existing.occurrence_count + 1,
            })
        else:
            item = item.model_copy(update={
                "first_chapter": chapter_id,
                "last_chapter": chapter_id,
                "occurrence_count": 1,
                "review_schedule": [chapter_id + 1, chapter_id + 3, chapter_id + 7],
            })
        with self.connection:
            self.connection.execute(
                "INSERT INTO glossary(lemma,payload) VALUES(?,?) ON CONFLICT(lemma) DO UPDATE SET payload=excluded.payload",
                (item.lemma, item.model_dump_json()),
            )
        return item

    def get(self, lemma: str) -> VocabularyItem | None:
        row = self.connection.execute("SELECT payload FROM glossary WHERE lemma=?", (lemma,)).fetchone()
        return VocabularyItem.model_validate_json(row[0]) if row else None

    def all(self) -> list[VocabularyItem]:
        return [VocabularyItem.model_validate_json(row[0]) for row in self.connection.execute("SELECT payload FROM glossary ORDER BY lemma")]

    def export_json(self, path: str | Path) -> None:
        atomic_write_text(path, json.dumps([item.model_dump(mode="json") for item in self.all()], ensure_ascii=False, indent=2))

