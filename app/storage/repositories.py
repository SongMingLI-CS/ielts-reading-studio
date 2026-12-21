from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from sqlalchemy import delete, func, insert, select, true, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError

from app.models import Corpus, GenerationUnit, SourceChapter, UnitStatus, UsageRecord

#: Corpus row that exists only to satisfy the `jobs.corpus_id` foreign key for
#: non-reading work (the context-novel component). It never appears in corpus lists.
SYSTEM_CORPUS_ID = "system-context-novel"

if TYPE_CHECKING:
    from app.writing.models import WritingEvaluationRecord

from .database import (
    Database,
    corpora,
    corpus_approvals,
    generation_units,
    jobs,
    practice_attempts,
    practice_versions,
    review_decisions,
    review_samples,
    source_chapters,
    stage_attempts,
    usage_records,
    vocabulary_marks,
    vocabulary_reviews,
    writing_evaluations,
)
from .lease import checked_write, current_job_id

RUNNING_RECOVERY_STATUSES: dict[UnitStatus, UnitStatus] = {
    UnitStatus.AUTHOR_GENERATING: UnitStatus.INDEXED,
    UnitStatus.PASSAGE_REVIEWING: UnitStatus.AUTHOR_REVISION_REQUIRED,
    UnitStatus.EXAMINER_GENERATING: UnitStatus.AUTHOR_REVISION_REQUIRED,
    UnitStatus.VALIDATING: UnitStatus.AUTHOR_REVISION_REQUIRED,
    UnitStatus.EXAMINER_REVISION_REQUIRED: UnitStatus.AUTHOR_REVISION_REQUIRED,
}

_TERMINAL_JOBS = ("completed", "completed_with_errors", "failed", "cancelled")
_STARTABLE = (UnitStatus.INDEXED, UnitStatus.FAILED, UnitStatus.AUTHOR_REVISION_REQUIRED, UnitStatus.PAUSED)


