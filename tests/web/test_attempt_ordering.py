"""The newest draft or submission must win even within one SQLite timestamp second."""
import datetime as dt
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from app.storage import repositories
from app.storage.database import practice_attempts


@pytest.fixture
def fixed_second(monkeypatch):
    now = dt.datetime(2026, 8, 9, 10, 11, 12, tzinfo=dt.UTC)

    class Clock:
        @staticmethod
        def now(tz):
            nonlocal now
            now += dt.timedelta(microseconds=500)
            return now.astimezone(tz)

    monkeypatch.setattr(repositories, "dt", SimpleNamespace(datetime=Clock, UTC=dt.UTC))


def test_resume_uses_latest_saved_revision_for_same_passage(client, completed_unit, fixed_second):
    unit = completed_unit.id
    path = f"/practice/{unit}"
    for name, n, revision in (("z-old", 1, None), ("a-new", 2, None), ("a-new", 3, 1)):
        response = client.post(path+"/save", json={
            "attempt_id": name, "answers": {str(i): "water supply" for i in range(1, n+1)},
            "revision": revision,
        })
        assert response.status_code == 200
    assert "已答 3 / 12 题" in client.get("/").text
    assert 'data-attempt-id="a-new"' in client.get(path).text
    assert 'data-attempt-id="z-old"' in client.get(path+"?attempt=z-old").text


@pytest.mark.parametrize("action", ["save", "submit"])
def test_latest_passage_wins_across_units(client, web_service, completed_unit, fixed_second, action):
    package = completed_unit.package
    other = package.unit.model_copy(update={"id": "other-passage", "ordinal": 901})
    web_service.repository.add_unit(other)
    web_service.store.write_package(other.id, package.model_copy(update={"unit": other}))
    for uid, aid in ((completed_unit.id, "z-old"), (other.id, "a-new")):
        response = client.post(f"/practice/{uid}/{action}", json={
            "attempt_id": aid, "answers": {"1": "water supply"},
        })
        assert response.status_code == 200
    home = client.get("/").text
    suffix = "?fresh=1" if action == "submit" else ""
    assert f'href="/practice/{other.id}{suffix}"' in home
    current, previous = web_service.repository.list_practice_attempts()
    assert current["id"] == "a-new" and current["updated_at"] > previous["updated_at"]
    assert current["updated_at"].replace(microsecond=0) == previous["updated_at"].replace(microsecond=0)


def test_legacy_upsert_records_new_time_and_ties_are_stable(web_service, completed_unit, fixed_second):
    repo, uid = web_service.repository, completed_unit.id
    for aid in ("a", "z", "a"):
        repo.save_practice_attempt(aid, uid, status="in_progress", payload={"answers": {}})
    first, second = repo.list_practice_attempts(uid)
    assert first["id"] == "a" and first["updated_at"] > second["updated_at"]
    # Existing second-only backups cannot reveal their true ordering. Test the documented fallback.
    stamp = dt.datetime(2025, 2, 1, 12, 0, tzinfo=dt.UTC)
    with web_service.database.engine.begin() as conn:
        conn.execute(update(practice_attempts).values(created_at=stamp, updated_at=stamp))
    for scope in (None, uid):
        assert [row["id"] for row in repo.list_practice_attempts(scope)] == ["z", "a"]
