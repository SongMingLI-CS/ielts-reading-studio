"""Use temporary test corpora only. No model calls are expected."""

import pytest

from app.models import UnitStatus
from app.pipeline.tasks import queue_sample


def _failed_batch(web_service, completed_unit):
    repo = web_service.repository
    corpus_id = completed_unit.corpus_id
    web_service.approve_sample(corpus_id, completed_unit.id)
    first, second = repo.list_units(corpus_id)[:2]
    assert first.id == completed_unit.id
    assert repo.transition(second.id, UnitStatus.INDEXED, UnitStatus.FAILED)
    repo.create_job("original", corpus_id, "completed_with_errors", {
        "unit_ids": [first.id, second.id], "ordinals": [first.ordinal, second.ordinal],
    })
    assert repo.assign_units_to_job([first.id, second.id], "original") == 2
    return second


def test_job_pages_keep_original_progress_after_the_retry_succeeds(client, web_service, completed_unit):
    second = _failed_batch(web_service, completed_unit)
    original = client.get("/jobs/original/units").json()
    response = client.post("/jobs/original/retry", follow_redirects=False)
    assert response.status_code == 303
    retry_path = response.headers["location"]
    assert web_service.repository.transition(second.id, UnitStatus.FAILED, UnitStatus.COMPLETED)
    assert web_service.repository.update_job(retry_path.split("/")[-1], status="completed")
    assert client.get("/jobs/original/units").json() == original
    assert "1 / 2 单元完成" in client.get("/jobs").text
    old = client.get("/jobs/original").text
    assert "仅重试失败" not in old
    assert "已转交" in old
    units = client.get(f"{retry_path}/units").json()["units"]
    assert [row["id"] for row in units] == [second.id]
    assert units[0]["status"] == "completed"
    assert client.post("/jobs/original/retry", follow_redirects=False).status_code == 409
    assert len(web_service.repository.list_jobs(completed_unit.corpus_id)) == 2


def test_failed_sample_has_its_own_recovery_entry(client, web_service, sample_txt):
    unit = web_service.import_source(sample_txt).units[0]
    job = queue_sample(web_service, unit.corpus_id, unit.difficulty, unit.question_types)
    assert web_service.repository.transition(unit.id, UnitStatus.INDEXED, UnitStatus.FAILED)
    assert web_service.repository.update_job(job.id, status="failed")
    page = client.get(f"/jobs/{job.id}")
    assert page.status_code == 200
    assert "仅重试失败" not in page.text
    assert f"/corpora/{unit.corpus_id}/configure" in page.text
    assert client.post(f"/jobs/{job.id}/retry", follow_redirects=False).status_code == 409
    assert len(web_service.repository.list_jobs(unit.corpus_id)) == 1


def test_reuse_rechecks_current_approval_and_preserves_question_order(web_service, completed_unit):
    corpus_id = completed_unit.corpus_id
    web_service.approve_sample(corpus_id, completed_unit.id)
    first, second = web_service.repository.list_units(corpus_id)[:2]
    args = {"corpus_id": corpus_id, "ordinals": [second.ordinal], "idempotency_key": "same"}
    accepted = web_service.create_job(**args)
    assert web_service.create_job(**args)["id"] == accepted["id"]
    with pytest.raises(PermissionError):
        web_service.create_job(**args, question_types=list(reversed(first.question_types)))
    web_service.repository.upsert_review_samples([{"unit_id": first.id}])
    web_service.decide_sample(first.id, approved=False)
    with pytest.raises(PermissionError):
        web_service.create_job(**args)
    assert len(web_service.repository.list_jobs(corpus_id)) == 1
