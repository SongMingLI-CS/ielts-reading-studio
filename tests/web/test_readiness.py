from datetime import UTC, datetime, timedelta

from app.pipeline.queue import READING_KIND, SAMPLE_KIND


def test_readiness_needs_a_recent_worker_for_both_reading_kinds(raw_client, web_service):
    queue = web_service.queue
    assert raw_client.get("/healthz").status_code == 200
    missing = raw_client.get("/readyz")
    assert missing.status_code == 503 and missing.json() == {"status": "unavailable"}
    queue.announce("a", (READING_KIND,))
    assert raw_client.get("/readyz").status_code == 503
    queue.announce("b", (SAMPLE_KIND,))
    ready = raw_client.get("/readyz")
    assert ready.status_code == 200 and ready.json() == {"status": "ok"}
    assert "no-store" in ready.headers["cache-control"]
    queue.withdraw("a")
    assert raw_client.get("/readyz").status_code == 503
    queue.announce("expired", (READING_KIND,), at=datetime.now(UTC) - timedelta(hours=1))
    assert raw_client.get("/readyz").status_code == 503


def test_worker_announces_before_polling_and_withdraws_on_exit(web_service, monkeypatch):
    from app.pipeline.worker import JobWorker

    worker = JobWorker(web_service, queue=web_service.queue, worker_id="offline-test")
    def claim():
        assert web_service.queue.has_consumers((READING_KIND, SAMPLE_KIND))
        return object()
    monkeypatch.setattr(worker, "run_once", claim)
    assert worker.run_forever(max_jobs=1) == 1
    assert not web_service.queue.has_consumers((READING_KIND, SAMPLE_KIND))
