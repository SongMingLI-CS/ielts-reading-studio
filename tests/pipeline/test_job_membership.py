"""Regression checks for reading job history, sample ownership and stage recovery."""

from types import SimpleNamespace

import pytest

from app.models import UnitStatus
from app.pipeline.queue import SAMPLE_KIND, JobQueue, QueueLimitError
from app.pipeline.service import ReadingStudioService
from app.pipeline.state import can_transition
from app.pipeline.tasks import queue_sample
from app.pipeline.worker import JobWorker
from app.storage.lease import LeaseLost, owned_by
from tests.pipeline.test_queue import expire_lease
from tests.pipeline.test_unit_runner import make_runner


def _studio(pipeline_app):
    config, repository, store, _ = pipeline_app
    return SimpleNamespace(
        repository=repository, database=repository.database,
        config=config, store=store, queue=JobQueue(repository.database),
    )


def _batch(repo, name, *units):
    ids = [unit.id for unit in units]
    repo.create_job(name, units[0].corpus_id, "queued", {
        "unit_ids": ids, "ordinals": [unit.ordinal for unit in units],
    }, bind_units=ids)


def _submit(service, unit):
    return queue_sample(service, unit.corpus_id, unit.difficulty, unit.question_types)


def _advance(repo, unit, target):
    state = UnitStatus.INDEXED
    for next_state in (
        UnitStatus.AUTHOR_GENERATING, UnitStatus.PASSAGE_REVIEWING,
        UnitStatus.EXAMINER_GENERATING, UnitStatus.VALIDATING,
        UnitStatus.EXAMINER_REVISION_REQUIRED,
    ):
        assert can_transition(state, next_state)
        assert repo.transition(unit.id, state, next_state)
        state = next_state
        if state == target:
            return
    pytest.fail(f"unexpected interruption point {target}")


def test_retry_preserves_the_previous_result_and_denominator(pipeline_app):
    _, repo, _, first = pipeline_app
    second = first.model_copy(update={"id": "u2", "ordinal": 2})
    repo.add_unit(second, ordinal=2)
    _batch(repo, "original", first, second)
    assert repo.transition(first.id, UnitStatus.INDEXED, UnitStatus.COMPLETED)
    assert repo.transition(second.id, UnitStatus.INDEXED, UnitStatus.FAILED)
    assert repo.update_job("original", status="completed_with_errors")
    observations = repo.list_job_units("original")
    _batch(repo, "retry", second)
    assert repo.transition(second.id, UnitStatus.FAILED, UnitStatus.COMPLETED)
    assert repo.list_job_units("original") == observations
    assert [u.id for u in repo.list_job_units("retry")] == [second.id]
    assert repo.get_job("original")["payload"]["unit_ids"] == [first.id, second.id]


def test_failed_reservation_rolls_back_history_too(pipeline_app):
    _, repo, _, unit = pipeline_app
    _batch(repo, "original", unit)
    assert repo.update_job("original", status="failed")
    before = repo.get_job("original")
    with pytest.raises(ValueError):
        repo.create_job("bad", unit.corpus_id, "queued", {"unit_ids": [unit.id]},
                        bind_units=[unit.id], configured=[unit.model_copy(update={"source_text_hash": "changed"})])
    assert repo.get_job("original") == before
    assert repo.get_job("bad") is None
    assert repo.list_job_units("original") == [unit]


def test_old_attempt_cannot_retry_a_later_failure(pipeline_app):
    service = _studio(pipeline_app)
    _, repo, _, unit = pipeline_app
    _batch(repo, "old", unit)
    assert repo.transition(unit.id, UnitStatus.INDEXED, UnitStatus.FAILED)
    assert repo.update_job("old", status="failed")
    _batch(repo, "latest", unit)
    assert repo.update_job("latest", status="failed")
    service.create_job = lambda *args, **kwargs: pytest.fail("historical membership is read-only")
    with pytest.raises(ValueError):
        ReadingStudioService.retry_job(service, "old")
    assert repo.list_job_units("latest")[0].id == unit.id


