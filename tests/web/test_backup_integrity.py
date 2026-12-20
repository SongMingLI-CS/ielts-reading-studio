"""Recovery drills use only disposable archives and synthetic databases."""

import hashlib
import io
import json
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.cli import app
from app.storage.snapshot import snapshot_database


def database(path, value=17):
    with closing(sqlite3.connect(path)) as con:
        con.execute("CREATE TABLE sample (id INTEGER)")
        con.execute("INSERT INTO sample VALUES (?)", (value,))
        con.commit()


def test_snapshot_publishes_only_a_valid_new_file(tmp_path):
    old, new = tmp_path / "state.db", tmp_path / "copies" / "snapshot.db"
    assert not snapshot_database(old, new)
    database(old)
    assert snapshot_database(old, new)
    with closing(sqlite3.connect(new)) as con:
        assert con.execute("SELECT * FROM sample").fetchone() == (17,)
    keep = new.read_bytes()
    with pytest.raises(FileExistsError):
        snapshot_database(old, new)
    assert keep == new.read_bytes()
    with pytest.raises(ValueError):
        snapshot_database(old, old)
    (tmp_path / "copy.db-wal").write_bytes(b"sidecar")
    with pytest.raises(ValueError):
        snapshot_database(old, tmp_path / "copy.db")
    assert not (tmp_path / "copy.db").exists()


def test_failed_snapshot_cleans_partial_file(tmp_path):
    invalid = tmp_path / "invalid.db"
    invalid.write_bytes(b"invalid database" * 60)
    with pytest.raises((sqlite3.Error, ValueError)):
        snapshot_database(invalid, tmp_path / "new.db")
    assert list(tmp_path.iterdir()) == [invalid]


def test_snapshot_does_not_overwrite_a_racing_writer(tmp_path, monkeypatch):
    from app.storage import snapshot

    source = tmp_path / "fixture.db"
    database(source)
    target = tmp_path / "new.db"
    link = snapshot.os.link

    def racing(src, dst):
        target.write_bytes(b"other writer")
        link(src, dst)

    monkeypatch.setattr(snapshot.os, "link", racing)
    with pytest.raises(FileExistsError):
        snapshot_database(source, target)
    assert target.read_bytes() == b"other writer"
    assert len(list(tmp_path.iterdir())) == 2


def backup_fixture(client, web_service, sample_txt, tmp_path):
    web_service.import_source(sample_txt)
    book = web_service.config.output_dir / "books" / "demo"
    book.mkdir(parents=True)
    database(book / "book.sqlite")
    (book / "词表.txt").write_text("chapter one", encoding="utf8")
    (book / "render.log").write_text("fixture log", encoding="utf8")
    (book / "checkpoint.tmp").write_bytes(b"not committed")
    path = tmp_path / "fixture.zip"
    response = client.get("/backup/download")
    assert response.status_code == 200
    path.write_bytes(response.content)
    return path


def test_cli_verifies_then_recovers_into_fresh_directory(client, web_service, sample_txt, tmp_path):
    path = backup_fixture(client, web_service, sample_txt, tmp_path)
    dest = tmp_path / "recovered"
    runner = CliRunner()
    with zipfile.ZipFile(path) as z:
        manifest = json.loads(z.read("BACKUP-MANIFEST.json"))
        assert manifest["format"] == 3
        assert not any(n.endswith((".log", ".tmp", "-wal", "-shm")) for n in z.namelist())
        rows = {entry["path"]: entry for entry in manifest["files"]}
        assert rows["output/books/demo/词表.txt"]["sha256"] == hashlib.sha256(b"chapter one").hexdigest()
    result = runner.invoke(app, ["verify-backup", str(path)])
    assert result.exit_code == 0, result.output
    assert not dest.exists()
    result = runner.invoke(app, ["verify-backup", str(path), "--restore-to", str(dest)])
    assert result.exit_code == 0, result.output
    assert "校验通过" in result.output
    assert (dest / "output/books/demo/词表.txt").read_text("utf8") == "chapter one"
    with closing(sqlite3.connect(dest / "state.db")) as main:
        assert main.execute("SELECT count(*) FROM corpora").fetchone() == (1,)
    with closing(sqlite3.connect(dest / "output/books/demo/book.sqlite")) as book:
        assert book.execute("SELECT * FROM sample").fetchall() == [(17,)]
    (dest / "keep").write_bytes(b"old")
    again = runner.invoke(app, ["verify-backup", str(path), "--restore-to", str(dest)])
    assert again.exit_code == 2
    assert (dest / "keep").read_bytes() == b"old"


