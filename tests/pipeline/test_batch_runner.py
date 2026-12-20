from __future__ import annotations

import threading
import time

from app.agents.base import ProviderAuthError
from app.models import UnitStatus
from app.pipeline.batch_runner import BatchRunner
from app.pipeline.unit_runner import UnitRunResult


class ConcurrentFakeRunner:
    def __init__(self, repository):
        self.repository = repository
        self.lock = threading.Lock()
        self.active = 0
        self.maximum_active = 0

    def run(self, unit_id: str, *, job_id: str | None = None):
        with self.lock:
            self.active += 1
            self.maximum_active = max(self.maximum_active, self.active)
        time.sleep(0.01)
        with self.lock:
            self.active -= 1
        assert self.repository.transition(unit_id, UnitStatus.INDEXED, UnitStatus.COMPLETED)
        return UnitRunResult(unit_id=unit_id, status=UnitStatus.COMPLETED)


def test_batch_uses_bounded_concurrency_and_completes_job(pipeline_app):
    config, repository, store, unit = pipeline_app
    units = [unit]
    for ordinal in range(2, 6):
        changed = unit.model_copy(update={"id": f"u{ordinal}", "ordinal": ordinal})
        repository.add_unit(changed)
        units.append(changed)
    repository.create_job("job-1", "corpus-1", "queued", {"unit_ids": [value.id for value in units]})
    repository.assign_units_to_job([value.id for value in units], "job-1")
    fake = ConcurrentFakeRunner(repository)

    summary = BatchRunner(config, repository, store, fake).run("job-1")

    assert sorted(summary.completed) == ["u1", "u2", "u3", "u4", "u5"]
    assert fake.maximum_active == config.concurrency
    assert repository.get_job("job-1")["status"] == "completed"


def test_paused_job_does_not_claim_units(pipeline_app):
    config, repository, store, unit = pipeline_app
    repository.create_job("job-1", "corpus-1", "paused", {"unit_ids": [unit.id]})
    repository.assign_units_to_job([unit.id], "job-1")
    fake = ConcurrentFakeRunner(repository)

    summary = BatchRunner(config, repository, store, fake).run("job-1")

    assert summary.completed == []
    assert repository.get_unit(unit.id).status == UnitStatus.INDEXED


def test_auth_failure_blocks_job_and_stops_new_claims(pipeline_app):
    config, repository, store, unit = pipeline_app
    units = [unit]
    for ordinal in range(2, 5):
        changed = unit.model_copy(update={"id": f"u{ordinal}", "ordinal": ordinal})
        repository.add_unit(changed)
        units.append(changed)
    repository.create_job("job-1", "corpus-1", "queued", {"unit_ids": [value.id for value in units]})
    repository.assign_units_to_job([value.id for value in units], "job-1")

    class AuthFailureRunner:
        def __init__(self):
            self.calls = 0

        def run(self, unit_id, *, job_id=None):
            self.calls += 1
            raise ProviderAuthError("invalid key")

    fake = AuthFailureRunner()
    summary = BatchRunner(config, repository, store, fake).run("job-1")

    assert summary.blocked
    assert fake.calls <= config.concurrency
    assert repository.get_job("job-1")["status"] == "blocked"


def test_job_totals_keep_old_receipts_separate_and_count_unknown_retries(pipeline_app, monkeypatch):
    import json

    from app.models import UsageRecord

    config, repo, store, unit = pipeline_app
    repo.create_job("older", unit.corpus_id, "failed", {})
    repo.create_job("fresh", unit.corpus_id, "queued", {"unit_ids": [unit.id]})
    repo.assign_units_to_job([unit.id], "fresh")
    repo.add_usage_record(unit.id, UsageRecord(stage="brief", input_tokens=300), job_id="older")
    repo.add_usage_record(unit.id, UsageRecord(stage="brief", input_tokens=11, retries=2), job_id="fresh")
    repo.add_usage_record(unit.id, UsageRecord(stage="review", output_tokens=4, usage_known=True), job_id="fresh")
    monkeypatch.setattr(repo, "list_usage_records", lambda *args: (_ for _ in ()).throw(AssertionError()))
    BatchRunner(config, repo, store, ConcurrentFakeRunner(repo)).run("fresh")
    report = json.loads((store.root / "reports/fresh-summary.json").read_text("utf8"))
    assert report["token_totals"] == {"input": 11, "output": 4}
    assert report["request_attempts"] == 4
    assert report["unknown_usage_attempts"] == 3


def test_denied_or_stale_workers_cannot_reserve_a_new_call(pipeline_app):
    import pytest

    from app.pipeline.queue import JobQueue
    from app.storage.lease import LeaseLost, owned_by
    from app.storage.metering import RequestMeter

    _, repo, _, unit = pipeline_app
    repo.create_job("j", unit.corpus_id, "queued", {"unit_ids": [unit.id]})
    queue = JobQueue(repo.database)
    job = queue.claim("worker-a")
    meter = RequestMeter(repo.database)
    with owned_by(repo.database, job):
        first = meter.reserve("brief", 0, limit=2)
        assert queue.cancel("j")
        meter.finish(first, "ok", input_tokens=3, output_tokens=4, usage_known=True, elapsed_ms=7)
        with pytest.raises(LeaseLost):
            meter.reserve("brief", 1, limit=2)
    assert meter.today().attempts == 1
    assert meter.for_job("j").input_tokens == 3
    assert repo.get_job("j")["status"] == "cancelled"


def test_count_receipts_once_including_interrupted_calls(pipeline_app):
    import json

    from app.models import UsageRecord
    from app.storage.metering import RequestMeter, usage_scope

    config, repo, store, unit = pipeline_app
    repo.create_job("fresh", unit.corpus_id, "queued", {"unit_ids": [unit.id]})
    repo.assign_units_to_job([unit.id], "fresh")
    meter = RequestMeter(repo.database)
    with usage_scope("fresh"):
        first = meter.reserve("brief", 0, limit=None)
        meter.finish(first, "ok", input_tokens=7, output_tokens=5, usage_known=True, elapsed_ms=1)
        meter.reserve("review", 0, limit=None)
    repo.add_usage_record(unit.id, UsageRecord(
        stage="brief", input_tokens=7, output_tokens=5, usage_known=True, metered=True,
    ), job_id="fresh")
    BatchRunner(config, repo, store, ConcurrentFakeRunner(repo)).run("fresh")
    report = json.loads((store.root / "reports/fresh-summary.json").read_text("utf8"))
    assert report["token_totals"] == {"input": 7, "output": 5}
    assert report["request_attempts"] == 2
    assert report["unknown_usage_attempts"] == report["pending_attempts"] == 1
