from __future__ import annotations

import pytest

from app.models import QualityReport, UnitStatus


@pytest.fixture
def sampled_job(web_service, completed_unit):
    """A finished job with one completed unit in the review queue."""
    web_service.repository.create_job(
        "job-sample",
        completed_unit.corpus_id,
        "completed",
        {"unit_ids": [completed_unit.id]},
    )
    web_service.repository.assign_units_to_job([completed_unit.id], "job-sample")
    rows = web_service.sample_job_units("job-sample", size=1)
    return rows


def test_review_queue_explains_itself_when_empty(client):
    page = client.get("/review")

    assert page.status_code == 200
    assert "抽样审阅" in page.text
    assert "队列是空的" in page.text
    assert "再抽一批样本" in page.text


def test_sampling_a_finished_job_fills_the_queue(client, web_service, completed_unit, sampled_job):
    assert [row["unit_id"] for row in sampled_job] == [completed_unit.id]

    page = client.get("/review")
    assert completed_unit.package.passage.title in page.text
    assert f"/practice/{completed_unit.id}/analysis" in page.text
    assert "待审样本（1）" in page.text


def test_sampling_is_stable_and_keeps_existing_decisions(client, web_service, completed_unit, sampled_job):
    again = web_service.sample_job_units("job-sample", size=1)
    assert again == []  # 已经在队列里且未决定，不重复生成

    web_service.decide_sample(completed_unit.id, approved=True, note="看起来没问题")
    rerun = web_service.sample_job_units("job-sample", size=1)

    assert rerun == []  # 已人工审过的不再抽出来覆盖


def test_decide_endpoint_records_pass_and_rework(client, web_service, completed_unit, sampled_job):
    from app.storage.repositories import package_digest

    version = package_digest(completed_unit.package)
    approved = client.post(
        f"/review/{completed_unit.id}/decide",
        data={"decision": "pass", "package_version": version, "note": "第 7 题证据句偏弱但可接受"},
        follow_redirects=False,
    )
    assert approved.status_code == 303
    assert "decided=passed" in approved.headers["location"]
    sample = web_service.repository.get_review_sample(completed_unit.id)
    assert sample["status"] == "passed"
    assert "第 7 题" in sample["payload"]

    rework = client.post(
        f"/review/{completed_unit.id}/decide",
        data={"decision": "rework", "package_version": version, "note": "第 7 题必须重做"},
        follow_redirects=False,
    )
    assert rework.status_code == 303
    assert "decided=failed" in rework.headers["location"]
    assert web_service.repository.get_review_sample(completed_unit.id)["status"] == "failed"


def test_decide_rejects_unknown_unit_and_bad_decision(client, completed_unit, sampled_job):
    assert client.post("/review/missing-unit/decide", data={"decision": "pass"}).status_code == 404
    assert (
        client.post(
            f"/review/{completed_unit.id}/decide", data={"decision": "maybe"}
        ).status_code
        == 422
    )


def test_sample_endpoint_needs_a_job(client):
    response = client.post("/review/sample")

    assert response.status_code == 409
    assert "sample" in response.text or "job" in response.text.lower()


def test_sample_endpoint_reports_jobs_without_completed_units(client, web_service, sample_txt):
    import_response = web_service.import_source(sample_txt)
    web_service.repository.create_job(
        "job-idle", import_response.corpus.id, "queued", {"unit_ids": []}
    )

    response = client.post("/review/sample")

    assert response.status_code == 409


def test_similarity_page_lists_duplicate_questions(client, web_service, completed_unit, tmp_path):
    duplicate = completed_unit.package.model_copy(deep=True)
    unit = duplicate.unit.model_copy(
        update={"id": "duplicate-unit", "ordinal": 9, "status": UnitStatus.COMPLETED}
    )
    prompt = "Which two measures did the city council adopt to reduce household water use?"
    for group in duplicate.question_groups:
        for question in group.questions:
            question.prompt = prompt
    for group in completed_unit.package.question_groups:
        for question in group.questions:
            question.prompt = prompt
    web_service.store.write_package(
        completed_unit.id,
        completed_unit.package.model_copy(
            update={"quality_report": QualityReport(passed=True)}
        ),
    )
    web_service.repository.add_unit(unit)
    web_service.store.write_package(
        unit.id, duplicate.model_copy(update={"unit": unit, "quality_report": QualityReport(passed=True)})
    )

    page = client.get("/review/similarity")

    assert page.status_code == 200
    assert "相似题目" in page.text
    assert "100% 相似" in page.text
    assert "/practice/duplicate-unit/analysis" in page.text


def test_similarity_page_accepts_a_threshold(client, completed_unit):
    page = client.get("/review/similarity?threshold=0.95")

    assert page.status_code == 200
    assert "95%" in page.text
    assert client.get("/review/similarity?threshold=5").status_code == 422


