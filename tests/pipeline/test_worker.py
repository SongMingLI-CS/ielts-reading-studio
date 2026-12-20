"""Worker behaviour: claiming, heartbeats, structured failures and crash recovery.

The first half drives the worker with fake handlers (no pipeline, no provider); the last
test runs a real reading job through the worker with the deterministic fake provider.
"""

from __future__ import annotations

import threading
from pathlib import Path

from app.config import AppConfig
from app.models import Difficulty
from app.pipeline.service import ReadingStudioService
from app.pipeline.worker import JobWorker
from app.planning.units import default_question_types
from tests.fixtures.valid_generation import DeterministicProvider
from tests.pipeline.test_queue import expire_lease, make_queue


class FakeService:
    """The worker only needs a database and (for real jobs) a run_job method."""

    def __init__(self, database) -> None:
        self.database = database


def test_worker_runs_a_job_and_clears_the_lease(tmp_path: Path) -> None:
    queue, database = make_queue(tmp_path)
    queue.enqueue(corpus_id="corpus-1", job_id="job-1", payload={"unit_ids": ["u1"]})
    handled: list[str] = []

    def handler(context) -> None:
        handled.append(context.job.id)
        assert context.job.payload == {"unit_ids": ["u1"]}

    worker = JobWorker(
        FakeService(database), queue=queue, handlers={"reading_generation": handler}
    )

    finished = worker.run_once()

    assert handled == ["job-1"]
    assert finished.id == "job-1"
    assert finished.status == "completed"
    assert finished.attempts == 1
    assert finished.worker_id is None and finished.lease_expires_at is None


def test_worker_records_a_structured_error_code_when_the_handler_fails(tmp_path: Path) -> None:
    queue, database = make_queue(tmp_path)
    queue.enqueue(corpus_id="corpus-1", job_id="job-1")

    def handler(_context) -> None:
        raise RuntimeError("provider exploded")

    worker = JobWorker(
        FakeService(database), queue=queue, handlers={"reading_generation": handler}
    )

    finished = worker.run_once()

    assert finished.status == "failed"
    assert finished.error_code == "handler_failed:RuntimeError"
    assert finished.worker_id is None


def test_worker_does_not_finish_a_job_the_user_paused_mid_run(tmp_path: Path) -> None:
    queue, database = make_queue(tmp_path)
    queue.enqueue(corpus_id="corpus-1", job_id="job-1")

    def handler(context) -> None:
        # The runner stops at a unit boundary, which the worker must respect.
        context.queue.request_pause(context.job.id)

    worker = JobWorker(
        FakeService(database), queue=queue, handlers={"reading_generation": handler}
    )

    finished = worker.run_once()

    assert finished.status == "paused"
    assert finished.worker_id is None


def test_worker_reclaims_a_job_whose_previous_worker_died(tmp_path: Path) -> None:
    queue, database = make_queue(tmp_path)
    queue.enqueue(corpus_id="corpus-1", job_id="job-1")

    # Worker A claims the job and disappears without releasing the lease.
    queue.claim("worker-a")
    expire_lease(database, "job-1")

    handled: list[str] = []
    worker = JobWorker(
        FakeService(database),
        queue=queue,
        handlers={"reading_generation": lambda context: handled.append(context.job.id)},
    )

    finished = worker.run_once()

    assert handled == ["job-1"]
    assert finished.status == "completed"
    assert finished.attempts == 2


def test_run_forever_returns_immediately_when_stopped(tmp_path: Path) -> None:
    queue, database = make_queue(tmp_path)
    queue.enqueue(corpus_id="corpus-1", job_id="job-1")
    stop = threading.Event()
    stop.set()
    worker = JobWorker(
        FakeService(database), queue=queue, handlers={"reading_generation": lambda _c: None}
    )

    assert worker.run_forever(stop_event=stop) == 0
    # Nothing was claimed: the job is still queued for the next worker.
    assert queue.get("job-1").status == "queued"