@pytest.mark.parametrize("interruption", [
    UnitStatus.PASSAGE_REVIEWING, UnitStatus.VALIDATING, UnitStatus.EXAMINER_REVISION_REQUIRED,
])
@pytest.mark.parametrize("event", ["cancel", "expire", "pause"])
def test_sample_recovers_only_its_own_unit(pipeline_app, fakes, interruption, event):
    service = _studio(pipeline_app)
    _, repo, _, unit = pipeline_app
    other = unit.model_copy(update={"id": "u2", "ordinal": 2})
    repo.add_unit(other, ordinal=2)
    _batch(repo, "another", other)
    _advance(repo, other, UnitStatus.VALIDATING)
    job = _submit(service, unit)
    assert _submit(service, unit).id == job.id
    assert repo.list_job_units(job.id) == [unit]
    queue = service.queue
    owner = queue.claim("sample-a", job_id=job.id)
    assert owner is not None
    with owned_by(repo.database, owner):
        _advance(repo, unit, interruption)
    if event == "cancel":
        assert queue.cancel(job.id)
        next_job = _submit(service, unit)
        assert next_job.id != job.id
    elif event == "expire":
        expire_lease(repo.database, job.id)
        assert queue.reclaim_expired() == [job.id]
        next_job = job
    else:
        assert queue.request_pause(job.id)
        assert queue.release(job.id, "sample-a", attempt=owner.attempts)
        assert queue.resume(job.id)
        next_job = job
    assert repo.get_unit(other.id).status == UnitStatus.VALIDATING
    restored = repo.get_unit(unit.id)
    assert can_transition(restored.status, UnitStatus.AUTHOR_GENERATING)
    successor = queue.claim("sample-b", job_id=next_job.id)
    assert successor
    with owned_by(repo.database, owner), pytest.raises(LeaseLost):
        repo.transition(unit.id, restored.status, UnitStatus.AUTHOR_GENERATING)
    with owned_by(repo.database, successor):
        result = make_runner(pipeline_app, fakes).run(unit.id, job_id=successor.id)
    assert result.status == UnitStatus.COMPLETED
    assert repo.get_unit(other.id).status == UnitStatus.VALIDATING


def test_batch_restarts_between_the_two_examiner_transitions(pipeline_app, fakes):
    service = _studio(pipeline_app)
    _, repo, _, unit = pipeline_app
    _batch(repo, "reading", unit)
    job = service.queue.claim("dead")
    _advance(repo, unit, UnitStatus.EXAMINER_REVISION_REQUIRED)
    expire_lease(repo.database, job.id)
    assert service.queue.reclaim_expired() == [job.id]
    assert can_transition(repo.get_unit(unit.id).status, UnitStatus.AUTHOR_GENERATING)
    assert not can_transition(UnitStatus.EXAMINER_REVISION_REQUIRED, UnitStatus.AUTHOR_GENERATING)
    new = service.queue.claim("new")
    with owned_by(repo.database, new):
        assert make_runner(pipeline_app, fakes).run(unit.id, job_id=new.id).status == UnitStatus.COMPLETED


def test_sample_and_batch_cannot_both_reserve_the_same_unit(pipeline_app):
    service = _studio(pipeline_app)
    _, repo, _, unit = pipeline_app
    _batch(repo, "batch", unit)
    with pytest.raises(QueueLimitError):
        _submit(service, unit)
    assert repo.list_job_units("batch") == [unit]
    assert not service.queue.latest_sample(unit.corpus_id)
    assert service.queue.cancel("batch")
    sample = _submit(service, unit)
    with pytest.raises(ValueError):
        _batch(repo, "overlap", unit)
    assert repo.get_job("overlap") is None
    assert repo.list_job_units(sample.id) == [unit]


