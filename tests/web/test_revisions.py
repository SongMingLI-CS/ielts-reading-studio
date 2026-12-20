"""Exercise manual recovery through the real validators and review routes."""

import json
import re

import pytest

from app.models import UnitStatus
from app.storage.repositories import package_digest


def _revision(package):
    doc = package.model_dump(mode="json", include={"source_brief", "passage", "question_groups"})
    passage = doc["passage"]
    passage["title"] = "Revised passage"
    sentence = "Communities protect the local water supply because seasonal rainfall can decline. "
    for par in passage["paragraphs"]:
        par["text"] = sentence * 12
        par["source_ids"] = [row["id"] for kind in ("core_facts", "core_claims") for row in doc["source_brief"][kind]]
    passage["word_count"] = sum(len(row["text"].split()) for row in passage["paragraphs"])
    groups = doc["question_groups"]
    for group in groups:
        for item in group["questions"]:
            item["evidence_quote"] = "water supply"
    groups[0]["options"] = ["i", "ii", "iii", "iv", "v"]
    for q, heading in zip(groups[0]["questions"], groups[0]["options"], strict=False):
        q["answer"] = heading
    for q in groups[1]["questions"]:
        q["answer"] = "TRUE"
    return doc


@pytest.fixture
def failed(web_service, completed_unit):
    uid = completed_unit.id
    web_service.repository.upsert_review_samples([{"unit_id": uid}])
    web_service.decide_sample(uid, approved=False, note="修正证据")
    return completed_unit


def _form(client, unit):
    url = f"/review/{unit.id}/revision"
    page = client.get(url)
    assert page.status_code == 200
    match = re.search(r'name="base_version" value="([0-9a-f]{64})"', page.text)
    assert match
    return url, {"base_version": match[1], "note": "重查了第七题与段落依据"}


def test_rework_checks_input_and_requires_separate_approval(client, web_service, failed):
    uid = failed.id
    url, form = _form(client, failed)
    before = package_digest(failed.package)
    assert form["base_version"] == before
    invalid = _revision(failed.package)
    invalid["question_groups"][1]["questions"][0]["evidence_quote"] = "not in the text"
    bad = client.post(url, data={**form, "content": json.dumps(invalid)})
    assert bad.status_code == 422 and "evidence_quote_not_found" in bad.text
    assert package_digest(web_service.load_package(uid)) == before
    data = {**form, "content": json.dumps(_revision(failed.package))}
    posted = client.post(url, data=data, follow_redirects=False)
    assert posted.status_code == 303, re.findall(r'role="alert"[^>]*>([^<]+)', posted.text)
    assert client.post(url, data=data).status_code == 409
    current = web_service.load_package(uid)
    assert current.passage.title == "Revised passage"
    assert current.quality_report.passed
    assert web_service.build_question_index().stems[0].unit_title == current.passage.title
    assert client.get(f"/practice/{uid}?fresh=1").status_code == 409
    old = client.post(f"/review/{uid}/decide", data={"decision": "pass", "package_version": before})
    assert old.status_code == 409
    web_service.decide_sample(uid, approved=True, note="复核完成", package_version=package_digest(current))
    assert client.get(f"/practice/{uid}?fresh=1").status_code == 200
    assert [row["decision"] for row in web_service.repository.review_history(uid)] == ["rework", "revise", "approve"]
    assert web_service.repository.practice_snapshot(uid, before)


def test_automatic_rejection_can_be_revised_without_requesting_a_model(client, web_service, completed_unit, needs_review_unit):
    uid = needs_review_unit.id
    assert f"/review/{uid}/revision" in client.get("/review").text
    url, form = _form(client, needs_review_unit)
    response = client.post(url, data={**form, "content": json.dumps(_revision(completed_unit.package))},
                           follow_redirects=False)
    assert response.status_code == 303, re.findall(r'role="alert"[^>]*>([^<]+)', response.text)
    assert web_service.repository.get_unit(uid).status == UnitStatus.COMPLETED
    assert web_service.repository.get_review_sample(uid)["status"] == "failed"
    assert client.get(f"/practice/{uid}?fresh=1").status_code == 409
    web_service.decide_sample(uid, approved=True, note="人工核对完成")
    assert client.get(f"/practice/{uid}?fresh=1").status_code == 200
    assert not web_service.repository.list_jobs()


