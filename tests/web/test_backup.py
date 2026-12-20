import datetime as dt
import os
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from app.web.routes_backup import _clean_stale_archives


def test_backup_cleans_stale_export_archives(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    stale = tmp_path / "ielts-export-stale.zip"
    fresh = tmp_path / "ielts-export-fresh.zip"
    keep = tmp_path / "unrelated.zip"
    for path in (stale, fresh, keep):
        path.write_bytes(b"PK")
    old = dt.datetime.now(dt.UTC).timestamp() - 7200
    os.utime(stale, (old, old))

    _clean_stale_archives()

    assert not stale.exists()
    assert fresh.exists()
    assert keep.exists()


def test_backup_cleans_stale_temp_archives(client, web_service, sample_txt, tmp_path, monkeypatch):
    web_service.import_source(sample_txt)
    scratch = Path(tempfile.gettempdir())
    # mkstemp hands back a raw file descriptor; on Windows a leaked descriptor
    # keeps the file undeletable, so close it before exercising the cleanup.
    stale_handle, stale_name = tempfile.mkstemp(prefix="ielts-backup-", suffix=".zip")
    os.close(stale_handle)
    stale = Path(stale_name)
    old = dt.datetime.now(dt.UTC).timestamp() - 7200
    os.utime(stale, (old, old))
    fresh_handle, fresh_name = tempfile.mkstemp(prefix="ielts-backup-", suffix=".zip")
    os.close(fresh_handle)
    fresh = Path(fresh_name)

    response = client.get("/backup/download")
    assert response.status_code == 200
    # the interrupted-download leftover is gone, the fresh one is not touched
    assert not stale.exists()
    assert fresh.exists()
    fresh.unlink(missing_ok=True)
    for leftover in scratch.glob("ielts-backup-*.zip"):
        leftover.unlink(missing_ok=True)


def test_backup_page_reports_what_would_be_archived(client, web_service, sample_txt):
    web_service.import_source(sample_txt)
    page = client.get("/backup")
    assert page.status_code == 200
    assert "备份与恢复" in page.text
    assert "按敏感资料保管" in page.text
    assert "verify-backup" in page.text
    assert "state.db" in page.text
    assert str(web_service.config.output_dir) in page.text


def test_backup_zip_contains_the_snapshot_and_never_the_secrets(
    client, web_service, sample_txt, tmp_path
):
    web_service.import_source(sample_txt)
    # a secret next to the project is exactly what must not travel
    (web_service.config.base_dir / ".env").write_text(
        "DEEPSEEK_API_KEY=sk-sentinel-value\n", encoding="utf-8"
    )

    response = client.get("/backup/download")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert "attachment" in response.headers["content-disposition"]

    archive_path = tmp_path / "backup.zip"
    archive_path.write_bytes(response.content)
    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
        assert "state.db" in names
        assert "BACKUP-README.txt" in names
        assert any(name.startswith("output/") for name in names)
        assert not any(".env" in name for name in names)
        assert b"sk-sentinel-value" not in response.content
        # the snapshot is a readable SQLite database
        snapshot = tmp_path / "state.db"
        snapshot.write_bytes(archive.read("state.db"))
    connection = sqlite3.connect(snapshot)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "select name from sqlite_master where type='table'"
            )
        }
    finally:
        connection.close()
    assert "corpora" in tables and "generation_units" in tables


def test_backup_has_one_primary_and_live_book_wal(client, web_service, tmp_path):
    import io
    import json

    root = web_service.config.output_dir
    book = root / "context-novel" / "books" / "fixture" / "state.sqlite3"
    book.parent.mkdir(parents=True, exist_ok=True)
    (book.parent / ".env.local").write_text("synthetic fixture", encoding="utf8")
    (book.parent / "ignored.tmp").write_text("incomplete fixture", encoding="utf8")
    connection = sqlite3.connect(book)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE fixture (id INTEGER)")
        connection.execute("INSERT INTO fixture VALUES (17)")
        connection.commit()
        response = client.get("/backup/download")
        assert response.status_code == 200
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = archive.namelist()
            assert names.count("state.db") == 1
            if web_service.config.database_path.parent == root:
                assert "output/state.db" not in names
            assert not any(name.endswith((".env.local", ".tmp", "-wal", "-shm")) for name in names)
            manifest = json.loads(archive.read("BACKUP-MANIFEST.json"))
            assert manifest["primary"] == "state.db"
            assert len(manifest["databases"]) == 2
            restored = tmp_path / "restored.sqlite3"
            restored.write_bytes(archive.read("output/context-novel/books/fixture/state.sqlite3"))
            copy = sqlite3.connect(restored)
            try:
                assert copy.execute("PRAGMA quick_check").fetchone() == ("ok",)
                assert copy.execute("SELECT * FROM fixture").fetchall() == [(17,)]
            finally:
                copy.close()
    finally:
        connection.close()


def test_snapshot_failure_leaves_no_public_archive(web_service, monkeypatch, tmp_path):
    import pytest

    from app.web import routes_backup

    def broken(source, target):
        target.write_bytes(b"incomplete")
        raise OSError("synthetic disk failure")

    monkeypatch.setattr(routes_backup, "_snapshot_database", broken)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with pytest.raises(OSError):
        routes_backup.backup_download(None, web_service)
    assert not list(tmp_path.glob("ielts-backup-*"))