def test_unowned_inflight_manual_work_is_not_a_sample_reservation(pipeline_app):
    service = _studio(pipeline_app)
    _, repo, _, unit = pipeline_app
    _advance(repo, unit, UnitStatus.PASSAGE_REVIEWING)
    with pytest.raises(QueueLimitError):
        _submit(service, unit)
    assert not service.queue.latest_sample(unit.corpus_id)
    assert repo.get_unit(unit.id).status == UnitStatus.PASSAGE_REVIEWING
    # A direct command can still own this transient state between two _move calls.
    assert repo.transition(unit.id, UnitStatus.PASSAGE_REVIEWING, UnitStatus.AUTHOR_REVISION_REQUIRED)
    with pytest.raises(QueueLimitError):
        _submit(service, unit)
    assert not service.queue.latest_sample(unit.corpus_id)
    assert repo.get_unit(unit.id).status == UnitStatus.AUTHOR_REVISION_REQUIRED


def test_existing_completed_unit_keeps_its_original_batch(pipeline_app):
    service = _studio(pipeline_app)
    _, repo, _, unit = pipeline_app
    _batch(repo, "done", unit)
    assert repo.transition(unit.id, UnitStatus.INDEXED, UnitStatus.COMPLETED)
    assert repo.update_job("done", status="completed")
    sample = _submit(service, unit)
    assert repo.list_job_units(sample.id) == []
    assert service.queue.cancel(sample.id)
    assert repo.list_job_units("done")[0].status == UnitStatus.COMPLETED


def test_worker_attributes_sample_stages_and_handles_legacy_queue(pipeline_app, fakes, monkeypatch):
    config, repo, _, unit = pipeline_app
    service = ReadingStudioService(config)
    runner = make_runner(pipeline_app, fakes)
    monkeypatch.setattr(service, "unit_runner", lambda index: runner)
    legacy = service.queue.enqueue(kind=SAMPLE_KIND, corpus_id=unit.corpus_id, payload={
        "corpus_id": unit.corpus_id, "difficulty": unit.difficulty.value,
        "question_types": [q.value for q in unit.question_types],
    })
    result = JobWorker(service).run_once()
    assert result.id == legacy.id and result.status == "completed"
    assert repo.get_stage_attempt(unit.id, "author_brief", 1).job_id == legacy.id
    assert repo.list_job_units(legacy.id)[0].status == UnitStatus.COMPLETED


def test_explicit_retry_checks_ownership_again_in_the_binding_transaction(pipeline_app):
    _, repo, _, unit = pipeline_app
    _batch(repo, "old", unit)
    assert repo.update_job("old", status="failed")
    _batch(repo, "new", unit)
    assert repo.update_job("new", status="failed")
    with pytest.raises(ValueError):
        repo.create_job("stale", unit.corpus_id, "queued", {
            "unit_ids": [unit.id], "retry_of": "old",
        }, bind_units=[unit.id])
    assert repo.get_job("stale") is None
    assert repo.list_job_units("new") == [unit]


def test_unhandled_sample_exception_releases_a_resumable_unit(pipeline_app):
    service = _studio(pipeline_app)
    _, repo, _, unit = pipeline_app
    sample = _submit(service, unit)

    def crash(_context):
        _advance(repo, unit, UnitStatus.VALIDATING)
        raise RuntimeError("interrupted sample")

    result = JobWorker(service, handlers={SAMPLE_KIND: crash}).run_once()
    assert result.id == sample.id and result.status == "failed"
    assert can_transition(repo.get_unit(unit.id).status, UnitStatus.AUTHOR_GENERATING)
    assert _submit(service, unit).id != sample.id


def test_direct_sample_cannot_write_a_reserved_first_unit(pipeline_app, fakes, monkeypatch):
    config, repo, _, unit = pipeline_app
    service = ReadingStudioService(config)
    runner = make_runner(pipeline_app, fakes)
    monkeypatch.setattr(service, "unit_runner", lambda index: runner)
    queued = _submit(service, unit)
    with pytest.raises(ValueError):
        service.generate_sample(unit.corpus_id, unit.difficulty, unit.question_types)
    assert fakes.author.brief_calls == 0
    assert repo.list_job_units(queued.id) == [unit]
    result = JobWorker(service).run_once()
    assert result.id == queued.id and result.status == "completed"
    assert repo.get_stage_attempt(unit.id, "author_brief", 1).job_id == queued.id
