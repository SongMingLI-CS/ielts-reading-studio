"""Durable batch and sample invariants using temporary SQLite and fake agents."""

import json
from types import SimpleNamespace

import pytest

from app.models import UnitStatus
from app.pipeline.batch_runner import BatchRunner
from app.pipeline.queue import JobQueue
from app.pipeline.tasks import queue_sample, sample_status_path
from app.pipeline.unit_runner import UnitRunResult
from app.pipeline.worker import JobWorker
from tests.pipeline.test_queue import expire_lease


class LyingRunner:
    def run(self, unit_id, *, job_id):
        return UnitRunResult(unit_id=unit_id, status=UnitStatus.COMPLETED)


def test_success_is_reconciled_against_the_durable_units(pipeline_app):
    config, repo, store, unit = pipeline_app
    repo.create_job("j", unit.corpus_id, "queued", {"unit_ids": [unit.id]})
    repo.assign_units_to_job([unit.id], "j")
    result = BatchRunner(config, repo, store, LyingRunner()).run("j")
    assert repo.get_job("j")["status"] == "completed_with_errors"
    assert unit.id not in result.completed


def test_legacy_overflow_cannot_finish_or_spend(pipeline_app):
    config, repo, store, unit = pipeline_app
    repo.add_unit(unit.model_copy(update={"id": "u2", "ordinal": 2}))
    ids = [unit.id, "u2"]
    repo.create_job("j", unit.corpus_id, "queued", {"unit_ids": ids, "batch_size": 1})
    repo.assign_units_to_job(ids, "j")
    result = BatchRunner(config, repo, store, LyingRunner()).run("j")
    assert not result.completed and result.blocked
    assert repo.get_job("j")["status"] == "blocked"


def test_invalid_binding_rolls_back_entire_job(pipeline_app):
    _, repo, _, unit = pipeline_app
    with pytest.raises(ValueError):
        repo.create_job("j", unit.corpus_id, "queued", {"unit_ids": [unit.id, "missing"]},
                        bind_units=[unit.id, "missing"])
    assert repo.get_job("j") is None
    assert repo.list_job_units("j") == []


def test_active_ownership_rejects_overlap_but_terminal_key_can_restart(pipeline_app):
    _, repo, _, unit = pipeline_app
    ids = [unit.id]
    def submit(identifier, key):
        repo.create_job(identifier, unit.corpus_id, "queued", {"unit_ids": ids},
                        idempotency_key=key, bind_units=ids)
    submit("j", "request")
    with pytest.raises(ValueError):
        submit("overlap", "different")
    assert repo.get_job("overlap") is None
    assert repo.list_job_units("j")[0].id == unit.id
    assert JobQueue(repo.database).cancel("j")
    submit("next", "request")
    assert JobQueue(repo.database).find_by_idempotency_key("request").id == "next"


def test_recovery_only_rewinds_the_expired_owner(pipeline_app):
    _, repo, _, unit = pipeline_app
    queue = JobQueue(repo.database)
    repo.add_unit(unit.model_copy(update={"id": "u2", "ordinal": 2}))
    for name, uid in (("a", unit.id), ("b", "u2")):
        repo.create_job(name, unit.corpus_id, "queued", {"unit_ids": [uid]})
        repo.assign_units_to_job([uid], name)
        assert queue.claim(name).id == name
        assert repo.transition(uid, UnitStatus.INDEXED, UnitStatus.AUTHOR_GENERATING)
    expire_lease(repo.database, "a")
    assert not queue.heartbeat("a", "a")
    assert queue.reclaim_expired() == ["a"]
    assert repo.get_unit(unit.id).status == UnitStatus.INDEXED
    assert repo.get_unit("u2").status == UnitStatus.AUTHOR_GENERATING


def test_paused_lease_cannot_be_reclaimed_before_draining(pipeline_app):
    _, repo, _, unit = pipeline_app
    queue = JobQueue(repo.database)
    queue.enqueue(corpus_id=unit.corpus_id, job_id="j")
    queue.claim("first")
    assert queue.request_pause("j")
    assert not queue.resume("j")
    assert queue.release("j", "first")
    assert queue.resume("j")
    assert queue.claim("second").id == "j"