def test_revisions_cannot_override_identity_checks_or_promote_untouched_work(client, web_service, completed_unit):
    uid = completed_unit.id
    url = f"/review/{uid}/revision"
    assert client.get(url).status_code == 409
    assert client.get("/review/unknown/revision").status_code == 404
    web_service.repository.upsert_review_samples([{"unit_id": uid}])
    web_service.decide_sample(uid, approved=False)
    _, form = _form(client, completed_unit)
    content = _revision(completed_unit.package)
    content["unit"] = {"id": "unrelated"}
    content["quality_report"] = {"passed": True}
    assert client.post(url, data={**form, "content": json.dumps(content)}).status_code == 422
    assert client.post(url, data={**form, "content": "{"}).status_code == 422
    assert client.post(url, data={**form, "content": json.dumps(_revision(completed_unit.package)), "note": " "}).status_code == 422
    assert package_digest(web_service.load_package(uid)) == package_digest(completed_unit.package)


def test_revision_retains_earlier_score_and_rejects_a_stale_open_page(client, web_service, completed_unit):
    uid = completed_unit.id
    path = f"/practice/{uid}"
    original = client.post(path + "/submit", json={"attempt_id": "submitted", "answers": {"1": "water supply"}}).json()
    old = package_digest(completed_unit.package)
    web_service.repository.upsert_review_samples([{"unit_id": uid}])
    web_service.decide_sample(uid, approved=False)
    url, form = _form(client, completed_unit)
    response = client.post(url, data={**form, "content": json.dumps(_revision(completed_unit.package))}, follow_redirects=False)
    assert response.status_code == 303
    web_service.decide_sample(uid, approved=True)
    assert client.post(path + "/start", json={"attempt_id": "new", "package_version": old}).status_code == 409
    assert "Revised passage" not in client.get(original["redirect_url"]).text
    assert "Revised passage" in client.get(path + "?fresh=1").text
    assert client.post(path + "/submit", json={"attempt_id": "submitted", "answers": {}}).json() == original


def test_old_report_keeps_score_after_regrading_and_revision(client, web_service, failed):
    uid = failed.id
    path = f"/practice/{uid}"
    repo = web_service.repository
    repo.save_practice_attempt("legacy", uid, status="submitted",
                               score=9, total=12, payload={"answers": {}})

    def verify():
        result = client.get(path + "/result/legacy")
        assert result.status_code == 200
        assert "<strong>9</strong> / 12 题 · 75%" in result.text
        assert "逐题复算仅供参考" in result.text
        history = client.get("/practice/history")
        assert "<td>9 / 12</td>" in history.text and "原始成绩" in history.text
        again = client.post(path + "/submit", json={"attempt_id": "legacy", "answers": {}}).json()
        assert (again["correct"], again["total"]) == (9, 12)
        assert not any(item["correct"] for item in again["results"])
        assert again["reconstructed"] is True
        return result.text

    verify()
    url, form = _form(client, failed)
    response = client.post(url, data={**form, "content": json.dumps(_revision(failed.package))}, follow_redirects=False)
    assert response.status_code == 303
    assert "修订前可用的题包" in verify()
    assert "results" not in repo.get_practice_attempt("legacy")["payload"]


@pytest.mark.parametrize("field", ["empty", "judgement", "option", "number", "group"])
def test_revision_requires_usable_questions(client, web_service, failed, field):
    url, form = _form(client, failed)
    doc = _revision(failed.package)
    groups = doc["question_groups"]
    if field == "empty":
        groups[0]["questions"][0]["prompt"] = "   "
    elif field == "judgement":
        groups[1]["questions"][0]["answer"] = "YES"
    elif field == "option":
        groups[0]["questions"][0]["answer"] = "missing"
    elif field == "number":
        groups[0]["questions"] *= 40
    else:
        groups[2]["questions"] += groups[1]["questions"]
        groups[1]["questions"] = []
    before = package_digest(web_service.load_package(failed.id))
    response = client.post(url, data={**form, "content": json.dumps(doc)}, follow_redirects=False)
    assert response.status_code == 422 and "修订题组" in response.text
    assert package_digest(web_service.load_package(failed.id)) == before
