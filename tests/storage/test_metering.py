"""Offline checks for real SQLite admission and single settlement."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.agents.base import ProviderError
from app.storage.database import Database


def test_daily_admission_serializes_across_database_handles(tmp_path):
    from app.storage.metering import RequestMeter

    db = Database(tmp_path / "meter.db")
    db.migrate()
    meters = [RequestMeter(Database(db.path)) for _ in range(5)]
    barrier = Barrier(len(meters))

    def compete(meter):
        barrier.wait(timeout=10)
        try:
            return meter.reserve("connectivity_probe", 0, limit=1)
        except ProviderError as error:
            assert error.code == "daily_request_limit"
            return None

    with ThreadPoolExecutor(max_workers=len(meters)) as pool:
        won = [rid for rid in pool.map(compete, meters) if rid]
    assert len(won) == 1
    assert RequestMeter(db).today().pending == 1
    meter = RequestMeter(db)
    meter.finish(won[0], "ok", input_tokens=5, output_tokens=3, usage_known=True, elapsed_ms=1)
    with pytest.raises(ProviderError):
        meter.finish(won[0], "ok", input_tokens=50, output_tokens=3, usage_known=True, elapsed_ms=2)
    totals = meter.today()
    assert (totals.attempts, totals.input_tokens, totals.pending, totals.unknown) == (1, 5, 0, 0)


def test_day_rollover_keeps_derivatives_and_old_reservations_separate(tmp_path, monkeypatch):
    from app.storage import metering

    db = Database(tmp_path / "day.db")
    db.migrate()
    meter = metering.RequestMeter(db)
    monkeypatch.setattr(metering, "_utc_day", lambda: "2026-01-01")
    with metering.usage_scope("batch-a"):
        rid = meter.reserve("brief", 0, limit=1)
    with pytest.raises(ProviderError):
        meter.reserve("brief", 1, limit=1)
    monkeypatch.setattr(metering, "_utc_day", lambda: "2026-01-02")
    meter.reserve("writing", 0, limit=1)
    meter.finish(rid, "ok", input_tokens=3, output_tokens=6, usage_known=True, elapsed_ms=7)
    assert meter.today().attempts == meter.today().pending == 1
    assert meter.today().input_tokens == 0 and meter.for_job("batch-a").input_tokens == 3


def test_budget_rejects_coercions(tmp_path):
    from pydantic import ValidationError

    from app.config import AppConfig

    for invalid in (False, "1", 1.0, -1):
        with pytest.raises(ValidationError):
            AppConfig(base_dir=tmp_path, provider_daily_request_limit=invalid)


def test_existing_package_receipts_keep_their_exact_version():
    import hashlib
    import json

    from app.models import ReadingPackage
    from app.storage.repositories import package_digest
    from tests.exporters.conftest import valid_package

    prior = valid_package.__wrapped__().model_dump(mode="json")
    prior["usage_records"] = [{
        "stage": "brief", "input_tokens": 13, "output_tokens": 5,
        "elapsed_ms": 200, "retries": 0, "error_type": None,
    }]
    encoded = json.dumps(prior, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    package = ReadingPackage.model_validate_json(encoded)
    assert not package.usage_records[0].usage_known
    assert package_digest(package) == hashlib.sha256(encoded.encode("utf-8")).hexdigest()