def test_worker_executes_a_real_reading_job_with_a_fake_provider(tmp_path: Path) -> None:
    source = tmp_path / "book.txt"
    source.write_text(
        "\n".join(f"第{index}章\n" + "正文。" * 200 for index in range(1, 6)),
        encoding="utf-8",
    )
    config = AppConfig(
        base_dir=tmp_path,
        output_dir=tmp_path / "output",
        database_path=tmp_path / "output" / "state.db",
    )
    provider = DeterministicProvider()
    studio = ReadingStudioService(config, provider=provider)
    corpus = studio.import_source(source).corpus
    sample = studio.generate_sample(
        corpus.id, Difficulty.STANDARD, default_question_types(Difficulty.STANDARD)
    )
    studio.approve_sample(corpus.id, sample.unit_id)
    job = studio.create_job(corpus.id, ordinals=[2, 3])
    provider.requests.clear()

    finished = JobWorker(studio).run_once()

    assert finished.id == job["id"]
    assert finished.status in {"completed", "completed_with_errors"}
    assert len(provider.requests) >= 4
    assert finished.worker_id is None
    assert all(
        unit.status.value == "completed" for unit in studio.repository.list_job_units(job["id"])
    )


def test_direct_execution_claims_only_requested_job_and_holds_a_lease(tmp_path, monkeypatch):
    import pytest

    from app.pipeline.batch_runner import BatchRunner, BatchRunSummary
    from app.storage.lease import owns_job

    queue, database = make_queue(tmp_path)
    config = AppConfig(base_dir=tmp_path, output_dir=tmp_path / "output", database_path=database.path)
    service = ReadingStudioService(config, provider=DeterministicProvider())
    for job_id in ("a", "b"):
        queue.enqueue(corpus_id="corpus-1", job_id=job_id, payload={"unit_ids": ["test"]})

    def observe(_self, job_id):
        leased = queue.get(job_id)
        assert leased.worker_id and owns_job(job_id)
        assert leased.attempts == 1 and leased.status == "running"
        assert queue.get("a").status == "queued"
        return BatchRunSummary(job_id=job_id)

    monkeypatch.setattr(BatchRunner, "run", observe)
    service.run_job("b")
    assert queue.get("b").status == "completed" and queue.get("b").worker_id is None
    queue.claim("other")
    with pytest.raises(ValueError):
        service.run_job("a")
    assert queue.get("a").worker_id == "other"


def test_revoked_sample_blocks_queued_batch_before_first_model_request(tmp_path):
    source = tmp_path / "book.txt"
    source.write_text("\n".join(f"第{n}章\n" + "正文。" * 200 for n in range(1, 5)), "utf-8")
    provider = DeterministicProvider()
    service = ReadingStudioService(AppConfig(
        base_dir=tmp_path, output_dir=tmp_path / "output", database_path=tmp_path / "state.db"
    ), provider=provider)
    corpus = service.import_source(source).corpus
    level = Difficulty.STANDARD
    sample = service.generate_sample(corpus.id, level, default_question_types(level))
    service.approve_sample(corpus.id, sample.unit_id)
    job = service.create_job(corpus.id, [2])
    service.repository.upsert_review_samples([{"unit_id": sample.unit_id}])
    service.decide_sample(sample.unit_id, approved=False)
    provider.requests.clear()
    result = JobWorker(service).run_once()
    assert result.id == job["id"] and result.status == "blocked"
    assert result.worker_id is None and not provider.requests


def test_missing_handler_cannot_terminate_a_reused_worker_id(tmp_path: Path, monkeypatch):
    queue, database = make_queue(tmp_path)
    queue.enqueue(corpus_id="corpus-1", job_id="job-1")
    claim = queue.claim

    def late_claim(worker_id, **kwargs):
        previous = claim(worker_id, **kwargs)
        expire_lease(database, previous.id)
        assert queue.reclaim_expired() == [previous.id]
        successor = claim(worker_id, **kwargs)
        assert successor.id == previous.id and successor.attempts == previous.attempts + 1
        return previous

    monkeypatch.setattr(queue, "claim", late_claim)
    worker = JobWorker(
        FakeService(database), queue=queue, worker_id="shared",
        kinds=("reading_generation",), handlers={"other": lambda _: None},
    )
    current = worker.run_once()
    assert current.status == "running" and current.attempts == 2
    assert current.worker_id == "shared" and current.error_code is None
    assert queue.release(current.id, "shared", status="completed", attempt=current.attempts)


def test_missing_handler_still_fails_its_own_job(tmp_path: Path):
    queue, database = make_queue(tmp_path)
    queue.enqueue(corpus_id="corpus-1", job_id="job-1")
    worker = JobWorker(
        FakeService(database), queue=queue,
        kinds=("reading_generation",), handlers={"other": lambda _: None},
    )
    final = worker.run_once()
    assert final.status == "failed" and final.error_code == "unknown_job_kind"
    assert final.worker_id is None