def _payload(model: Any) -> str:
    return json.dumps(_json_value(model), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def package_digest(package: BaseModel) -> str:
    return hashlib.sha256(_payload(package).encode("utf-8")).hexdigest()


def _remember_package(connection, package: BaseModel) -> str:
    encoded = _payload(package)
    version = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    connection.execute(sqlite_insert(practice_versions).values(
        digest=version, unit_id=package.unit.id, package=encoded,
    ).on_conflict_do_nothing(index_elements=[practice_versions.c.digest]))
    return version


def _json_value(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return value


def _model(row: RowMapping, model_type: type[Corpus | GenerationUnit | SourceChapter | UsageRecord]):
    return model_type.model_validate_json(row["payload"])


@dataclass(frozen=True)
class StageAttempt:
    id: str
    unit_id: str
    job_id: str | None
    stage: str
    attempt: int
    status: str
    cache_key: str | None
    payload: Any
    artifact_path: str | None
    error: str | None


def _stage_attempt(row: RowMapping) -> StageAttempt:
    return StageAttempt(
        id=row["id"], unit_id=row["unit_id"], job_id=row["job_id"], stage=row["stage"],
        attempt=row["attempt"], status=row["status"], cache_key=row["cache_key"],
        payload=json.loads(row["payload"]), artifact_path=row["artifact_path"], error=row["error"],
    )


def _practice_attempt(row: RowMapping) -> dict[str, Any]:
    return {
        "id": row["id"],
        "unit_id": row["unit_id"],
        "status": row["status"],
        "score": row["score"],
        "total": row["total"],
        "payload": json.loads(row["payload"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class PackageUnavailable(ValueError):
    """A reviewed package was rejected or replaced."""


def review_blocks(sample, version: str | None = None) -> bool:
    if not sample:
        return False
    if sample["status"] == "failed":
        return True
    prior = json.loads(sample["payload"] or "{}").get("package_version")
    return bool(version and prior and version != prior)


def _check_review(connection, unit_id: str, version: str | None) -> None:
    row = connection.execute(select(review_samples).where(
        review_samples.c.unit_id == unit_id
    )).mappings().first()
    if review_blocks(row, version):
        raise PackageUnavailable("题包需返工或已更新，请复核后继续")


class CapacityExceeded(RuntimeError):
    pass


# Bound the amount of package text and the number of SQLite variables per read.
PACKAGE_READ_BATCH_SIZE = 96


@dataclass(frozen=True)
class _PackageReads:
    units: dict[str, GenerationUnit | None]
    samples: dict[str, dict[str, Any] | None]
    versions: dict[tuple[str, str], str | None]


class Repository:
    """Transactional access to resumable corpus and generation state."""

    def __init__(self, database: Database):
        self.database = database
        self._package_reads: ContextVar[_PackageReads | None] = ContextVar("package_reads", default=None)

    @contextmanager
    def package_reads(self, keys: Sequence[tuple[str, str]], *, with_units: bool = False):
        """Prefetch one read-only batch. An empty version means the current edition.

        Existing loaders keep checking quality, ownership, hashes and missing files.
        Lookup misses are local to this context, never shared between requests.
        """
        if len(keys) > PACKAGE_READ_BATCH_SIZE:
            raise ValueError("package read batch too large")
        if not keys:
            yield
            return
        units: dict[str, GenerationUnit | None] = {}
        samples: dict[str, dict[str, Any] | None] = {}
        versions: dict[tuple[str, str], str | None] = {}
        with self.database.engine.connect() as connection:
            if with_units:
                units = dict.fromkeys(uid for uid, _ in keys)
                rows = connection.execute(select(generation_units.c.id, generation_units.c.payload)
                                          .where(generation_units.c.id.in_(units))).mappings()
                units.update((row["id"], _model(row, GenerationUnit)) for row in rows)
            for uid, version in keys:
                if with_units and (units[uid] is None or units[uid].status != UnitStatus.COMPLETED):
                    continue
                if version:
                    versions[uid, version] = None
                else:
                    samples[uid] = None
            if samples:
                rows = connection.execute(select(review_samples)
                                          .where(review_samples.c.unit_id.in_(samples))).mappings()
                for row in rows:
                    uid = row["unit_id"]
                    samples[uid] = dict(row)
                    try:
                        active = json.loads(row["payload"]).get("active_revision")
                    except (AttributeError, TypeError, ValueError):
                        # The regular loader handles invalid review metadata per unit.
                        continue
                    if isinstance(active, str) and active:
                        versions[uid, active] = None
            if versions:
                # Digest is the primary key. Check the pair before making a row available.
                rows = connection.execute(select(practice_versions).where(
                    practice_versions.c.digest.in_({digest for _, digest in versions})
                )).mappings()
                for row in rows:
                    key = row["unit_id"], row["digest"]
                    if key in versions:
                        versions[key] = row["package"]
        token = self._package_reads.set(_PackageReads(units, samples, versions))
        try:
            yield
        finally:
            self._package_reads.reset(token)

    def add_writing_evaluation(self, record: WritingEvaluationRecord) -> None:
        """Persist one complete writing request/result audit record atomically."""
        response = record.response
        with checked_write(self.database) as connection:
            connection.execute(
                insert(writing_evaluations).values(
                    id=response.id,
                    task_type=response.task_type.value,
                    model=record.model,
                    prompt_version=record.prompt_version,
                    payload=_payload(record),
                    created_at=response.created_at,
                )
            )

    def get_writing_evaluation(self, evaluation_id: str) -> dict[str, Any] | None:
        with self.database.engine.connect() as connection:
            row = connection.execute(
                select(writing_evaluations).where(writing_evaluations.c.id == evaluation_id)
            ).mappings().one_or_none()
        return json.loads(row["payload"]) if row is not None else None

    def add_corpus(self, corpus: Corpus) -> None:
        values = {
            "id": corpus.id,
            "name": corpus.name,
            "source_path": corpus.source_path,
            "source_hash": corpus.source_hash,
            "format": corpus.format,
            "encoding": corpus.encoding,
            "chapter_count": corpus.chapter_count,
            "payload": _payload(corpus),
            "created_at": corpus.created_at,
        }
        statement = sqlite_insert(corpora).values(**values)
        # Re-importing the same bytes is a legitimate way to repair a stale
        # source path, so the row is refreshed instead of failing on the key.
        statement = statement.on_conflict_do_update(
            index_elements=[corpora.c.id],
            set_={
                "name": corpus.name,
                "source_path": corpus.source_path,
                "source_hash": corpus.source_hash,
                "format": corpus.format,
                "encoding": corpus.encoding,
                "chapter_count": corpus.chapter_count,
                "payload": _payload(corpus),
            },
        )
        with checked_write(self.database) as connection:
            connection.execute(statement)

    def get_corpus(self, corpus_id: str) -> Corpus | None:
        with self.database.engine.connect() as connection:
            row = connection.execute(select(corpora).where(corpora.c.id == corpus_id)).mappings().one_or_none()
        return _model(row, Corpus) if row is not None else None

    def list_corpora(self) -> list[Corpus]:
        with self.database.engine.connect() as connection:
            rows = connection.execute(
                select(corpora)
                .where(corpora.c.id != SYSTEM_CORPUS_ID)
                .order_by(corpora.c.created_at.desc())
            ).mappings()
            return [_model(row, Corpus) for row in rows]

    def add_source_chapter(self, corpus_id: str, chapter: SourceChapter) -> None:
        with checked_write(self.database) as connection:
            connection.execute(
                insert(source_chapters).values(
                    id=chapter.id,
                    corpus_id=corpus_id,
                    ordinal=chapter.ordinal,
                    payload=_payload(chapter),
                )
            )

    def get_source_chapter(self, chapter_id: str) -> SourceChapter | None:
        with self.database.engine.connect() as connection:
            row = connection.execute(select(source_chapters).where(source_chapters.c.id == chapter_id)).mappings().one_or_none()
        return _model(row, SourceChapter) if row is not None else None

    def list_source_chapters(
        self,
        corpus_id: str,
        *,
        offset: int = 0,
        limit: int | None = None,
    ) -> list[SourceChapter]:
        statement = (
            select(source_chapters)
            .where(source_chapters.c.corpus_id == corpus_id)
            .order_by(source_chapters.c.ordinal)
            .offset(max(0, offset))
        )
        if limit is not None:
            statement = statement.limit(max(0, limit))
        with self.database.engine.connect() as connection:
            rows = connection.execute(statement).mappings()
            return [_model(row, SourceChapter) for row in rows]

    def list_vocabulary_marks(self) -> dict[str, str]:
        """word (casefolded) -> status."""
        with self.database.engine.connect() as connection:
            rows = connection.execute(select(vocabulary_marks)).mappings()
            return {row["word"]: row["status"] for row in rows}

    def set_vocabulary_mark(self, word: str, status: str) -> None:
        key = word.strip().casefold()
        if not key:
            return
        statement = sqlite_insert(vocabulary_marks).values(
            word=key, status=status, payload="{}"
        )
        statement = statement.on_conflict_do_update(
            index_elements=[vocabulary_marks.c.word],
            set_={"status": status, "updated_at": func.now()},
        )
        with checked_write(self.database) as connection:
            connection.execute(statement)

    def clear_vocabulary_mark(self, word: str) -> None:
        key = word.strip().casefold()
        if not key:
            return
        with checked_write(self.database) as connection:
            connection.execute(
                delete(vocabulary_marks).where(vocabulary_marks.c.word == key)
            )

    # ---------- 抽样审阅 ----------

    def upsert_review_samples(
        self, rows: list[dict[str, Any]], *, job_id: str | None = None
    ) -> int:
        """把抽中的单元放进审阅队列；已审过的记录保留决定，只刷新任务关联。"""
        if not rows:
            return 0
        written = 0
        with checked_write(self.database) as connection:
            for row in rows:
                statement = sqlite_insert(review_samples).values(
                    unit_id=row["unit_id"],
                    job_id=job_id or row.get("job_id"),
                    status=row.get("status", "pending"),
                    decision=row.get("decision"),
                    payload=json.dumps(row.get("payload", {}), ensure_ascii=False),
                )
                statement = statement.on_conflict_do_update(
                    index_elements=[review_samples.c.unit_id],
                    set_={
                        "job_id": job_id or row.get("job_id"),
                        "updated_at": func.now(),
                    },
                )
                connection.execute(statement)
                written += 1
        return written

    def list_review_samples(self, status: str | None = None) -> list[dict[str, Any]]:
        statement = select(review_samples).order_by(review_samples.c.updated_at.desc())
        if status:
            statement = statement.where(review_samples.c.status == status)
        with self.database.engine.connect() as connection:
            return [dict(row) for row in connection.execute(statement).mappings()]

    def get_review_sample(self, unit_id: str) -> dict[str, Any] | None:
        reads = self._package_reads.get()
        if reads is not None and unit_id in reads.samples:
            row = reads.samples[unit_id]
            return dict(row) if row is not None else None
        with self.database.engine.connect() as connection:
            row = connection.execute(
                select(review_samples).where(review_samples.c.unit_id == unit_id)
            ).mappings().first()
        return dict(row) if row else None

    def decide_review_sample(
        self, unit_id: str, *, status: str, decision: str, note: str = "", package
    ) -> bool:
        with checked_write(self.database) as connection:
            version = _remember_package(connection, package)
            row = connection.execute(
                select(review_samples).where(review_samples.c.unit_id == unit_id)
            ).mappings().first()
            if row is None:
                raise KeyError("Review sample no longer exists")
            payload = json.loads(row["payload"] or "{}")
            if payload.get("active_revision") and payload["active_revision"] != version:
                raise PackageUnavailable("修订稿已变化，请刷新后复核")
            payload.update(note=note, package_version=version)
            connection.execute(insert(review_decisions).values(
                unit_id=unit_id, version=version, decision=decision, note=note,
            ))
            connection.execute(
                update(review_samples)
                .where(review_samples.c.unit_id == unit_id)
                .values(status=status, decision=decision, payload=_payload(payload), updated_at=func.now())
            )
        return True

    def rejected_units(self) -> list[GenerationUnit]:
        with self.database.engine.connect() as connection:
            rows = connection.execute(select(generation_units.c.payload).where(
                generation_units.c.status == UnitStatus.NEEDS_REVIEW.value,
            ).order_by(generation_units.c.corpus_id, generation_units.c.ordinal))
            return [GenerationUnit.model_validate_json(row.payload) for row in rows]

    def revision_material(self, unit_id: str) -> dict[str, Any]:
        """Recover only validated stage objects. Never expose provider response logs."""
        with self.database.engine.connect() as connection:
            rows = connection.execute(select(
                stage_attempts.c.stage, stage_attempts.c.payload
            ).where(
                stage_attempts.c.unit_id == unit_id,
                stage_attempts.c.status == "completed",
            ).order_by(stage_attempts.c.created_at, stage_attempts.c.attempt, stage_attempts.c.stage))
            fields: dict[str, Any] = {"source_brief": {}, "passage": {}, "question_groups": []}
            for stage, raw in rows:
                if stage == "author_brief":
                    fields["source_brief"] = json.loads(raw)
                elif stage.startswith("author_passage"):
                    fields["passage"] = json.loads(raw)
                elif stage.startswith("examiner_assessment"):
                    fields["question_groups"] = json.loads(raw).get("question_groups", [])
        return fields

    def revised_versions(self) -> dict[str, str]:
        with self.database.engine.connect() as connection:
            rows = connection.execute(select(
                review_samples.c.unit_id, func.json_extract(review_samples.c.payload, "$.active_revision")
            ).where(func.json_valid(review_samples.c.payload) == 1))
            return {uid: version for uid, version in rows if version}

    def save_revision(self, unit: GenerationUnit, previous, candidate, note: str) -> str:
        """Atomically switch to an immutable, still quarantined manual edition."""
        with checked_write(self.database) as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            current = connection.execute(select(generation_units).where(
                generation_units.c.id == unit.id,
            )).mappings().one_or_none()
            if not current or GenerationUnit.model_validate_json(current["payload"]) != unit:
                raise PackageUnavailable("单元状态已改变")
            row = connection.execute(select(review_samples).where(
                review_samples.c.unit_id == unit.id,
            )).mappings().first()
            payload = json.loads(row["payload"]) if row else {}
            if unit.status == UnitStatus.COMPLETED:
                if not row or row["status"] != "failed" or previous is None:
                    raise PackageUnavailable("请先标记为需返工")
                original = _remember_package(connection, previous)
                if payload.get("active_revision", original) != original:
                    raise PackageUnavailable("前一版已变化")
                # Preserve the best available pre-edit edition for legacy attempts
                # without asserting that it was their original grading key.
                connection.execute(update(practice_attempts).where(
                    practice_attempts.c.unit_id == unit.id,
                    func.json_extract(practice_attempts.c.payload, "$.package_version").is_(None),
                ).values(payload=func.json_set(
                    practice_attempts.c.payload, "$.package_version", original, "$.legacy_snapshot", 1
                )))
            elif unit.status == UnitStatus.NEEDS_REVIEW:
                connection.execute(update(generation_units).where(
                    generation_units.c.id == unit.id,
                ).values(status=UnitStatus.COMPLETED.value, payload=_payload(candidate.unit), updated_at=func.now()))
            else:
                raise PackageUnavailable("当前单元不能修订")
            version = _remember_package(connection, candidate)
            payload.update(note=note, active_revision=version, package_version=version, reason="manual revision")
            details = {"status": "failed", "decision": "revise", "payload": _payload(payload)}
            statement = sqlite_insert(review_samples).values(
                unit_id=unit.id, job_id=current["job_id"], **details
            )
            connection.execute(statement.on_conflict_do_update(
                index_elements=[review_samples.c.unit_id], set_={**details, "updated_at": func.now()}
            ))
            connection.execute(insert(review_decisions).values(
                unit_id=unit.id, version=version, decision="revise", note=note,
            ))
        return version

    def review_history(self, unit_id: str) -> list[dict[str, Any]]:
        with self.database.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(review_decisions).where(
                review_decisions.c.unit_id == unit_id
            ).order_by(review_decisions.c.id)).mappings()]

    def practice_snapshot(self, unit_id: str, version: str) -> str:
        reads = self._package_reads.get()
        if reads is not None and (unit_id, version) in reads.versions:
            encoded = reads.versions[unit_id, version]
        else:
            with self.database.engine.connect() as connection:
                encoded = connection.scalar(select(practice_versions.c.package).where(
                    practice_versions.c.digest == version, practice_versions.c.unit_id == unit_id
                ))
        if not encoded or hashlib.sha256(encoded.encode("utf-8")).hexdigest() != version:
            raise PackageUnavailable("原题包快照缺失或损坏，请从已验证的备份恢复")
        return encoded

    # ---------- 词汇复习（SRS） ----------

    def list_vocabulary_reviews(self) -> dict[str, dict[str, Any]]:
        with self.database.engine.connect() as connection:
            rows = connection.execute(select(vocabulary_reviews)).mappings()
            return {row["word"]: dict(row) for row in rows}

    def get_vocabulary_review(self, word: str) -> dict[str, Any] | None:
        key = word.strip().casefold()
        with self.database.engine.connect() as connection:
            row = connection.execute(
                select(vocabulary_reviews).where(vocabulary_reviews.c.word == key)
            ).mappings().first()
        return dict(row) if row else None

    def change_vocabulary_review(self, word: str, change) -> dict | None:
        """Apply one scheduling decision to the latest row under SQLite's write lock."""
        key = word.strip().casefold()
        if not key:
            raise ValueError("Missing review word")
        with self.database.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            match = vocabulary_reviews.c.word == key
            row = connection.execute(select(vocabulary_reviews).where(match)).mappings().first()
            state = dict(row) if row else None
            result = change(state)
            if result is state:
                return result
            if result is None:
                connection.execute(delete(vocabulary_reviews).where(match))
            else:
                fields = {name: result[name] for name in ("box", "due_at", "seen", "lapses")}
                statement = sqlite_insert(vocabulary_reviews).values(word=key, **fields, payload="{}")
                connection.execute(statement.on_conflict_do_update(
                    index_elements=[vocabulary_reviews.c.word],
                    set_={**fields, "updated_at": func.now()},
                ))
            return result

    def upsert_vocabulary_review(
        self,
        word: str,
        *,
        box: int,
        due_at: dt.datetime,
        seen: int,
        lapses: int,
    ) -> None:
        key = word.strip().casefold()
        if not key:
            return
        statement = sqlite_insert(vocabulary_reviews).values(
            word=key, box=box, due_at=due_at, seen=seen, lapses=lapses, payload="{}"
        )
        statement = statement.on_conflict_do_update(
            index_elements=[vocabulary_reviews.c.word],
            set_={
                "box": box,
                "due_at": due_at,
                "seen": seen,
                "lapses": lapses,
                "updated_at": func.now(),
            },
        )
        with checked_write(self.database) as connection:
            connection.execute(statement)

    def clear_vocabulary_review(self, word: str) -> None:
        key = word.strip().casefold()
        with checked_write(self.database) as connection:
            connection.execute(
                delete(vocabulary_reviews).where(vocabulary_reviews.c.word == key)
            )

    def delete_corpus(self, corpus_id: str) -> dict[str, int]:
        """Remove a corpus and every row derived from it, in foreign-key order."""
        with checked_write(self.database) as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            active = connection.scalar(select(jobs.c.id).where(
                jobs.c.corpus_id == corpus_id,
                jobs.c.status.in_(("queued", "running", "paused", "blocked")),
            ).limit(1))
            running = connection.scalar(select(generation_units.c.id).where(
                generation_units.c.corpus_id == corpus_id,
                generation_units.c.status.in_([status.value for status in RUNNING_RECOVERY_STATUSES]),
            ).limit(1))
            if active or running:
                raise PermissionError("任务进行中，请完成或取消后再删除")
            unit_ids = list(
                connection.execute(
                    select(generation_units.c.id).where(
                        generation_units.c.corpus_id == corpus_id
                    )
                ).scalars()
            )
            counts: dict[str, int] = {"units": len(unit_ids)}
            for table in (
                practice_attempts, practice_versions, review_decisions,
                usage_records, stage_attempts, review_samples,
            ):
                if unit_ids:
                    counts[table.name] = connection.execute(
                        delete(table).where(table.c.unit_id.in_(unit_ids))
                    ).rowcount
                else:
                    counts[table.name] = 0
            counts["chapters"] = connection.execute(
                delete(source_chapters).where(source_chapters.c.corpus_id == corpus_id)
            ).rowcount
            counts["units"] = connection.execute(
                delete(generation_units).where(generation_units.c.corpus_id == corpus_id)
            ).rowcount
            counts["jobs"] = connection.execute(
                delete(jobs).where(jobs.c.corpus_id == corpus_id)
            ).rowcount
            counts["approvals"] = connection.execute(
                delete(corpus_approvals).where(
                    corpus_approvals.c.corpus_id == corpus_id
                )
            ).rowcount
            counts["corpora"] = connection.execute(
                delete(corpora).where(corpora.c.id == corpus_id)
            ).rowcount
        return counts

    def list_jobs(self, corpus_id: str | None = None) -> list[dict[str, Any]]:
        statement = select(jobs).order_by(jobs.c.created_at.desc())
        if corpus_id is not None:
            statement = statement.where(jobs.c.corpus_id == corpus_id)
        with self.database.engine.connect() as connection:
            rows = connection.execute(statement).mappings()
            return [
                {
                    "id": row["id"],
                    "corpus_id": row["corpus_id"],
                    "status": row["status"],
                    "kind": row["kind"],
                    "attempts": row["attempts"],
                    "error_code": row["error_code"],
                    "payload": json.loads(row["payload"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in rows
            ]

    def add_unit(self, unit: GenerationUnit, *, job_id: str | None = None, ordinal: int | None = None) -> None:
        with checked_write(self.database) as connection:
            connection.execute(
                insert(generation_units).values(
                    id=unit.id,
                    corpus_id=unit.corpus_id,
                    job_id=job_id,
                    ordinal=ordinal,
                    status=unit.status.value,
                    payload=_payload(unit),
                )
            )

    def add_units(self, units: Sequence[GenerationUnit], *, job_id: str | None = None) -> None:
        """Insert one batch of planned units in a single transaction."""
        if not units:
            return
        rows = [
            {
                "id": unit.id,
                "corpus_id": unit.corpus_id,
                "job_id": job_id,
                "ordinal": unit.ordinal,
                "status": unit.status.value,
                "payload": _payload(unit),
            }
            for unit in units
        ]
        with checked_write(self.database) as connection:
            connection.execute(insert(generation_units), rows)

    def add_source_chapters(self, corpus_id: str, chapters: Sequence[SourceChapter]) -> None:
        """Insert one batch of chapters in a single transaction."""
        if not chapters:
            return
        rows = [
            {
                "id": chapter.id,
                "corpus_id": corpus_id,
                "ordinal": chapter.ordinal,
                "payload": _payload(chapter),
            }
            for chapter in chapters
        ]
        with checked_write(self.database) as connection:
            connection.execute(insert(source_chapters), rows)

    def replace_corpus_index(
        self,
        corpus: Corpus,
        chapters: Sequence[SourceChapter],
        units: Sequence[GenerationUnit],
        *,
        create: bool = False,
    ) -> None:
        """Commit a full new index or update a still-editable index atomically."""
        chapter_rows = [
            {
                "id": chapter.id,
                "corpus_id": corpus.id,
                "ordinal": chapter.ordinal,
                "payload": _payload(chapter),
            }
            for chapter in chapters
        ]
        unit_rows = [
            {
                "id": unit.id,
                "corpus_id": unit.corpus_id,
                "job_id": None,
                "ordinal": unit.ordinal,
                "status": unit.status.value,
                "payload": _payload(unit),
            }
            for unit in units
        ]
        with checked_write(self.database) as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            if create:
                connection.execute(insert(corpora).values(
                    id=corpus.id, name=corpus.name, source_path=corpus.source_path,
                    source_hash=corpus.source_hash, format=corpus.format, encoding=corpus.encoding,
                    chapter_count=corpus.chapter_count, payload=_payload(corpus), created_at=corpus.created_at,
                ))
            else:
                frozen = (
                    connection.scalar(select(jobs.c.id).where(jobs.c.corpus_id == corpus.id).limit(1))
                    or connection.scalar(select(corpus_approvals.c.id).where(
                        corpus_approvals.c.corpus_id == corpus.id
                    ).limit(1))
                    or connection.scalar(select(generation_units.c.id).where(
                        generation_units.c.corpus_id == corpus.id,
                        generation_units.c.status != UnitStatus.INDEXED.value,
                    ).limit(1))
                    or connection.scalar(select(stage_attempts.c.id).join(
                        generation_units, stage_attempts.c.unit_id == generation_units.c.id
                    ).where(generation_units.c.corpus_id == corpus.id).limit(1))
                )
                if frozen:
                    raise PermissionError("已有生成任务或历史记录，请刷新后核对章节边界")
                connection.execute(delete(generation_units).where(generation_units.c.corpus_id == corpus.id))
                connection.execute(delete(source_chapters).where(source_chapters.c.corpus_id == corpus.id))
                result = connection.execute(
                    update(corpora)
                    .where(corpora.c.id == corpus.id, corpora.c.source_hash == corpus.source_hash)
                    .values(chapter_count=corpus.chapter_count, payload=_payload(corpus))
                )
                if result.rowcount != 1:
                    raise KeyError("语料已变化或已删除")
            if chapter_rows:
                connection.execute(insert(source_chapters), chapter_rows)
            if unit_rows:
                connection.execute(insert(generation_units), unit_rows)

    def count_source_chapters(self, corpus_id: str) -> int:
        with self.database.engine.connect() as connection:
            return connection.execute(
                select(func.count()).select_from(source_chapters).where(source_chapters.c.corpus_id == corpus_id)
            ).scalar_one()

    def list_units(self, corpus_id: str) -> list[GenerationUnit]:
        with self.database.engine.connect() as connection:
            rows = connection.execute(
                select(generation_units)
                .where(generation_units.c.corpus_id == corpus_id)
                .order_by(generation_units.c.ordinal)
            ).mappings()
            return [_model(row, GenerationUnit) for row in rows]

    def completed_library(self) -> list[tuple[Corpus, GenerationUnit]]:
        """Get public completed units in library order with two bounded queries."""
        with self.database.engine.connect() as connection:
            books = connection.execute(
                select(corpora.c.id, corpora.c.payload)
                .where(corpora.c.id != SYSTEM_CORPUS_ID)
                .order_by(corpora.c.created_at.desc(), corpora.c.id)
            ).mappings()
            by_book = {row["id"]: _model(row, Corpus) for row in books}
            units = connection.execute(
                select(generation_units.c.corpus_id, generation_units.c.payload)
                .where(
                    generation_units.c.corpus_id != SYSTEM_CORPUS_ID,
                    generation_units.c.status == UnitStatus.COMPLETED.value,
                )
                .order_by(generation_units.c.corpus_id, generation_units.c.ordinal, generation_units.c.id)
            ).mappings()
            grouped: dict[str, list[GenerationUnit]] = {}
            for row in units:
                grouped.setdefault(row["corpus_id"], []).append(_model(row, GenerationUnit))
            return [
                (book, unit)
                for key, book in by_book.items()
                for unit in grouped.get(key, ())
            ]

    def corpus_count(self) -> int:
        with self.database.engine.connect() as connection:
            return connection.scalar(
                select(func.count()).select_from(corpora).where(corpora.c.id != SYSTEM_CORPUS_ID)
            ) or 0

    def completed_ids(self) -> list[str]:
        with self.database.engine.connect() as connection:
            return list(connection.scalars(select(generation_units.c.id).where(
                generation_units.c.status == UnitStatus.COMPLETED.value
            ).order_by(generation_units.c.id)))

    def list_job_units(self, job_id: str, *, current_only: bool = False) -> list[GenerationUnit]:
        """Read live and released members in one snapshot. Only live rows can be retried."""
        query = select(generation_units.c.payload).where(generation_units.c.job_id == job_id)
        if not current_only:
            released = func.json_each(jobs.c.payload, "$.released_units").table_valued("value")
            query = query.union_all(
                select(released.c.value).select_from(jobs.join(released, true())).where(
                    jobs.c.id == job_id, jobs.c.status.in_(_TERMINAL_JOBS),
                )
            )
        with self.database.engine.connect() as connection:
            members = [GenerationUnit.model_validate_json(raw) for raw in connection.scalars(query)]
        return sorted(members, key=lambda unit: unit.ordinal)

    def latest_unit_errors(self, job_id: str, *, limit: int = 20) -> dict[str, dict[str, Any]]:
        """失败单元的最后一条阶段错误（一个单元一条）。

        任务页只列「单元 / 状态」，看不出哪一步、错在哪；阶段错误本来就记在
        ``stage_attempts.error`` 里，把它读出来才能解释失败。
        """

        with self.database.engine.connect() as connection:
            rows = connection.execute(
                select(
                    stage_attempts.c.unit_id,
                    stage_attempts.c.stage,
                    stage_attempts.c.attempt,
                    stage_attempts.c.error,
                    stage_attempts.c.updated_at,
                )
                .where(
                    stage_attempts.c.job_id == job_id,
                    stage_attempts.c.error.is_not(None),
                )
                .order_by(stage_attempts.c.updated_at.desc())
                .limit(limit)
            ).mappings()
            # 先到先得：按时间倒序取，每个单元保留最新的一条。
            latest: dict[str, dict[str, Any]] = {}
            for row in rows:
                latest.setdefault(row["unit_id"], dict(row))
            return latest

    def assign_units_to_job(self, unit_ids: Sequence[str], job_id: str) -> int:
        if not unit_ids:
            return 0
        with checked_write(self.database) as connection:
            result = connection.execute(
                update(generation_units)
                .where(generation_units.c.id.in_(unit_ids))
                .values(job_id=job_id, updated_at=func.now())
            )
        return result.rowcount

    def get_unit(self, unit_id: str) -> GenerationUnit | None:
        reads = self._package_reads.get()
        if reads is not None and unit_id in reads.units:
            return reads.units[unit_id]
        with self.database.engine.connect() as connection:
            row = connection.execute(select(generation_units).where(generation_units.c.id == unit_id)).mappings().one_or_none()
        return _model(row, GenerationUnit) if row is not None else None

    def update_indexed_unit(self, unit: GenerationUnit) -> bool:
        """Replace immutable generation settings only before a unit has started."""
        with checked_write(self.database) as connection:
            result = connection.execute(
                update(generation_units)
                .where(
                    generation_units.c.id == unit.id,
                    generation_units.c.status == UnitStatus.INDEXED.value,
                )
                .values(payload=_payload(unit), updated_at=func.now())
            )
        return result.rowcount == 1

    def transition(self, unit_id: str, expected: UnitStatus, target: UnitStatus) -> bool:
        """Atomically move a unit only when it is still in ``expected`` status."""
        with checked_write(self.database) as connection:
            result = connection.execute(
                update(generation_units)
                .where(
                    generation_units.c.id == unit_id,
                    generation_units.c.status == expected.value,
                )
                .values(
                    status=target.value,
                    payload=func.json_set(generation_units.c.payload, "$.status", target.value),
                    updated_at=func.now(),
                )
            )
            return result.rowcount == 1

    @staticmethod
    def rewind(connection, job_id: str | None) -> list[str]:
        """Rewind exactly one owner, or only unassigned manual work."""
        recovered = []
        for interrupted, resumable in RUNNING_RECOVERY_STATUSES.items():
            query = (
                update(generation_units)
                .where(generation_units.c.job_id == job_id, generation_units.c.status == interrupted.value)
                .values(
                    status=resumable.value,
                    payload=func.json_set(generation_units.c.payload, "$.status", resumable.value),
                    updated_at=func.now(),
                )
                .returning(generation_units.c.id)
            )
            recovered.extend(connection.execute(query).scalars())
        return sorted(recovered)

    def recover_interrupted_units(self, job_id: str | None = None) -> list[str]:
        with checked_write(self.database) as connection:
            if job_id is not None:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                active = connection.execute(select(jobs.c.id).where(
                    jobs.c.id == job_id, jobs.c.worker_id.is_not(None)
                )).first()
                if active:
                    raise ValueError("Cannot recover a leased job")
            return self.rewind(connection, job_id)

    def add_usage_record(self, unit_id: str, usage: UsageRecord, *, job_id: str | None = None) -> None:
        with checked_write(self.database) as connection:
            connection.execute(
                insert(usage_records).values(
                    unit_id=unit_id,
                    job_id=job_id,
                    stage=usage.stage,
                    payload=_payload(usage),
                )
            )

    def list_job_usage_records(self, job_id: str) -> list[UsageRecord]:
        with self.database.engine.connect() as connection:
            rows = connection.execute(
                select(usage_records)
                .where(usage_records.c.job_id == job_id)
                .order_by(usage_records.c.id)
            ).mappings()
            return [_model(row, UsageRecord) for row in rows]

    def list_usage_records(self, unit_id: str) -> list[UsageRecord]:
        with self.database.engine.connect() as connection:
            rows: Iterable[RowMapping] = connection.execute(
                select(usage_records)
                .where(usage_records.c.unit_id == unit_id)
                .order_by(usage_records.c.id)
            ).mappings()
            return [_model(row, UsageRecord) for row in rows]

    def save_practice_attempt(
        self,
        attempt_id: str,
        unit_id: str,
        *,
        status: str,
        payload: dict[str, Any],
        score: int | None = None,
        total: int | None = None,
    ) -> None:
        values = {
            "id": attempt_id,
            "unit_id": unit_id,
            "status": status,
            "score": score,
            "total": total,
            "payload": _payload(payload),
            "updated_at": dt.datetime.now(dt.UTC),
        }
        statement = sqlite_insert(practice_attempts).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=[practice_attempts.c.id],
            set_={
                "status": status,
                "score": score,
                "total": total,
                "payload": _payload(payload),
                "updated_at": statement.excluded.updated_at,
            },
        )
        with checked_write(self.database) as connection:
            connection.execute(statement)

    def mutate_practice_attempt(self, attempt_id: str, unit_id: str, change, *, package):
        """Serialize attempt transitions, including deadline and revision checks.

        SQLite's write reservation is acquired before reading; competing workers
        cannot both accept the same revision. Snapshot and attempt commit together.
        """
        with self.database.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                row = connection.execute(select(practice_attempts).where(
                    practice_attempts.c.id == attempt_id
                )).mappings().one_or_none()
                current = _practice_attempt(row) if row is not None else None
                version = (current or {}).get("payload", {}).get("package_version")
                if version and version != package_digest(package):
                    raise PackageUnavailable("作答对应的题包已变更，请重新加载")
                values = change(current)
                if values is not None and not version:
                    version = _remember_package(connection, package)
                    if current is None:
                        _check_review(connection, unit_id, version)
                    values["payload"]["package_version"] = version
                if values is not None:
                    # SQLite CURRENT_TIMESTAMP only records seconds. Timestamp the actual
                    # saved revision while holding the writer reservation.
                    values["updated_at"] = dt.datetime.now(dt.UTC)
                    if current is None:
                        values["payload"] = _payload(values["payload"])
                        connection.execute(insert(practice_attempts).values(
                            id=attempt_id, unit_id=unit_id, **values,
                        ))
                    else:
                        values["payload"] = _payload(values["payload"])
                        connection.execute(update(practice_attempts).where(
                            practice_attempts.c.id == attempt_id
                        ).values(**values))
                saved = connection.execute(select(practice_attempts).where(
                    practice_attempts.c.id == attempt_id
                )).mappings().one()
                connection.commit()
                return _practice_attempt(saved)
            except Exception:
                connection.rollback()
                raise

    def get_practice_attempt(self, attempt_id: str) -> dict[str, Any] | None:
        with self.database.engine.connect() as connection:
            row = connection.execute(
                select(practice_attempts).where(practice_attempts.c.id == attempt_id)
            ).mappings().one_or_none()
        return _practice_attempt(row) if row is not None else None

    def list_practice_attempts(self, unit_id: str | None = None) -> list[dict[str, Any]]:
        statement = select(practice_attempts).order_by(
            practice_attempts.c.updated_at.desc(),
            practice_attempts.c.created_at.desc(),
            practice_attempts.c.id.desc(),
        )
        if unit_id is not None:
            statement = statement.where(practice_attempts.c.unit_id == unit_id)
        with self.database.engine.connect() as connection:
            rows = connection.execute(statement).mappings()
            return [_practice_attempt(row) for row in rows]

    @staticmethod
    def _bind_units(connection, job_id: str | None, corpus_id: str, ids: Sequence[str], *, retry_of=None):
        """The caller has already reserved the SQLite writer for this transaction."""
        eligible = (
            generation_units.c.id.in_(ids),
            generation_units.c.corpus_id == corpus_id,
            generation_units.c.status.in_(_STARTABLE),
            generation_units.c.job_id.is_(None) | generation_units.c.job_id.in_(
                select(jobs.c.id).where(jobs.c.status.in_(_TERMINAL_JOBS), jobs.c.corpus_id == corpus_id)
            ),
            generation_units.c.job_id == retry_of if retry_of is not None else True,
        )
        # Freeze a former owner's result before the new job changes settings or status.
        detached = {}
        for row in connection.execute(select(
            generation_units.c.id, generation_units.c.job_id, generation_units.c.payload,
        ).where(*eligible, generation_units.c.job_id.is_not(None))):
            detached.setdefault(row.job_id, {})[row.id] = json.loads(row.payload)
        bound = connection.execute(update(generation_units).where(*eligible).values(
            job_id=job_id, updated_at=func.now(),
        ))
        if bound.rowcount != len(ids):
            raise ValueError("部分单元已被其他任务占用、已结束或不存在，请刷新后重试")
        for previous, members in detached.items():
            payload = json.loads(connection.scalar(select(jobs.c.payload).where(jobs.c.id == previous)))
            payload.setdefault("released_units", {}).update(members)
            connection.execute(update(jobs).where(jobs.c.id == previous).values(payload=_payload(payload)))

    @staticmethod
    def reserve_sample(connection, corpus_id: str, job_id: str | None) -> GenerationUnit:
        """Reserve only the first unit. Finished units remain with their original job."""
        row = connection.execute(select(generation_units).where(
            generation_units.c.corpus_id == corpus_id,
        ).order_by(generation_units.c.ordinal, generation_units.c.id).limit(1)).mappings().first()
        if not row:
            raise ValueError("没有可用的样篇单元")
        unit = _model(row, GenerationUnit)
        if unit.status in (UnitStatus.COMPLETED, UnitStatus.NEEDS_REVIEW, UnitStatus.CANCELLED):
            return unit
        # An unassigned revision may still belong to a live CLI process.
        manual = row["job_id"] is None and job_id is not None
        if unit.status not in _STARTABLE or (manual and unit.status not in (UnitStatus.INDEXED, UnitStatus.FAILED)):
            raise ValueError("请先核对原任务，避免接管正在处理的样篇")
        if row["job_id"] != job_id:
            Repository._bind_units(connection, job_id, corpus_id, [unit.id])
        return unit

    def start_sample(self, unit: GenerationUnit) -> str | None:
        """Also cover direct CLI work and queued samples created before unit reservation."""
        job_id = current_job_id()
        with checked_write(self.database, for_dispatch=True) as connection:
            if job_id is not None:
                job = connection.execute(select(jobs.c.payload).where(
                    jobs.c.id == job_id, jobs.c.kind == "reading_sample", jobs.c.corpus_id == unit.corpus_id,
                )).first()
                if not job or json.loads(job.payload).get("sample_unit_id", unit.id) != unit.id:
                    raise ValueError("样篇作业与材料不匹配")
            current = self.reserve_sample(connection, unit.corpus_id, job_id)
            if (current.id != unit.id or current.status != unit.status
                    or current.source_text_hash != unit.source_text_hash
                    or (current.status != UnitStatus.INDEXED and current != unit)):
                raise ValueError("样篇单元已变化，请刷新后重试")
            if current.status in _STARTABLE:
                # Claim before releasing the lock, including unqueued CLI samples.
                started = unit.model_copy(update={"status": UnitStatus.AUTHOR_GENERATING})
                connection.execute(update(generation_units).where(
                    generation_units.c.id == unit.id, generation_units.c.job_id == job_id,
                ).values(status=started.status.value, payload=_payload(started), updated_at=func.now()))
        return job_id

    def create_job(
        self,
        job_id: str,
        corpus_id: str,
        status: str,
        payload: dict[str, Any] | None = None,
        *,
        kind: str = "reading_generation",
        idempotency_key: str | None = None,
        bind_units: Sequence[str] | None = None,
        configured: Sequence[GenerationUnit] = (),
        active_limit: int | None = None,
        approved_sample: tuple[str, str] | None = None,
    ) -> None:
        with checked_write(self.database) as connection:
            if idempotency_key:
                connection.execute(update(jobs).where(
                    jobs.c.idempotency_key == idempotency_key, jobs.c.status.in_(_TERMINAL_JOBS)
                ).values(idempotency_key=None))
            connection.execute(insert(jobs).values(
                id=job_id, corpus_id=corpus_id, status=status, payload=_payload(payload or {}),
                kind=kind, idempotency_key=idempotency_key,
            ))
            if approved_sample:
                _check_review(connection, *approved_sample)
            if active_limit is not None:
                active = connection.scalar(
                    select(func.count()).select_from(jobs).where(jobs.c.status.in_(("running", "queued")))
                )
                if active > active_limit:
                    raise CapacityExceeded("当前任务队列已满，请稍后重试")
            if bind_units is None:
                return
            if not bind_units or list(bind_units) != (payload or {}).get("unit_ids"):
                raise ValueError("作业必须包含与清单一致的有效单元")
            self._bind_units(connection, job_id, corpus_id, bind_units, retry_of=payload.get("retry_of"))
            for unit in configured:
                # Configuration is frozen once the unit leaves indexed.
                current = connection.scalar(select(generation_units.c.payload).where(
                    generation_units.c.id == unit.id, generation_units.c.job_id == job_id,
                    generation_units.c.status == unit.status.value,
                ))
                if not current:
                    raise ValueError("单元在排队期间已改变，请刷新后重试")
                original = GenerationUnit.model_validate_json(current)
                if original == unit:
                    continue
                if original.status != UnitStatus.INDEXED or original.source_text_hash != unit.source_text_hash:
                    raise ValueError("已开始的单元不可改写，请刷新后重试")
                connection.execute(update(generation_units).where(
                    generation_units.c.id == unit.id
                ).values(payload=_payload(unit)))

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.database.engine.connect() as connection:
            row = connection.execute(select(jobs).where(jobs.c.id == job_id)).mappings().one_or_none()
        if row is None:
            return None
        return {"id": row["id"], "corpus_id": row["corpus_id"], "status": row["status"], "payload": json.loads(row["payload"])}

    def update_job(
        self, job_id: str, *, status: str | None = None,
        payload: dict[str, Any] | None = None, expected: str | None = None,
    ) -> bool:
        values: dict[str, Any] = {"updated_at": func.now()}
        if status is not None:
            values["status"] = status
        if payload is not None:
            values["payload"] = _payload(payload)
        with checked_write(self.database) as connection:
            query = update(jobs).where(jobs.c.id == job_id)
            if expected:
                query = query.where(jobs.c.status == expected)
            result = connection.execute(query.values(**values))
        return result.rowcount == 1

    def record_corpus_approval(
        self, approval_id: str, corpus_id: str, status: str, payload: dict[str, Any] | None = None,
    ) -> None:
        with checked_write(self.database) as connection:
            statement = sqlite_insert(corpus_approvals).values(
                id=approval_id, corpus_id=corpus_id, status=status, payload=_payload(payload or {}),
            )
            connection.execute(statement.on_conflict_do_update(
                index_elements=[corpus_approvals.c.id],
                set_={"status": status, "payload": statement.excluded.payload, "updated_at": func.now()},
            ))
            if payload and payload.get("package_version"):
                _check_review(connection, payload["unit_id"], payload["package_version"])

    def get_corpus_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self.database.engine.connect() as connection:
            row = connection.execute(select(corpus_approvals).where(corpus_approvals.c.id == approval_id)).mappings().one_or_none()
        if row is None:
            return None
        return {"id": row["id"], "corpus_id": row["corpus_id"], "status": row["status"], "payload": json.loads(row["payload"])}

    def get_latest_corpus_approval(self, corpus_id: str) -> dict[str, Any] | None:
        with self.database.engine.connect() as connection:
            row = connection.execute(
                select(corpus_approvals)
                .where(corpus_approvals.c.corpus_id == corpus_id)
                .order_by(corpus_approvals.c.updated_at.desc(), corpus_approvals.c.id.desc())
                .limit(1)
            ).mappings().one_or_none()
        if row is None:
            return None
        return {
            "id": row["id"],
            "corpus_id": row["corpus_id"],
            "status": row["status"],
            "payload": json.loads(row["payload"]),
        }

    def create_stage_attempt(
        self,
        unit_id: str,
        stage: str,
        attempt: int,
        *,
        job_id: str | None = None,
        cache_key: str | None = None,
        payload: dict[str, Any] | BaseModel | None = None,
    ) -> None:
        if attempt < 1:
            raise ValueError("attempt must be at least 1")
        with checked_write(self.database) as connection:
            connection.execute(insert(stage_attempts).values(
                id=f"{unit_id}:{stage}:{attempt}", unit_id=unit_id, job_id=job_id,
                stage=stage, attempt=attempt, status="running", cache_key=cache_key,
                payload=_payload(payload or {}),
            ))

    def get_stage_attempt(self, unit_id: str, stage: str, attempt: int) -> StageAttempt | None:
        with self.database.engine.connect() as connection:
            row = connection.execute(
                select(stage_attempts).where(
                    stage_attempts.c.unit_id == unit_id,
                    stage_attempts.c.stage == stage,
                    stage_attempts.c.attempt == attempt,
                )
            ).mappings().one_or_none()
        return _stage_attempt(row) if row is not None else None

    def next_stage_attempt_number(self, unit_id: str, stage: str) -> int:
        with self.database.engine.connect() as connection:
            maximum = connection.execute(
                select(func.max(stage_attempts.c.attempt)).where(
                    stage_attempts.c.unit_id == unit_id,
                    stage_attempts.c.stage == stage,
                )
            ).scalar_one()
        return int(maximum or 0) + 1

    def corpus_has_stage_attempts(self, corpus_id: str) -> bool:
        with self.database.engine.connect() as connection:
            count = connection.execute(
                select(func.count())
                .select_from(
                    stage_attempts.join(
                        generation_units,
                        stage_attempts.c.unit_id == generation_units.c.id,
                    )
                )
                .where(generation_units.c.corpus_id == corpus_id)
            ).scalar_one()
        return bool(count)

    def update_stage_attempt(
        self,
        unit_id: str,
        stage: str,
        attempt: int,
        *,
        cache_key: str | None = None,
        payload: dict[str, Any] | BaseModel | None = None,
        artifact_path: str | None = None,
        error: str | None = None,
    ) -> bool:
        """Update mutable metadata while an attempt remains resumable."""
        values: dict[str, Any] = {"updated_at": func.now()}
        if cache_key is not None:
            values["cache_key"] = cache_key
        if payload is not None:
            values["payload"] = _payload(payload)
        if artifact_path is not None:
            values["artifact_path"] = artifact_path
        if error is not None:
            values["error"] = error
        with checked_write(self.database) as connection:
            result = connection.execute(
                update(stage_attempts)
                .where(
                    stage_attempts.c.unit_id == unit_id,
                    stage_attempts.c.stage == stage,
                    stage_attempts.c.attempt == attempt,
                    stage_attempts.c.status == "running",
                )
                .values(**values)
            )
        return result.rowcount == 1

    def get_cached_stage(self, cache_key: str) -> StageAttempt | None:
        with self.database.engine.connect() as connection:
            row = connection.execute(
                select(stage_attempts)
                .where(stage_attempts.c.cache_key == cache_key, stage_attempts.c.status == "completed")
            ).mappings().one_or_none()
        return _stage_attempt(row) if row is not None else None

    def complete_stage_attempt(
        self,
        unit_id: str,
        stage: str,
        attempt: int,
        *,
        artifact_path: str,
        payload: dict[str, Any] | BaseModel,
    ) -> bool:
        """Commit completion metadata after the caller has atomically saved its artifact."""
        try:
            with checked_write(self.database) as connection:
                result = connection.execute(
                    update(stage_attempts)
                    .where(
                        stage_attempts.c.unit_id == unit_id,
                        stage_attempts.c.stage == stage,
                        stage_attempts.c.attempt == attempt,
                        stage_attempts.c.status == "running",
                    )
                    .values(
                        status="completed", payload=_payload(payload), artifact_path=artifact_path,
                        error=None, updated_at=func.now(),
                    )
                )
                return result.rowcount == 1
        except IntegrityError:
            return False

    def reuse_stage_attempt(
        self,
        unit_id: str,
        stage: str,
        attempt: int,
        *,
        artifact_path: str | None,
        payload: dict[str, Any] | BaseModel,
    ) -> bool:
        """Finish a losing cache race without duplicating the unique cache key."""
        with checked_write(self.database) as connection:
            result = connection.execute(
                update(stage_attempts)
                .where(
                    stage_attempts.c.unit_id == unit_id,
                    stage_attempts.c.stage == stage,
                    stage_attempts.c.attempt == attempt,
                    stage_attempts.c.status == "running",
                )
                .values(
                    status="completed",
                    cache_key=None,
                    payload=_payload(payload),
                    artifact_path=artifact_path,
                    error="reused_completed_cache",
                    updated_at=func.now(),
                )
            )
        return result.rowcount == 1

    def fail_stage_attempt(
        self,
        unit_id: str,
        stage: str,
        attempt: int,
        *,
        error: str,
        payload: dict[str, Any] | BaseModel | None = None,
    ) -> bool:
        with checked_write(self.database) as connection:
            result = connection.execute(
                update(stage_attempts)
                .where(
                    stage_attempts.c.unit_id == unit_id,
                    stage_attempts.c.stage == stage,
                    stage_attempts.c.attempt == attempt,
                    stage_attempts.c.status == "running",
                )
                .values(
                    status="failed", error=error,
                    payload=_payload(payload or {}), updated_at=func.now(),
                )
            )
        return result.rowcount == 1
