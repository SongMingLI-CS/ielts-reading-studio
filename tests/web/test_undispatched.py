"""A stopped batch must expose work that never reached a worker."""
import json

import pytest

from app.models import UnitStatus
from app.pipeline.batch_runner import BatchRunner
from app.pipeline.unit_runner import UnitRunResult


def stopped_batch(service, sample, *, review=False):
    repo = service.repository
    service.config.max_consecutive_failures = 1
    service.approve_sample(sample.corpus_id, sample.id)
    second = repo.list_units(sample.corpus_id)[1]
    last = second.model_copy(update={"id": "not-sent", "ordinal": second.ordinal + 1})
    repo.add_unit(last, ordinal=last.ordinal)
    job = service.create_job(sample.corpus_id, [second.ordinal, last.ordinal], concurrency=1, batch_size=2)
    status = UnitStatus.NEEDS_REVIEW if review else UnitStatus.FAILED
    calls = []

    class Failure:
        def run(self, unit_id, *, job_id):
            calls.append(unit_id)
            assert repo.transition(unit_id, UnitStatus.INDEXED, status)
            return UnitRunResult(unit_id=unit_id, status=status)

    runner = BatchRunner(service.config, repo, service.store, Failure())
    result = runner.run(job["id"])
    assert result.undispatched == [last.id] and last.id not in result.failed
    assert calls == [second.id]
    original = repo.get_job(job["id"])
    assert original["status"] == "completed_with_errors"
    assert set(original["payload"]["incomplete_unit_ids"]) == {second.id, last.id}
    return job["id"], second, last


@pytest.mark.parametrize("review", [True, False])
def test_remaining_work_requires_an_explicit_choice(client, web_service, completed_unit, review):
    jid, attempted, pending = stopped_batch(web_service, completed_unit, review=review)
    repo = web_service.repository
    path = f"/jobs/{jid}"
    page = client.get(path).text
    assert "仅生成未派发单元" in page
    assert ("仅重试失败" in page) == (not review)
    assert "查看并接续" in client.get("/jobs").text
    assert repo.get_job(jid)["payload"]["undispatched_unit_ids"] == [pending.id]
    stats = json.loads((web_service.store.root / f"reports/{jid}-summary.json").read_text("utf8"))
    assert stats["unresolved"] == 1 and stats["undispatched"] == 1
    before = client.get(f"{path}/units").json()
    target = path + "/retry"
    assert client.post(target, data={"scope": "invalid"}).status_code == 422
    assert len(repo.list_jobs(completed_unit.corpus_id)) == 1
    if review:
        assert client.post(target, follow_redirects=False).status_code == 409
    response = client.post(target, data={"scope": "undispatched"}, follow_redirects=False)
    assert response.status_code == 303
    new_id = response.headers["location"].split("/")[-1]
    follow = repo.get_job(new_id)["payload"]
    assert follow["unit_ids"] == [pending.id] and follow["retry_of"] == jid
    assert follow["concurrency"] == 1
    assert client.get(f"{path}/units").json() == before
    assert "仅生成未派发单元" not in client.get(path).text
    assert client.post(target, data={"scope": "undispatched"}, follow_redirects=False).status_code == 409
    assert len(repo.list_jobs(completed_unit.corpus_id)) == 2
    assert [u.id for u in repo.list_job_units(jid, current_only=True)] == [attempted.id]


def test_failed_only_retry_never_buys_the_unsent_work(client, web_service, completed_unit):
    jid, attempted, pending = stopped_batch(web_service, completed_unit)
    old = f"/jobs/{jid}"
    response = client.post(old + "/retry", follow_redirects=False)
    assert response.status_code == 303
    new_id = response.headers["location"].split("/")[-1]
    repo = web_service.repository
    assert repo.get_job(new_id)["payload"]["unit_ids"] == [attempted.id]
    assert [u.id for u in repo.list_job_units(jid, current_only=True)] == [pending.id]
    page = client.get(old).text
    assert "仅重试失败" not in page and "仅生成未派发单元" in page
    assert "查看并接续" in client.get("/jobs").text