@pytest.mark.parametrize("change", [
    "missing", "damaged", "duplicate", "undeclared", "bad_sqlite", "old", "case_collision", "missing_primary",
])
def test_bad_archives_never_publish_a_directory(change, client, web_service, sample_txt, tmp_path):
    path = backup_fixture(client, web_service, sample_txt, tmp_path)
    with zipfile.ZipFile(io.BytesIO(path.read_bytes())) as src:
        entries = {name: src.read(name) for name in src.namelist()}
    manifest = json.loads(entries.pop("BACKUP-MANIFEST.json"))
    item = "output/books/demo/词表.txt"
    if change == "missing":
        del entries[item]
    elif change == "damaged":
        entries[item] = b"chapter two"
    elif change == "undeclared":
        entries["input/extra"] = b"unexpected"
    elif change == "old":
        manifest["format"] = 2
    elif change == "missing_primary":
        del entries["state.db"]
        manifest["databases"] = manifest["databases"][1:]
    elif change == "duplicate":
        manifest["files"].append(manifest["files"][0])
    elif change == "case_collision":
        row = dict(next(r for r in manifest["files"] if r["path"] == item))
        row["path"] = item.replace("demo", "DEMO")
        entries[row["path"]] = entries[item]
        manifest["files"].append(row)
    elif change == "bad_sqlite":
        row = manifest["databases"][1]
        broken = b"bad sqlite content"
        entries[row["path"]] = broken
        row.update(bytes=len(broken), sha256=hashlib.sha256(broken).hexdigest())
    with zipfile.ZipFile(path, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
        z.writestr("BACKUP-MANIFEST.json", json.dumps(manifest))
    dest = tmp_path / "not-published"
    result = CliRunner().invoke(app, ["verify-backup", str(path), "--restore-to", str(dest)])
    assert result.exit_code == 2, result.output
    assert "校验通过" not in result.output
    assert not dest.exists()


def test_invalid_file_and_bad_member_names(tmp_path):
    from app.storage.backup import check_member_name

    for name in ("", "state.db.", "input//doc", "input/CON", "output/doc. ", "input/../doc", "output/a:b"):
        with pytest.raises(ValueError):
            check_member_name(name)
    path = Path(tmp_path, "broken.zip")
    path.write_bytes(b"not an archive")
    result = CliRunner().invoke(app, ["verify-backup", str(path)])
    assert result.exit_code == 2
    assert "校验通过" not in result.output


def test_workspace_archive_excludes_transient_state_without_mutating_live_rows(
    client, web_service, sample_txt, tmp_path
):
    from app.pipeline.queue import READING_KIND

    web_service.queue.announce("fixture-worker", (READING_KIND,))
    root = web_service.config.output_dir
    for rel in ("raw_responses/u/record.json", "context-novel/books/b/runtime-job.yaml",
                "context-novel/books/b/raw_responses/record.json"):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic-diagnostic-only")
    with web_service.database.engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO rate_limit_hits(bucket,window_started_at,hits,expires_at) "
            "VALUES ('synthetic-probe','2026-01-01',1,'2040-01-01')"
        )
    archive = backup_fixture(client, web_service, sample_txt, tmp_path)
    with zipfile.ZipFile(archive) as bundle:
        copy = tmp_path / "copy.db"
        copy.write_bytes(bundle.read("state.db"))
        assert not any("raw_responses/" in name or "/runtime-job.yaml" in name for name in bundle.namelist())
    with closing(sqlite3.connect(copy)) as db:
        assert db.execute("SELECT count(*) FROM worker_signals").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM web_sessions").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM rate_limit_hits").fetchone() == (0,)
    assert web_service.queue.has_consumers((READING_KIND,))
    with web_service.database.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM web_sessions").scalar_one() >= 1
        assert conn.exec_driver_sql(
            "SELECT count(*) FROM rate_limit_hits WHERE bucket='synthetic-probe'"
        ).scalar_one() == 1


@pytest.mark.parametrize("status", ["queued", "running", "paused", "blocked"])
def test_download_refuses_unsettled_jobs_and_preserves_them(client, web_service, sample_txt, status):
    corpus = web_service.import_source(sample_txt).corpus
    job = web_service.queue.enqueue(corpus_id=corpus.id, status=status)
    response = client.get("/backup/download")
    assert response.status_code == 409
    assert "未结束" in response.text
    assert "content-disposition" not in response.headers
    assert web_service.queue.get(job.id).status == status


def test_recovery_rebinds_owned_sources_and_does_not_touch_originals(client, web_service, sample_txt, tmp_path):
    from app.config import AppConfig
    from app.pipeline.service import ReadingStudioService

    submitted = client.post(
        "/corpora/import", files={"source": ("book.txt", sample_txt.read_bytes(), "text/plain")},
        follow_redirects=False,
    )
    assert submitted.status_code == 303
    corpus_id = submitted.headers["location"].split("/")[2]
    corpus = web_service.repository.get_corpus(corpus_id)
    raw = Path(corpus.source_path)
    archive = tmp_path / "source.zip"
    archive.write_bytes(client.get("/backup/download").content)
    dest = tmp_path / "fresh"
    result = CliRunner().invoke(app, ["verify-backup", str(archive), "--restore-to", str(dest)])
    assert result.exit_code == 0, result.output
    assert "已重绑 1" in result.output
    assert raw.read_bytes() == sample_txt.read_bytes()
    assert web_service.repository.get_corpus(corpus_id).source_path == str(raw)
    restored = ReadingStudioService(AppConfig(
        base_dir=dest, database_path=dest / "state.db", input_dir=dest / "input", output_dir=dest / "output",
    ))
    try:
        item = restored.repository.get_corpus(corpus_id)
        expected = dest / "input" / corpus_id / "source.txt"
        assert Path(item.source_path) == expected.resolve(strict=True)
        assert expected.read_bytes() == sample_txt.read_bytes()
        assert restored.importer.load_manifest(item).corpus.source_path == item.source_path
        assert restored.source_text_for_unit(restored.repository.list_units(corpus_id)[0])
    finally:
        restored.database.engine.dispose()