@pytest.mark.parametrize("state", [UnitStatus.NEEDS_REVIEW, UnitStatus.FAILED])
def test_sample_business_failure_survives_worker_finish(pipeline_app, state):
    config, repo, store, unit = pipeline_app
    queue = JobQueue(repo.database)
    service = SimpleNamespace(
        database=repo.database, repository=repo, store=store, config=config, queue=queue,
        generate_sample=lambda *args: UnitRunResult(unit_id=unit.id, status=state, error_code="quality"),
    )
    queue_sample(service, unit.corpus_id, unit.difficulty, unit.question_types)
    final = JobWorker(service, queue=queue).run_once()
    assert final.status == "failed"
    result = json.loads(sample_status_path(service, unit.corpus_id).read_text("utf8"))
    assert result["status"] == state.value
    assert result["unit_id"] == unit.id


def test_cancelled_handler_cannot_commit_late_unit_or_package(pipeline_app):
    config, repo, store, unit = pipeline_app
    queue = JobQueue(repo.database)
    repo.create_job("j", unit.corpus_id, "queued", {"unit_ids": [unit.id]})
    repo.assign_units_to_job([unit.id], "j")
    def handler(context):
        assert queue.cancel("j")
        repo.transition(unit.id, UnitStatus.INDEXED, UnitStatus.AUTHOR_GENERATING)
        store.write_package(unit.id, {"late": True})
    service = SimpleNamespace(database=repo.database, config=config, store=store)
    finished = JobWorker(service, queue=queue, handlers={"reading_generation": handler}).run_once()
    assert finished.status == "cancelled"
    assert repo.get_unit(unit.id).status == UnitStatus.INDEXED
    assert not (store.root / "packages" / f"{unit.id}.json").exists()


def test_two_calls_on_one_agent_do_not_exchange_usage(pipeline_app):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.agents.author import AuthorAgent
    from app.models import SourceBrief
    from tests.fixtures.agent_payloads import brief_payload

    config, _, _, _ = pipeline_app
    barrier = Barrier(2)
    agent = AuthorAgent(SimpleNamespace(complete_json=lambda arg: arg), config)
    def call(marker):
        agent._call(SimpleNamespace(payload=brief_payload(), response_id=marker), SourceBrief)
        barrier.wait(timeout=5)
        return agent.last_result.response_id
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(call, ["one", "two"])) == ["one", "two"]


def test_failure_after_a_billable_response_keeps_usage(pipeline_app, fakes):
    from app.agents.base import AgentSchemaError, ModelResult
    from tests.pipeline.test_unit_runner import make_runner

    _, repo, _, unit = pipeline_app
    def invalid(*args):
        fakes.author.last_result = ModelResult(
            model="fake", payload={}, raw_text="{}", input_tokens=17, output_tokens=3,
            finish_reason="stop", response_id="fixture",
        )
        raise AgentSchemaError("invalid brief")
    fakes.author.create_brief = invalid
    assert make_runner(pipeline_app, fakes).run(unit.id).status == UnitStatus.FAILED
    assert [(u.input_tokens, u.output_tokens) for u in repo.list_usage_records(unit.id)] == [(17, 3)]


def test_diagnostic_write_failure_cannot_drop_paid_receipt(pipeline_app, fakes, monkeypatch):
    from app.agents.base import ModelResult
    from tests.pipeline.test_unit_runner import make_runner

    _, repo, store, unit = pipeline_app
    create = fakes.author.create_brief

    def paid(*args, **kwargs):
        fakes.author.last_result = ModelResult(
            payload={}, raw_text="{}", input_tokens=5, output_tokens=3, usage_known=True
        )
        return create(*args, **kwargs)

    def unavailable(*args):
        raise OSError("diagnostic storage full")

    monkeypatch.setattr(fakes.author, "create_brief", paid)
    monkeypatch.setattr(store, "write_raw_response", unavailable)
    with pytest.raises(OSError):
        make_runner(pipeline_app, fakes).run(unit.id)
    receipts = repo.list_usage_records(unit.id)
    assert len(receipts) == 1 and receipts[0].input_tokens == 5 and receipts[0].usage_known
