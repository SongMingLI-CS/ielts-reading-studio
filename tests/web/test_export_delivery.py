"""Only artifacts explicitly published by the exporter may be delivered."""
import io
import json
import zipfile
from pathlib import Path

import pytest


def exported(client, completed_unit, web_service, fmt="html"):
    result = client.post("/exports", data={"unit_ids": completed_unit.id, "format": fmt},
                         follow_redirects=False)
    assert result.status_code == 303
    batch = result.headers["location"].split("created=")[1].split(":")[0]
    directory = web_service.config.output_dir / "exports" / batch
    path = directory / f"{completed_unit.id}.{fmt}"
    assert path.is_file()
    return path, f"/exports/file/{batch}/{path.name}", f"/exports/bundle/{batch}"


@pytest.mark.parametrize("fmt", ["html", "json", "docx"])
def test_only_registered_files_are_listed_and_delivered(client, completed_unit, web_service, fmt):
    path, link, bundle = exported(client, completed_unit, web_service, fmt)
    batch = path.parent.name
    (path.parent / "extra.json").write_text("unused", encoding="utf-8")
    (path.parent / "sub").mkdir()
    (path.parent / "sub" / "other.html").write_text("unused", encoding="utf-8")
    listing = client.get("/exports").text
    assert link in listing
    assert "extra.json" not in listing and "other.html" not in listing
    for extra in ["extra.json", "sub/other.html", "studio-delivery.json"]:
        assert client.get(f"/exports/file/{batch}/{extra}").status_code == 404
    assert client.get(link).content == path.read_bytes()
    response = client.get(bundle)
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == [f"{batch}/{path.name}"]
        assert archive.read(archive.namelist()[0]) == path.read_bytes()


def test_changed_file_same_length_blocks_both_downloads(client, completed_unit, web_service):
    path, link, bundle = exported(client, completed_unit, web_service)
    previous = path.read_bytes()
    path.write_bytes(b"!" * len(previous))
    for url in (link, bundle):
        assert client.get(url).status_code == 409
    path.write_bytes(previous)
    assert client.get(link).content == previous


@pytest.mark.parametrize("problem", ["missing", "invalid", "wrong_batch", "duplicate", "linked", "bad_row"])
def test_incomplete_or_ambiguous_receipts_fail_closed(
    client, completed_unit, web_service, problem, monkeypatch,
):
    path, link, bundle = exported(client, completed_unit, web_service)
    manifest = path.parent / "studio-delivery.json"
    doc = json.loads(manifest.read_text(encoding="utf-8"))
    if problem == "missing":
        manifest.unlink()
    elif problem == "invalid":
        manifest.write_text("{", encoding="utf-8")
    elif problem == "bad_row":
        doc["files"][0] = []
        manifest.write_text(json.dumps(doc), encoding="utf-8")
    elif problem == "linked":
        original = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda item: item == manifest or original(item))
    else:
        if problem == "wrong_batch":
            doc["batch"] += "-other"
        else:
            doc["files"].append(doc["files"][0])
        manifest.write_text(json.dumps(doc), encoding="utf-8")
    assert link not in client.get("/exports").text
    assert client.get(link).status_code == 404
    assert client.get(bundle).status_code == 404


def test_unregistered_old_outputs_survive_but_are_not_published(client, web_service):
    directory = web_service.config.output_dir / "exports" / "manual-old"
    directory.mkdir(parents=True)
    path = directory / "old.json"
    path.write_text("{}", encoding="utf-8")
    assert client.get("/exports/file/manual-old/old.json").status_code == 404
    assert client.get("/exports/bundle/manual-old").status_code == 404
    assert "重新导出" in client.get("/exports").text
    assert path.read_text(encoding="utf-8") == "{}"


def test_different_batches_with_same_unit_are_independent(client, completed_unit, web_service):
    first, link1, _ = exported(client, completed_unit, web_service)
    second, link2, _ = exported(client, completed_unit, web_service)
    assert first.name == second.name and first.parent != second.parent
    first.write_bytes(b"altered")
    assert client.get(link1).status_code == 409
    assert client.get(link2).content == second.read_bytes()


def test_repeated_selection_produces_one_receipt(client, completed_unit, web_service):
    result = client.post("/exports", data={"unit_ids": [completed_unit.id] * 2, "format": "json"},
                         follow_redirects=False)
    assert result.status_code == 303
    assert result.headers["location"].endswith(":1")


def test_aborted_export_is_not_published(client, completed_unit, web_service, monkeypatch):
    def abort(*args, **kwargs):
        raise OSError("synthetic write failure")

    monkeypatch.setattr(web_service.exporter, "export_package", abort)
    result = client.post("/exports", data={"unit_ids": completed_unit.id, "format": "html"},
                         follow_redirects=False)
    assert result.status_code == 503
    assert "synthetic" not in result.text
    assert "/exports/file/" not in client.get("/exports").text


def test_restored_batch_has_verified_receipt(client, completed_unit, web_service, tmp_path):
    from typer.testing import CliRunner

    from app.cli import app
    from app.exporters.delivery import copy_verified, read_delivery

    source, _, _ = exported(client, completed_unit, web_service)
    backup = client.get("/backup/download")
    assert backup.status_code == 200
    archive = tmp_path / "package.zip"
    archive.write_bytes(backup.content)
    recovered = tmp_path / "restored"
    result = CliRunner().invoke(app, ["verify-backup", str(archive), "--restore-to", str(recovered)])
    assert result.exit_code == 0, result.output
    directory = recovered / "output" / "exports" / source.parent.name
    rows = read_delivery(directory)
    assert list(rows) == [source.name]
    snapshot = io.BytesIO()
    copy_verified(directory / source.name, rows[source.name], snapshot)
    assert snapshot.getvalue() == source.read_bytes()


def test_no_delivery_after_registered_member_becomes_a_link(
    client, completed_unit, web_service, monkeypatch,
):
    path, link, batch = exported(client, completed_unit, web_service)
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda p: p == path or original(p))
    assert client.get(link).status_code == 404
    assert client.get(batch).status_code == 404


def test_verified_download_uses_snapshot_and_cleans_it_on_disconnect(
    client, completed_unit, web_service,
):
    import asyncio

    from app.web.routes_exports import download_export

    path, link, _ = exported(client, completed_unit, web_service)
    expected = path.read_bytes()
    response = download_export(link.removeprefix("/exports/file/"), web_service)
    copy = Path(response.path)
    path.write_bytes(b"later revision")
    assert copy.read_bytes() == expected

    async def closed(message):
        raise ConnectionAbortedError("synthetic disconnect")

    with pytest.raises(ConnectionAbortedError):
        asyncio.run(response({"type": "http", "method": "GET", "headers": []}, None, closed))
    assert not copy.exists()
