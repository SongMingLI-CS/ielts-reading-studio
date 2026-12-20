"""Worker write guards shared by SQL mutations and final artifact replacement."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from sqlalchemy import select

from .database import jobs

_current = ContextVar("worker_lease", default=None)


class LeaseLost(RuntimeError):
    """An old handler tried to publish work after being superseded."""


@contextmanager
def owned_by(database, job):
    token = _current.set((database, job.id, job.worker_id, job.attempts))
    try:
        yield
    finally:
        _current.reset(token)


def current_job_id() -> str | None:
    current = _current.get()
    return current[1] if current else None


def owns_job(job_id: str) -> bool:
    current = _current.get()
    return current is not None and current[1] == job_id


@contextmanager
def checked_write(database=None, *, for_dispatch: bool = False):
    """Serialize the ownership decision and the short write, never the model call."""
    current = _current.get()
    if current is None:
        if database is None:
            yield None
        else:
            with database.engine.begin() as connection:
                if for_dispatch:
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                yield connection
        return
    source, job_id, owner, attempt = current
    if for_dispatch and source is not database:
        raise LeaseLost("request ledger and worker must share a database")
    allowed = ("running",) if for_dispatch else (
        "running", "paused", "blocked", "completed", "completed_with_errors"
    )
    with source.engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        live = connection.execute(
            select(jobs.c.id).where(
                jobs.c.id == job_id,
                jobs.c.worker_id == owner,
                jobs.c.attempts == attempt,
                jobs.c.lease_expires_at > datetime.now(UTC).replace(tzinfo=None),
                jobs.c.status.in_(allowed),
            )
        ).first()
        if not live:
            raise LeaseLost("job lease expired, cancelled or reassigned")
        yield connection
