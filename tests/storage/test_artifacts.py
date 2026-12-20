from __future__ import annotations

import json

from app.models import SourceBrief
from app.storage.artifacts import ArtifactStore


def test_write_json_is_atomic_and_utf8(tmp_path):
    store = ArtifactStore(tmp_path)

    path = store.write_json("packages/u1.json", {"title": "水资源"})

    assert json.loads(path.read_text(encoding="utf-8"))["title"] == "水资源"
    assert list(path.parent.glob("*.tmp")) == []


def test_raw_response_path_is_scoped_to_unit_stage_and_attempt(tmp_path):
    store = ArtifactStore(tmp_path)

    path = store.write_raw_response("unit-1", "author", 2, {"response": "ok"})

    assert path == tmp_path / "raw_responses" / "unit-1" / "author-attempt-2.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"response": "ok"}


def test_canonical_artifacts_accept_pydantic_models(tmp_path):
    store = ArtifactStore(tmp_path)
    brief = SourceBrief(prohibited_inventions=["invented detail"])

    package_path = store.write_package("unit-1", brief)
    stage_path = store.write_stage_payload("unit-1", "author", 1, brief)

    assert json.loads(package_path.read_text(encoding="utf-8"))["prohibited_inventions"] == ["invented detail"]
    assert json.loads(stage_path.read_text(encoding="utf-8"))["prohibited_inventions"] == ["invented detail"]


def test_gate_rechecks_the_original_name_if_its_parent_appears(tmp_path, monkeypatch):
    """Simulate a parent created between two OS lookups for a missing file."""
    from pathlib import Path

    root = tmp_path.resolve()
    target = root / ".locks" / "first.lock"
    resolve = Path.resolve
    seen = []

    def concurrent_resolve(path, *args, **kwargs):
        if path == target:
            seen.append(path)
            if not target.parent.exists():
                target.parent.mkdir()
                # A Windows extended drive spelling compares unequal to the
                # ordinary drive. Model the mismatch on all operating systems.
                return root.parent / "unverified-alias" / target.name
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", concurrent_resolve)
    with ArtifactStore(root)._file_gate(".locks/first.lock"):
        assert target.is_file()
    assert seen == [target, target]


def test_gate_still_rejects_a_destination_outside_the_store(tmp_path):
    import pytest

    root = tmp_path / "artifacts"
    root.mkdir()
    with (
        pytest.raises(ValueError, match="within the artifact root"),
        ArtifactStore(root)._file_gate("../outside.lock"),
    ):
        raise AssertionError("the lock must not be acquired")
    assert not (tmp_path / "outside.lock").exists()
