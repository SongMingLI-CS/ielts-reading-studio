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


def owns_job(job_id: str) -> bool:
    current = _current.get()
    return current is not None and current[1] == job_id


@contextmanager
def checked_write(database=None):
    """Serialize the ownership decision and the short write, never the model call."""
    current = _current.get()
    if current is None:
        if database is None:
            yield None
        else:
            with database.engine.begin() as connection:
                yield connection
        return
    source, job_id, owner, attempt = current
    with source.engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        live = connection.execute(
            select(jobs.c.id).where(
                jobs.c.id == job_id,
                jobs.c.worker_id == owner,
                jobs.c.attempts == attempt,
                jobs.c.lease_expires_at > datetime.now(UTC).replace(tzinfo=None),
                jobs.c.status.in_(("running", "paused", "blocked", "completed", "completed_with_errors")),
            )
        ).first()
        if not live:
            raise LeaseLost("job lease expired, cancelled or reassigned")
        yield connection
