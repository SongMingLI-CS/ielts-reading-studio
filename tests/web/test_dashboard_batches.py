"""Regression coverage for completed packages and pinned history on the dashboard."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event, update

from app.models import QualityReport, VocabularyEntry
from app.storage.database import practice_versions
from app.storage.repositories import PackageUnavailable
from app.web.routes_practice import _scored_attempts, _transition
from app.web.schemas import PracticeSubmission


def _submit(service, package, name, *, draft=False):
    answers = {"1": "water supply", "2": "water supply"} if draft else {
        str(i): "wrong" if i == 5 else "water supply" for i in range(1, 13)
    }
    return _transition(
        service, package, name, "save" if draft else "submit",
        PracticeSubmission(answers=answers, elapsed_seconds=504),
    )


def _extra_package(service, package, i):
    unit = package.unit.model_copy(update={"id": f"batch-{i}", "ordinal": 1000+i})
    service.repository.add_unit(unit)
    return package.model_copy(update={"unit": unit})


def test_history_queries_follow_batches_not_package_count(client, web_service, completed_unit):
    package = completed_unit.package
    _submit(web_service, package, "first")
    _submit(web_service, package, "again")
    selects = []

    def count(_connection, _cursor, statement, parameters, *_):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append((statement, len(parameters)))

    engine = web_service.database.engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        for n in (1, 20, 101):
            if n > 1:
                for i in range(1 if n == 20 else 20, n):
                    other = _extra_package(web_service, package, i)
                    web_service.store.write_package(other.unit.id, other)
                    _submit(web_service, other, f"attempt-{i}")
            selects.clear()
            page = client.get("/")
            assert page.status_code == 200 and 'data-kind="redo"' in page.text
            assert f"<span>错题复习</span><strong>{n} 题</strong>" in page.text
            assert f"{n} 篇练习 · 1 份材料" in page.text
            if n == 1:
                first = len(selects)
            actual = len(selects)
            assert actual <= first + (3 if n > 96 else 0), (n, first, actual)
            assert all(params <= 96 for _, params in selects)
            assert sum("FROM practice_versions" in sql for sql, _ in selects) == (2 if n > 96 else 1)
    finally:
        event.remove(engine, "before_cursor_execute", count)


def test_pinned_history_and_draft_do_not_follow_current_revision(client, web_service, completed_unit):
    uid, original = completed_unit.id, completed_unit.package
    repo = web_service.repository
    before = _submit(web_service, original, "original")
    _submit(web_service, original, "draft", draft=True)
    repo.upsert_review_samples([{"unit_id": uid}])
    web_service.decide_sample(uid, approved=False)
    revised = original.model_copy(deep=True)
    revised.passage.title = "New edition"
    revised.passage.vocabulary = [VocabularyEntry(word="fountain", part_of_speech="n.", chinese_meaning="喷泉")]
    revised.question_groups[0].questions[0].answer = "new answer"
    repo.save_revision(original.unit, original, revised, "fixture")
    repo.set_vocabulary_mark("fountain", "saved")
    page = client.get("/")
    assert 'data-kind="resume"' in page.text and "继续第 3 题" in page.text
    assert f"<h2>{original.passage.title}</h2>" in page.text and "?fresh=1" not in page.text
    assert "<span>生词本</span><strong>1 词</strong>" in page.text
    assert "<span>错题复习</span><strong>1 题</strong>" in page.text
    assert client.get(f"/practice/{uid}?fresh=1").status_code == 409
    web_service.decide_sample(uid, approved=True)
    _submit(web_service, revised, "current")
    rows = _scored_attempts(web_service)
    assert {row["attempt"]["id"]: (row["package"].passage.title, row["correct"]) for row in rows} == {
        "original": (original.passage.title, 11), "current": ("New edition", 10)
    }
    assert "<span>错题复习</span><strong>3 题</strong>" in client.get("/").text
    # A corrupt historical version must not fall back to the new grading key.
    with web_service.database.engine.begin() as conn:
        conn.execute(update(practice_versions).where(
            practice_versions.c.digest == before["payload"]["package_version"]
        ).values(package="{}"))
    assert [row["attempt"]["id"] for row in _scored_attempts(web_service)] == ["current"]
    page = client.get("/")
    assert 'data-kind="redo"' in page.text and "<h2>New edition</h2>" in page.text
    assert "<span>错题复习</span><strong>2 题</strong>" in page.text


def test_missing_failed_and_foreign_packages_never_replace_legacy_answers(web_service, completed_unit):
    uid, package = completed_unit.id, completed_unit.package
    repo = web_service.repository
    missing = _extra_package(web_service, package, 1)
    rejected = _extra_package(web_service, package, 2)
    rejected = rejected.model_copy(update={"quality_report": QualityReport(passed=False)})
    web_service.store.write_package(rejected.unit.id, rejected)
    good = _submit(web_service, package, "good")
    for unit_id in (uid, missing.unit.id, rejected.unit.id):
        repo.save_practice_attempt(
            "legacy-"+unit_id, unit_id, status="submitted", payload={"answers": {"1": "water supply"}},
            score=7, total=12,
        )
    for version in (good["payload"]["package_version"], "f"*64):
        repo.save_practice_attempt(
            "wrong-"+version, missing.unit.id, status="submitted", payload={"package_version": version},
        )
    rows = _scored_attempts(web_service)
    assert {row["attempt"]["id"]: row["correct"] for row in rows} == {"good": 11, "legacy-"+uid: 7}
    assert all(row["unit"].id == uid for row in rows)


def test_batch_is_bounded_isolated_and_restored_after_exception(web_service, completed_unit):
    repo = web_service.repository
    uid = completed_unit.id
    with pytest.raises(ValueError, match="too large"), repo.package_reads([(uid, "")]*97):
        pytest.fail("oversized batch")
    with pytest.raises(PackageUnavailable), repo.package_reads([(uid, ""), (uid, "f"*64)]):
        assert repo.get_review_sample(uid) is None
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(repo.upsert_review_samples, [{"unit_id": uid}]).result() == 1
            assert pool.submit(repo.get_review_sample, uid).result()["status"] == "pending"
        assert repo.get_review_sample(uid) is None
        with repo.package_reads([(uid, "")]):
            assert repo.get_review_sample(uid)["status"] == "pending"
        assert repo.get_review_sample(uid) is None
        repo.practice_snapshot(uid, "f"*64)
    assert repo.get_review_sample(uid)["status"] == "pending"
