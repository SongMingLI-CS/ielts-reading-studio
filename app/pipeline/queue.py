"""Durable job queue built on the existing ``jobs`` table.

The web process only enqueues work; a separate worker claims it. Claims are
compare-and-set updates, so two workers can never run the same job, and each claim
carries a lease that a heartbeat renews. When a worker dies, the lease expires and
another worker reclaims the job: the unit-level CAS plus the stage cache mean already
finished stages are reused instead of being paid for twice.

Timestamps for the lease are stored as naive UTC because SQLite compares them as
strings; they are queue bookkeeping only and are converted back to aware UTC on read.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, insert, literal_column, select, update

from app.storage.database import Database, jobs, worker_signals
from app.storage.repositories import Repository

QUEUED = "queued"
RUNNING = "running"
PAUSED = "paused"
COMPLETED = "completed"
COMPLETED_WITH_ERRORS = "completed_with_errors"
BLOCKED = "blocked"
FAILED = "failed"
CANCELLED = "cancelled"

#: Statuses a worker may claim.
CLAIMABLE_STATUSES = frozenset({QUEUED})
#: Statuses that mean "somebody still intends to finish this job".
ACTIVE_STATUSES = frozenset({QUEUED, RUNNING, PAUSED, BLOCKED})
#: Statuses where the runner updates the job itself rather than the worker.
TERMINAL_STATUSES = frozenset({COMPLETED, COMPLETED_WITH_ERRORS, FAILED, CANCELLED})

READING_KIND = "reading_generation"
SAMPLE_KIND = "reading_sample"
NOVEL_KIND = "novel_component"

#: Statuses a worker's heartbeat may extend a lease for. A paused job is still owned by
#: the worker that is finishing its current stage, so its lease keeps being renewed.
LEASABLE_STATUSES = frozenset({QUEUED, RUNNING, PAUSED, BLOCKED})


def utcnow() -> dt.datetime:
    """Aware UTC timestamp, the single source of 'now' inside the queue."""

    return dt.datetime.now(dt.UTC)


def _as_utc(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def _store(value: dt.datetime) -> dt.datetime:
    """Naive UTC for storage so SQLite string comparison stays chronological."""

    return value.astimezone(dt.UTC).replace(tzinfo=None)


@dataclass(frozen=True)
class QueueJob:
    """One row of the queue, as the worker and the UI need to see it."""

    id: str
    corpus_id: str
    status: str
    kind: str
    payload: dict[str, Any]
    attempts: int
    worker_id: str | None
    lease_expires_at: dt.datetime | None
    heartbeat_at: dt.datetime | None
    error_code: str | None
    updated_at: dt.datetime | None

    @property
    def lease_expired(self) -> bool:
        expires = _as_utc(self.lease_expires_at)
        return expires is not None and expires <= utcnow()

    def waiting_reason(self) -> str:
        """Human-readable queue state for the web UI."""

        if self.status == QUEUED:
            return "等待 worker"
        if self.status == RUNNING and self.lease_expired:
            return "中断待恢复"
        if self.status == RUNNING:
            return "worker 处理中"
        if self.status == PAUSED:
            return "已暂停"
        if self.status == BLOCKED:
            return "已阻塞（请查看任务原因）"
        if self.status == CANCELLED:
            return "已取消"
        if self.status == FAILED:
            return "已失败"
        if self.status == COMPLETED:
            return "已完成"
        if self.status == COMPLETED_WITH_ERRORS:
            return "完成但有失败单元"
        return self.status


def _to_job(row: Any) -> QueueJob:
    return QueueJob(
        id=row["id"],
        corpus_id=row["corpus_id"],
        status=row["status"],
        kind=row["kind"],
        payload=json.loads(row["payload"]),
        attempts=row["attempts"],
        worker_id=row["worker_id"],
        lease_expires_at=row["lease_expires_at"],
        heartbeat_at=row["heartbeat_at"],
        error_code=row["error_code"],
        updated_at=row["updated_at"],
    )


def new_worker_id(prefix: str = "worker") -> str:
    """Identifier for one worker process; also the lease owner recorded in the row."""

    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class QueueLimitError(RuntimeError):
    """Raised when accepting another job would exceed the global active-job cap."""


class JobQueue:
    """Queue operations the web process and the worker share."""

    def __init__(self, database: Database, *, lease_seconds: int = 300) -> None:
        if lease_seconds < 30:
            raise ValueError("lease_seconds must be at least 30 seconds")
        self.database = database
        self.lease_seconds = lease_seconds

    # ---------------------------------------------------------------- enqueue
    def announce(
        self, worker_id: str, kinds: tuple[str, ...], *, at: dt.datetime | None = None
    ) -> None:
        """Advertise capabilities for 45s, independently of current job leases."""
        now = at or utcnow()
        with self.database.engine.begin() as conn:
            conn.execute(delete(worker_signals).where(
                (worker_signals.c.worker_id == worker_id) | (worker_signals.c.expires_at <= _store(now))
            ))
            if kinds:
                conn.execute(insert(worker_signals), [
                    {"worker_id": worker_id, "kind": kind,
                     "expires_at": _store(now + dt.timedelta(seconds=45))}
                    for kind in set(kinds)
                ])

    def withdraw(self, worker_id: str) -> None:
        with self.database.engine.begin() as conn:
            conn.execute(delete(worker_signals).where(worker_signals.c.worker_id == worker_id))

    def has_consumers(self, kinds: tuple[str, ...]) -> bool:
        with self.database.engine.connect() as conn:
            active = conn.execute(select(worker_signals.c.kind).where(
                worker_signals.c.expires_at > _store(utcnow())
            ).distinct()).scalars()
            return set(kinds).issubset(active)

    def enqueue(
        self,
        *,
        corpus_id: str,
        payload: dict[str, Any] | None = None,
        kind: str = READING_KIND,
        job_id: str | None = None,
        status: str = QUEUED,
        idempotency_key: str | None = None,
        active_limit: int | None = None,
        exclusive_output: bool = False,
    ) -> QueueJob:
        """Resolve retries and reserve capacity and output in a single short transaction."""
        identifier = job_id or str(uuid.uuid4())
        values = {
            "id": identifier, "corpus_id": corpus_id, "status": status, "kind": kind,
            "payload": json.dumps(payload or {}, ensure_ascii=False),
            "idempotency_key": idempotency_key,
        }
        with self.database.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            if idempotency_key:
                matching = jobs.c.idempotency_key == idempotency_key
                previous = connection.execute(select(jobs).where(matching)).mappings().first()
                if previous is not None:
                    if previous["status"] not in TERMINAL_STATUSES:
                        return _to_job(previous)
                    connection.execute(update(jobs).where(matching).values(idempotency_key=None))
            if exclusive_output:
                path = (payload or {}).get("status_path")
                if not path:
                    raise ValueError("Exclusive jobs must identify their status output")
                same_target = (jobs.c.corpus_id == corpus_id if kind == SAMPLE_KIND
                               else func.json_extract(jobs.c.payload, "$.status_path") == path)
                current = connection.scalar(select(jobs.c.id).where(
                    jobs.c.kind == kind, jobs.c.status.in_(ACTIVE_STATUSES), same_target,
                ).limit(1))
                if current:
                    raise QueueLimitError("该材料已有任务，请待其结束或取消后重试")
            if active_limit is not None and status in {RUNNING, QUEUED}:
                count = connection.scalar(select(func.count()).select_from(jobs).where(
                    jobs.c.status.in_((RUNNING, QUEUED))
                ))
                if count >= active_limit:
                    raise QueueLimitError("当前任务队列已满，请稍后重试")
            connection.execute(insert(jobs).values(**values))
            if kind == SAMPLE_KIND and exclusive_output:
                try:
                    unit = Repository.reserve_sample(connection, corpus_id, identifier)
                except ValueError as exc:
                    raise QueueLimitError(str(exc)) from exc
                connection.execute(update(jobs).where(jobs.c.id == identifier).values(
                    payload=func.json_set(jobs.c.payload, "$.sample_unit_id", unit.id),
                ))
            row = connection.execute(select(jobs).where(jobs.c.id == identifier)).mappings().one()
            return _to_job(row)

    def latest_sample(self, corpus_id: str) -> QueueJob | None:
        """Sample ownership survives moving the output root or changing filenames."""
        with self.database.engine.connect() as connection:
            row = connection.execute(select(jobs).where(
                jobs.c.kind == SAMPLE_KIND, jobs.c.corpus_id == corpus_id,
            ).order_by(jobs.c.status.in_(ACTIVE_STATUSES).desc(), jobs.c.created_at.desc(),
                       literal_column("rowid").desc()).limit(1)).mappings().first()
        return _to_job(row) if row else None

    def latest_for_output(self, kind: str, path: str) -> QueueJob | None:
        """Prefer a live reservation. SQLite rowid breaks ties in second precision dates."""
        with self.database.engine.connect() as connection:
            row = connection.execute(select(jobs).where(
                jobs.c.kind == kind, func.json_extract(jobs.c.payload, "$.status_path") == path,
            ).order_by(jobs.c.status.in_(ACTIVE_STATUSES).desc(), jobs.c.created_at.desc(),
                       literal_column("rowid").desc()).limit(1)).mappings().first()
        return _to_job(row) if row else None

    def find_by_idempotency_key(self, key: str) -> QueueJob | None:
        with self.database.engine.connect() as connection:
            row = (
                connection.execute(select(jobs).where(jobs.c.idempotency_key == key).limit(1))
                .mappings()
                .one_or_none()
            )
        return _to_job(row) if row is not None else None

    def find_active_by_key(self, key: str) -> QueueJob | None:
        """The still-running job for this key, if any: the double-click guard."""

        with self.database.engine.connect() as connection:
            row = (
                connection.execute(
                    select(jobs)
                    .where(jobs.c.idempotency_key == key, jobs.c.status.in_(ACTIVE_STATUSES))
                    .limit(1)
                )
                .mappings()
                .one_or_none()
            )
        return _to_job(row) if row is not None else None

    def clear_idempotency_key(self, job_id: str) -> bool:
        """Release a finished job's key so the same action can be requested again."""

        with self.database.engine.begin() as connection:
            result = connection.execute(
                update(jobs).where(jobs.c.id == job_id).values(idempotency_key=None)
            )
        return result.rowcount == 1

    def running_count(self) -> int:
        """Jobs that are queued or running, i.e. the ones that will spend tokens."""

        counts = self.counts()
        return counts.get(QUEUED, 0) + counts.get(RUNNING, 0)

    def get(self, job_id: str) -> QueueJob | None:
        with self.database.engine.connect() as connection:
            row = (
                connection.execute(select(jobs).where(jobs.c.id == job_id))
                .mappings()
                .one_or_none()
            )
        return _to_job(row) if row is not None else None

    # ------------------------------------------------------------- claim/lease
    def claim(
        self, worker_id: str, *, kinds: tuple[str, ...] | None = None, job_id: str | None = None,
    ) -> QueueJob | None:
        """Atomically take the oldest queued job; ``None`` when nothing is claimable.

        The ``status = queued`` predicate inside the UPDATE is what makes the claim
        exclusive: a second worker that read the same candidate updates zero rows and is
        told to retry.
        """

        expires = _store(utcnow() + dt.timedelta(seconds=self.lease_seconds))
        with self.database.engine.begin() as connection:
            candidate = select(jobs.c.id).where(jobs.c.status.in_(CLAIMABLE_STATUSES))
            if kinds:
                candidate = candidate.where(jobs.c.kind.in_(kinds))
            if job_id is not None:
                candidate = candidate.where(jobs.c.id == job_id)
            candidate = candidate.order_by(jobs.c.created_at, jobs.c.id).limit(1)
            row = connection.execute(candidate).first()
            if row is None:
                return None
            claimed = connection.execute(
                update(jobs)
                .where(jobs.c.id == row.id, jobs.c.status == QUEUED)
                .values(
                    status=RUNNING,
                    worker_id=worker_id,
                    lease_expires_at=expires,
                    heartbeat_at=_store(utcnow()),
                    attempts=jobs.c.attempts + 1,
                    error_code=None,
                    updated_at=func.now(),
                )
            )
            if claimed.rowcount != 1:
                return None
        return self.get(row.id)

    def heartbeat(self, job_id: str, worker_id: str, *, attempt: int | None = None) -> bool:
        """Extend the lease of a job this worker still owns."""

        now = utcnow()
        with self.database.engine.begin() as connection:
            result = connection.execute(
                update(jobs)
                .where(
                    jobs.c.id == job_id,
                    jobs.c.worker_id == worker_id,
                    jobs.c.status.in_(LEASABLE_STATUSES),
                    jobs.c.lease_expires_at > _store(now),
                    jobs.c.attempts == attempt if attempt is not None else True,
                )
                .values(
                    heartbeat_at=_store(now),
                    lease_expires_at=_store(now + dt.timedelta(seconds=self.lease_seconds)),
                    updated_at=func.now(),
                )
            )
        return result.rowcount == 1

    def release(
        self,
        job_id: str,
        worker_id: str,
        *,
        status: str | None = None,
        error_code: str | None = None,
        attempt: int | None = None,
    ) -> bool:
        """Give the job back: clear the lease, optionally forcing a final status.

        ``status=None`` keeps whatever the runner decided (completed /
        completed_with_errors / paused / cancelled) and only drops the lease.
        """

        values: dict[str, Any] = {
            "worker_id": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
            "updated_at": func.now(),
        }
        if status is not None:
            values["status"] = status
        if error_code is not None:
            values["error_code"] = error_code
        with self.database.engine.begin() as connection:
            result = connection.execute(
                update(jobs)
                .where(
                    jobs.c.id == job_id, jobs.c.worker_id == worker_id,
                    jobs.c.lease_expires_at > _store(utcnow()),
                    jobs.c.attempts == attempt if attempt is not None else True,
                    jobs.c.status == RUNNING if status is not None else True,
                )
                .values(**values)
            )
            if result.rowcount == 1 and status == FAILED:
                Repository.rewind(connection, job_id)
        return result.rowcount == 1

    def reclaim_expired(self, *, max_attempts: int = 3) -> list[str]:
        """Requeue jobs whose worker disappeared; fail the ones that keep dying."""

        now = _store(utcnow())
        reclaimed = []
        with self.database.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            rows = connection.execute(
                select(jobs.c.id, jobs.c.attempts, jobs.c.status).where(
                    jobs.c.worker_id.is_not(None), jobs.c.lease_expires_at <= now,
                )
            ).mappings().all()
            for row in rows:
                status = row["status"]
                if status == RUNNING:
                    status = FAILED if row["attempts"] >= max_attempts else QUEUED
                connection.execute(update(jobs).where(
                    jobs.c.id == row["id"], jobs.c.attempts == row["attempts"],
                    jobs.c.lease_expires_at <= now,
                ).values(
                    status=status, worker_id=None, lease_expires_at=None, heartbeat_at=None,
                    error_code="worker_lease_expired" if row["status"] == RUNNING else jobs.c.error_code,
                    updated_at=func.now(),
                ))
                if row["status"] in {RUNNING, PAUSED, BLOCKED}:
                    Repository.rewind(connection, row["id"])
                    reclaimed.append(row["id"])
        return reclaimed

    def request_pause(self, job_id: str) -> bool:
        """Stop claiming new units; an in-flight stage finishes and saves first."""

        return self._set_status(job_id, {QUEUED, RUNNING}, PAUSED)

    def resume(self, job_id: str, *, active_limit: int | None = None) -> bool:
        """Hand a paused or blocked job back to the queue."""

        return self._set_status(job_id, {PAUSED, BLOCKED}, QUEUED, active_limit=active_limit)

    def cancel(self, job_id: str) -> bool:
        return self._set_status(
            job_id,
            {QUEUED, RUNNING, PAUSED, BLOCKED},
            CANCELLED,
            extra={"worker_id": None, "lease_expires_at": None, "heartbeat_at": None},
        )

    def _set_status(
        self,
        job_id: str,
        expected: set[str],
        target: str,
        *,
        extra: dict[str, Any] | None = None,
        active_limit: int | None = None,
    ) -> bool:
        values: dict[str, Any] = {"status": target, "updated_at": func.now()}
        values.update(extra or {})
        expected_statuses = sorted(expected)
        with self.database.engine.begin() as connection:
            if target == QUEUED and active_limit is not None:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                if connection.scalar(select(func.count()).select_from(jobs).where(
                    jobs.c.status.in_((RUNNING, QUEUED))
                )) >= active_limit:
                    raise QueueLimitError("当前任务队列已满，原任务仍保留，请稍后再继续")
            result = connection.execute(
                update(jobs)
                .where(
                    jobs.c.id == job_id, jobs.c.status.in_(expected_statuses),
                    jobs.c.worker_id.is_(None) if target == QUEUED else True,
                )
                .values(**values)
            )
            if result.rowcount == 1 and target in {QUEUED, CANCELLED}:
                Repository.rewind(connection, job_id)
        return result.rowcount == 1

    # -------------------------------------------------------------- reporting
    def counts(self) -> dict[str, int]:
        """Job counts per status, for the operator page and the UI badges."""

        with self.database.engine.connect() as connection:
            rows = connection.execute(
                select(jobs.c.status, func.count()).group_by(jobs.c.status)
            ).all()
        return {status: count for status, count in rows}

    def active_count(self) -> int:
        """Includes paused and blocked reservations. Only running_count consumes capacity."""

        return sum(count for status, count in self.counts().items() if status in ACTIVE_STATUSES)

    def list_jobs(self, *, status: str | None = None, limit: int = 50) -> list[QueueJob]:
        statement = select(jobs).order_by(jobs.c.created_at.desc()).limit(limit)
        if status is not None:
            statement = statement.where(jobs.c.status == status)
        with self.database.engine.connect() as connection:
            rows = connection.execute(statement).mappings().all()
        return [_to_job(row) for row in rows]