def test_rework_stops_new_delivery_but_keeps_attempts(client, web_service, completed_unit, sampled_job):
    uid = completed_unit.id
    path = f"/practice/{uid}"
    first = client.post(path + "/submit", json={"attempt_id": "earlier", "answers": {"1": "water supply"}})
    assert first.status_code == 200
    draft = client.post(path + "/start", json={"attempt_id": "existing"})
    assert draft.status_code == 200
    web_service.approve_sample(completed_unit.corpus_id, uid)
    web_service.decide_sample(uid, approved=False, note="改题")
    assert not web_service.is_corpus_approved(completed_unit.corpus_id)
    assert client.get(path + "?fresh=1").status_code == 409
    for endpoint in ("start", "save", "submit"):
        assert client.post(path + "/" + endpoint, json={"attempt_id": "new-" + endpoint}).status_code == 409
    assert client.get(path + "?attempt=existing").status_code == 200
    assert client.get(first.json()["redirect_url"]).status_code == 200
    assert client.get(path + "/analysis").status_code == 200
    assert client.post("/exports", data={"unit_ids": uid, "format": "html"}).status_code == 409
    with pytest.raises(ValueError):
        web_service.export_job("job-sample", {"json"})
    with pytest.raises(ValueError):
        web_service.approve_sample(completed_unit.corpus_id, uid)
    assert web_service.repository.get_practice_attempt("new-submit") is None
    web_service.decide_sample(uid, approved=True, note="核对后通过")
    assert client.get(path + "?fresh=1").status_code == 200
    assert web_service.is_corpus_approved(completed_unit.corpus_id)
    assert len(web_service.repository.review_history(uid)) == 2


def test_practice_version_and_original_grade_are_frozen(client, web_service, completed_unit, monkeypatch):
    from app.web import routes_practice

    path = f"/practice/{completed_unit.id}"
    state = client.post(path + "/start", json={"attempt_id": "pinned"}).json()
    package = completed_unit.package.model_copy(deep=True)
    package.passage.title = "A new edition"
    package.question_groups[0].questions[0].answer = "changed"
    package.question_groups[0].questions[0].acceptable_answers = ["changed"]
    web_service.store.write_package(completed_unit.id, package)
    assert "A new edition" not in client.get(path + "?attempt=pinned").text
    data = {"attempt_id": "pinned", "revision": state["revision"], "answers": {"1": "water supply"}}
    saved = client.post(path + "/submit", json=data)
    assert saved.status_code == 200 and saved.json()["correct"] == 1
    assert "A new edition" in client.get(path + "?fresh=1").text
    monkeypatch.setattr(routes_practice, "mark", lambda *_args: False)
    assert client.post(path + "/submit", json=data).json() == saved.json()
    assert "A new edition" not in client.get(saved.json()["redirect_url"]).text
    assert routes_practice._scored_attempts(web_service)[0]["correct"] == 1
    assert client.get(path + "/state/pinned").json().get("results") is None


def test_stale_review_cannot_pass_another_package(client, web_service, sampled_job, completed_unit):
    uid = completed_unit.id
    page = client.get("/review").text
    import re
    fingerprint = re.search(r'name="package_version" value="([a-f0-9]{64})"', page)
    assert fingerprint
    changed = completed_unit.package.model_copy(deep=True)
    changed.passage.title = "Another edition"
    web_service.store.write_package(uid, changed)
    response = client.post(f"/review/{uid}/decide", data={
        "decision": "pass", "package_version": fingerprint.group(1),
    })
    assert response.status_code == 409
    assert not web_service.repository.review_history(uid)


def test_changed_edition_invalidates_prior_approval(client, web_service, completed_unit, sampled_job):
    from app.storage.repositories import package_digest

    uid = completed_unit.id
    prior = package_digest(completed_unit.package)
    web_service.approve_sample(completed_unit.corpus_id, uid)
    web_service.decide_sample(uid, approved=True)
    revised = completed_unit.package.model_copy(deep=True)
    revised.passage.title = "New edition"
    web_service.store.write_package(uid, revised)
    assert not web_service.is_corpus_approved(completed_unit.corpus_id)
    assert client.get(f"/practice/{uid}?fresh=1").status_code == 409
    assert client.post(f"/review/{uid}/decide", data={"decision": "pass"}).status_code == 409
    web_service.decide_sample(uid, approved=True)
    assert client.post(f"/practice/{uid}/start", json={
        "attempt_id": "stale", "package_version": prior,
    }).status_code == 409
    assert client.post(f"/practice/{uid}/submit", data={
        "attempt_id": "stale", "package_version": prior,
    }).status_code == 409
    assert not web_service.is_corpus_approved(completed_unit.corpus_id)
    web_service.approve_sample(completed_unit.corpus_id, uid)
    assert web_service.is_corpus_approved(completed_unit.corpus_id)


def test_snapshot_survives_missing_current_package(client, web_service, completed_unit, monkeypatch):
    uid = completed_unit.id
    path = f"/practice/{uid}"
    first = client.post(path + "/submit", json={"attempt_id": "immutable", "answers": {}})
    assert first.status_code == 200

    def unavailable(*_args):
        raise FileNotFoundError("removed in fixture")

    monkeypatch.setattr(web_service, "load_package", unavailable)
    assert client.get(first.json()["redirect_url"]).status_code == 200
    assert client.get(path + "/analysis?attempt=immutable").status_code == 200
    assert client.get(path + "?fresh=1").status_code == 404


def test_index_notices_a_new_edition_with_the_same_id(web_service, completed_unit):
    uid = completed_unit.id
    old = web_service.build_question_index().stems[0].prompt
    package = web_service.load_package(uid)
    package.question_groups[0].questions[0].prompt = old + " newly edited"
    web_service.store.write_package(uid, package)
    items = web_service.build_question_index().stems
    assert items[0].prompt.endswith("newly edited")
    assert len(items) == len(web_service.build_question_index(refresh=True).stems)
