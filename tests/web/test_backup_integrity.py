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
