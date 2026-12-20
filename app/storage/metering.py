"""Short SQLite transactions around each Studio provider attempt.

Reserve before transport, including retries. Never refund an indeterminate request
on restart. A late reply can settle its own receipt but cannot publish any work.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import case, func, insert, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.agents.base import DailyLimitError, MeteringError

from .database import Database, provider_attempts
from .lease import checked_write, current_job_id

_batch = ContextVar("meter_batch", default=None)


@contextmanager
def usage_scope(job_id: str | None):
    """Direct CLI batches can run without a worker lease."""
    token = _batch.set(job_id)
    try:
        yield
    finally:
        _batch.reset(token)


def _utc_day() -> str:
    return datetime.now(UTC).date().isoformat()


@dataclass(frozen=True)
class Totals:
    attempts: int
    pending: int
    unknown: int
    input_tokens: int
    output_tokens: int


class RequestMeter:
    def __init__(self, database: Database):
        self.database = database

    def reserve(self, stage: str, retry: int, *, limit: int | None) -> str:
        receipt = uuid4().hex
        try:
            with checked_write(self.database, for_dispatch=True) as conn:
                day = _utc_day()
                if limit is not None:
                    used = conn.scalar(select(func.count()).select_from(provider_attempts).where(
                        provider_attempts.c.day_utc == day
                    ))
                    if used >= limit:
                        raise DailyLimitError(
                            f"今日工作区请求已达 {limit} 次上限（UTC，含重试），本次未发出。",
                            retries=retry,
                        )
                conn.execute(insert(provider_attempts).values(
                    id=receipt, day_utc=day, job_id=current_job_id() or _batch.get(),
                    stage=stage, retry_index=retry, outcome="pending",
                ))
        except SQLAlchemyError:
            raise MeteringError("无法登记模型请求，本次未发出。", retries=retry) from None
        return receipt

    def finish(
        self, receipt: str, outcome: str, *, input_tokens: int, output_tokens: int,
        usage_known: bool, elapsed_ms: int,
    ) -> None:
        if outcome == "pending":
            raise ValueError("a receipt requires a terminal outcome")
        try:
            with self.database.engine.begin() as conn:
                saved = conn.execute(update(provider_attempts).where(
                    provider_attempts.c.id == receipt,
                    provider_attempts.c.outcome == "pending",
                ).values(
                    outcome=outcome, input_tokens=input_tokens, output_tokens=output_tokens,
                    usage_known=int(usage_known), elapsed_ms=elapsed_ms,
                ))
                if saved.rowcount != 1:
                    raise MeteringError("请求登记已结算或不存在，请先核对用量。")
        except SQLAlchemyError:
            raise MeteringError("模型请求已登记，结算失败，用量待核对。") from None

    def today(self) -> Totals:
        return self._totals(provider_attempts.c.day_utc == _utc_day())

    def for_job(self, job_id: str) -> Totals:
        return self._totals(provider_attempts.c.job_id == job_id)

    def _totals(self, condition) -> Totals:
        fields = provider_attempts.c
        with self.database.engine.connect() as conn:
            row = conn.execute(select(
                func.count(),
                func.count(case((fields.outcome == "pending", 1))),
                func.count(case((fields.usage_known == 0, 1))),
                func.coalesce(func.sum(fields.input_tokens), 0),
                func.coalesce(func.sum(fields.output_tokens), 0),
            ).where(condition)).one()
            return Totals(*row)