def test_missing_dispatch_history_does_not_imply_unstarted(client, web_service, completed_unit):
    jid, _, _ = stopped_batch(web_service, completed_unit)
    repo = web_service.repository
    payload = repo.get_job(jid)["payload"]
    payload.pop("undispatched_unit_ids", None)
    assert repo.update_job(jid, payload=payload)
    path = f"/jobs/{jid}"
    assert "仅生成未派发单元" not in client.get(path).text
    assert client.post(path + "/retry", data={"scope": "undispatched"}, follow_redirects=False).status_code == 409
    assert len(repo.list_jobs(completed_unit.corpus_id)) == 1


def test_revoked_approval_stops_a_continuation(client, web_service, completed_unit):
    jid, _, pending = stopped_batch(web_service, completed_unit)
    repo = web_service.repository
    repo.upsert_review_samples([{"unit_id": completed_unit.id}])
    web_service.decide_sample(completed_unit.id, approved=False)
    response = client.post(f"/jobs/{jid}/retry", data={"scope": "undispatched"}, follow_redirects=False)
    assert response.status_code == 409
    assert repo.get_unit(pending.id).status == UnitStatus.INDEXED
    assert len(repo.list_jobs(completed_unit.corpus_id)) == 1


def test_dispatched_unit_that_remains_indexed_is_not_unsent(web_service, completed_unit):
    service = web_service
    repo = service.repository
    service.approve_sample(completed_unit.corpus_id, completed_unit.id)
    unit = repo.list_units(completed_unit.corpus_id)[1]
    job = service.create_job(completed_unit.corpus_id, [unit.ordinal])

    class Crash:
        def run(self, unit_id, *, job_id):
            raise RuntimeError("no status persisted")

    result = BatchRunner(service.config, repo, service.store, Crash()).run(job["id"])
    assert result.undispatched == [] and result.failed == [unit.id]
    with pytest.raises(ValueError):
        service.continue_undispatched(job["id"])


def test_a_late_success_cannot_restart_dispatch(web_service, completed_unit, monkeypatch):
    import threading

    from app.pipeline import batch_runner

    service = web_service
    service.config.max_consecutive_failures = 1
    repo = service.repository
    service.approve_sample(completed_unit.corpus_id, completed_unit.id)
    original = repo.list_units(completed_unit.corpus_id)[1]
    units = [original] + [
        original.model_copy(update={"id": f"unit-{n}", "ordinal": n}) for n in (3, 4)
    ]
    repo.add_units(units[1:])
    job = service.create_job(completed_unit.corpus_id, [2, 3, 4], concurrency=2, batch_size=3)
    allow_success = threading.Event()
    calls = []
    initial_wait = batch_runner.wait
    barriers = []

    def wait_for_boundary(*args, **kwargs):
        if barriers:
            allow_success.set()
        barriers.append(True)
        return initial_wait(*args, **kwargs)

    monkeypatch.setattr(batch_runner, "wait", wait_for_boundary)

    class Mixed:
        def run(self, unit_id, *, job_id):
            calls.append(unit_id)
            if unit_id == units[1].id:
                assert allow_success.wait(timeout=10)
            state = UnitStatus.FAILED if unit_id == original.id else UnitStatus.COMPLETED
            assert repo.transition(unit_id, UnitStatus.INDEXED, state)
            return UnitRunResult(unit_id=unit_id, status=state)

    outcome = BatchRunner(service.config, repo, service.store, Mixed()).run(job["id"])
    assert set(calls) == {original.id, units[1].id}
    assert outcome.completed == [units[1].id]
    assert outcome.undispatched == [units[2].id]
    assert outcome.failed == [original.id]
    assert repo.get_unit(units[2].id).status == UnitStatus.INDEXED


def test_replaced_sample_requires_a_new_batch(client, web_service, completed_unit):
    jid, _, _ = stopped_batch(web_service, completed_unit)
    repo = web_service.repository
    snapshot = repo.get_job(jid)["payload"]
    snapshot["sample_version"] = "previous-sample"
    assert repo.update_job(jid, payload=snapshot)
    assert client.post(
        f"/jobs/{jid}/retry", data={"scope": "undispatched"}, follow_redirects=False,
    ).status_code == 409
    assert len(repo.list_jobs(completed_unit.corpus_id)) == 1