def test_external_source_needing_manual_rebind_is_reported(client, web_service, sample_txt, tmp_path):
    path = backup_fixture(client, web_service, sample_txt, tmp_path)
    dest = tmp_path / "separate"
    result = CliRunner().invoke(app, ["verify-backup", str(path), "--restore-to", str(dest)])
    assert result.exit_code == 0
    assert "需人工核对 1" in result.output
    assert sample_txt.exists()
    assert not list((dest / "input").glob("*/book.txt"))


def repack(archive: Path, entries: dict[str, bytes]) -> None:
    doc = json.loads(entries.pop("BACKUP-MANIFEST.json"))
    for records in ("databases", "files"):
        doc[records] = [
            {"path": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
            for name, data in entries.items()
            if name != "BACKUP-README.txt" and (name == "state.db") == (records == "databases")
        ]
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, data in entries.items():
            bundle.writestr(name, data)
        bundle.writestr("BACKUP-MANIFEST.json", json.dumps(doc))


@pytest.mark.parametrize("case", ["unsettled", "old", "wrong_digest", "ambiguous", "foreign_id"])
def test_legacy_recovery_verifies_ownership_before_rebinding(case, client, web_service, sample_txt, tmp_path):
    from app.pipeline.queue import READING_KIND
    from app.storage.backup import verify_backup

    uploaded = client.post(
        "/corpora/import", files={"source": ("book.txt", sample_txt.read_bytes(), "text/plain")},
        follow_redirects=False,
    )
    cid = uploaded.headers["location"].split("/")[2]
    reply = client.get("/backup/download")
    assert reply.status_code == 200
    with zipfile.ZipFile(io.BytesIO(reply.content)) as src:
        entries = {name: src.read(name) for name in src.namelist()}
    web_service.queue.announce("old-host", (READING_KIND,))
    if case == "unsettled":
        web_service.queue.enqueue(corpus_id=cid)
    old = tmp_path / "old.db"
    assert snapshot_database(web_service.config.database_path, old)
    old_path = f"/old/install/input/{cid}/source.txt"
    with closing(sqlite3.connect(old)) as db:
        row = json.loads(db.execute("SELECT payload FROM corpora WHERE id=?", (cid,)).fetchone()[0])
        row["source_path"] = old_path
        db.execute("UPDATE corpora SET payload=?,source_path=? WHERE id=?", (json.dumps(row), old_path, cid))
        db.commit()
    entries["state.db"] = old.read_bytes()
    entries["output/raw_responses/example.json"] = b"old diagnostic"
    key = f"output/corpus-{cid}/manifest.json"
    doc = json.loads(entries.pop(key))
    doc["corpus"]["source_path"] = old_path
    legacy_name = f"output/old-{cid[:8]}/manifest.json"
    if case == "foreign_id":
        doc["corpus"]["id"] = "other"
        entries[key] = json.dumps(doc).encode()
    else:
        entries[legacy_name] = json.dumps(doc).encode()
    if case == "wrong_digest":
        entries[f"input/{cid}/source.txt"] = b"other material"
    if case == "ambiguous":
        entries[f"output/other-{cid[:8]}/manifest.json"] = entries[legacy_name]
    archive = tmp_path / "legacy.zip"
    repack(archive, entries)
    original = archive.read_bytes()
    dest = tmp_path / "new-copy"
    stats = verify_backup(archive)
    assert stats["unsettled"] == int(case == "unsettled")
    result = CliRunner().invoke(app, ["verify-backup", str(archive), "--restore-to", str(dest)])
    if case == "old":
        assert result.exit_code == 0, result.output
        assert "已重绑 1" in result.output
        assert not (dest / "output/raw_responses/example.json").exists()
        expected = str((dest / "input" / cid / "source.txt").resolve(strict=True))
        assert json.loads((dest / legacy_name).read_bytes())["corpus"]["source_path"] == expected
        with closing(sqlite3.connect(dest / "state.db")) as db:
            assert db.execute("SELECT count(*) FROM worker_signals").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM web_sessions").fetchone() == (0,)
            source, payload = db.execute("SELECT source_path,payload FROM corpora WHERE id=?", (cid,)).fetchone()
            assert source == json.loads(payload)["source_path"] == expected
    else:
        assert result.exit_code == 2, result.output
        assert not dest.exists()
        if case == "unsettled":
            assert "未结束" in result.output
            checked = CliRunner().invoke(app, ["verify-backup", str(archive)])
            assert checked.exit_code == 0 and "未结束" in checked.output
    assert archive.read_bytes() == original
    assert not list(tmp_path.glob(".verify-backup-*"))
