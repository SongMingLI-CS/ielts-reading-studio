"""Use synthetic queue rows and local stand-ins for the novel component."""

from __future__ import annotations

import json
import subprocess
import sys
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from app.pipeline import novel_runner
from app.pipeline.queue import NOVEL_KIND
from app.pipeline.worker import JobWorker, novel_component_handler
from tests.pipeline.test_novel_runner import make_studio
from tests.pipeline.test_queue import expire_lease


class SimulatedChild:
    def __init__(self, when_waiting, *, early_exit=False, ignore=()):
        self.when_waiting = when_waiting
        self.early_exit = early_exit
        self.ignore = ignore
        self.returncode = None
        self.actions = []
        self.waits = []

    def poll(self):
        return self.returncode

    def wait(self, timeout):
        self.waits.append(timeout)
        if len(self.waits) == 1:
            self.when_waiting()
            if self.early_exit:
                self.returncode = 0
        if self.returncode is None:
            if len(self.waits) > 3:
                raise AssertionError("unbounded wait")
            raise subprocess.TimeoutExpired("fake", timeout)
        return self.returncode

    def terminate(self):
        self.actions.append("terminate")
        if "terminate" not in self.ignore:
            self.returncode = -15

    def kill(self):
        self.actions.append("kill")
        if "kill" not in self.ignore:
            self.returncode = -9


def install_fake(monkeypatch, child):
    calls = []

    def launch(command, **kwargs):
        calls.append(command)
        print('{"requested": 1, "completed": [1], "failed": {}}', file=kwargs["stdout"])
        return child

    def legacy(command, **kwargs):
        # Keep the red test offline even on the old blocking implementation.
        launch(command, **kwargs)
        child.when_waiting()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(novel_runner, "subprocess", SimpleNamespace(
        Popen=launch, run=legacy, STDOUT=subprocess.STDOUT, TimeoutExpired=subprocess.TimeoutExpired,
    ))
    return calls


def enqueue(tmp_path):
    studio = make_studio(tmp_path)
    path = tmp_path / "book" / "run_status.json"
    job = studio.queue.enqueue(
        kind=NOVEL_KIND, corpus_id=novel_runner.ensure_system_corpus(studio),
        payload={"config_path": str(tmp_path / "fake.yaml"), "status_path": str(path),
                 "run_id": "old"},
    )
    return studio, path, job.id


@pytest.mark.parametrize("mode", ["cancel", "pause", "expired", "reclaimed", "heartbeat"])
def test_child_stops_on_revocation_and_never_publishes_old_result(tmp_path, monkeypatch, mode):
    studio, path, job_id = enqueue(tmp_path)
    queue = studio.queue
    context = []

    def revoke():
        if mode == "cancel":
            assert queue.cancel(job_id)
        elif mode == "pause":
            assert queue.request_pause(job_id)
        elif mode == "heartbeat":
            context[0].heartbeat.lost = True
        else:
            expire_lease(studio.database, job_id)
            if mode == "reclaimed":
                assert queue.reclaim_expired() == [job_id]
                assert queue.claim("same-owner").attempts == 2
        path.write_text('{"run_id": "successor"}', encoding="utf8")

    def handle(ctx):
        context.append(ctx)
        return novel_component_handler(ctx)

    child = SimulatedChild(revoke)
    calls = install_fake(monkeypatch, child)
    state = JobWorker(studio, worker_id="same-owner", handlers={NOVEL_KIND: handle}).run_once()
    assert len(calls) == 1
    assert child.actions == ["terminate"] and child.returncode == -15
    assert child.waits == [0.5, 2.0]
    assert json.loads(path.read_text("utf8")) == {"run_id": "successor"}
    assert not (path.parent / "reports" / "web-generation.log").exists()
    private, = (path.parent / "reports").glob("attempt-*.log")
    assert "requested" in private.read_text("utf8")
    if mode in ("cancel", "pause"):
        assert state.status == ("cancelled" if mode == "cancel" else "paused")
        assert state.worker_id is None
    else:
        assert state.status == "running" and state.worker_id == "same-owner"
        assert state.attempts == (2 if mode == "reclaimed" else 1)


@pytest.mark.parametrize("refuses_kill", [False, True])
def test_escalation_has_bounded_waits_and_uncertain_exit_blocks_relaunch(
    tmp_path, monkeypatch, refuses_kill,
):
    studio, _path, job_id = enqueue(tmp_path)
    ignore = ("terminate", "kill") if refuses_kill else ("terminate",)
    child = SimulatedChild(lambda: studio.queue.cancel(job_id), ignore=ignore)
    calls = install_fake(monkeypatch, child)
    state = JobWorker(studio).run_once()
    assert state.status == "cancelled"
    assert child.actions == ["terminate", "kill"]
    assert child.waits == [0.5, 2.0, 2.0]
    if refuses_kill:
        studio.queue.enqueue(kind=NOVEL_KIND, corpus_id=state.corpus_id, payload=state.payload)
        assert JobWorker(studio).run_once().status == "failed"
        assert len(calls) == 1
    else:
        assert child.returncode == -9


def test_cancellation_coincident_with_exit_does_not_publish_or_signal(tmp_path, monkeypatch):
    studio, path, job_id = enqueue(tmp_path)
    child = SimulatedChild(lambda: studio.queue.cancel(job_id), early_exit=True)
    install_fake(monkeypatch, child)
    assert JobWorker(studio).run_once().status == "cancelled"
    assert child.actions == [] and child.returncode == 0
    assert not (path.parent / "reports" / "web-generation.log").exists()
    assert json.loads(path.read_text("utf8"))["status"] == "running"


def test_cancelled_after_running_marker_does_not_spawn(tmp_path, monkeypatch):
    studio, _path, job_id = enqueue(tmp_path)
    original = novel_runner._write_status

    def cancel_after_write(target, payload):
        original(target, payload)
        if payload["status"] == "running":
            assert studio.queue.cancel(job_id)

    monkeypatch.setattr(novel_runner, "_write_status", cancel_after_write)
    calls = install_fake(monkeypatch, SimulatedChild(lambda: None))
    assert JobWorker(studio).run_once().status == "cancelled"
    assert calls == []


def test_observation_error_stops_child_before_failure(tmp_path, monkeypatch):
    studio, path, _job_id = enqueue(tmp_path)

    def fault():
        raise OSError("synthetic observation failure")

    child = SimulatedChild(fault)
    install_fake(monkeypatch, child)
    assert JobWorker(studio).run_once().status == "failed"
    assert child.actions == ["terminate"] and child.returncode == -15
    assert json.loads(path.read_text("utf8"))["status"] == "failed"


def test_cancel_reaps_only_the_started_local_process(tmp_path, monkeypatch):
    """Exercise the actual operating system handle with a stand-in child and no network."""
    studio, path, job_id = enqueue(tmp_path)
    started = Event()
    children = []
    cancelled = []
    ready = path.parent / "stand-in.ready"

    def launch(_command, **kwargs):
        # The helper has no project imports and exits by itself even if the test fails.
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c",
             "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(20)",
             str(ready)],
            stdout=kwargs["stdout"], stderr=subprocess.STDOUT, cwd=tmp_path,
        )
        children.append(process)
        started.set()
        return process

    def cancel_after_start():
        if not started.wait(8):
            return
        for _ in range(200):
            if ready.exists():
                cancelled.append(studio.queue.cancel(job_id))
                return
            if children[0].poll() is not None:
                return
            Event().wait(0.025)

    monkeypatch.setattr(novel_runner, "subprocess", SimpleNamespace(
        Popen=launch, STDOUT=subprocess.STDOUT, TimeoutExpired=subprocess.TimeoutExpired,
    ))
    cancel = Thread(target=cancel_after_start)
    cancel.start()
    try:
        state = JobWorker(studio).run_once()
        cancel.join(10)
        assert not cancel.is_alive()
        assert ready.exists() and cancelled == [True]
        assert state.status == "cancelled"
        assert len(children) == 1 and children[0].poll() not in (None, 0)
        assert not (path.parent / "reports" / "web-generation.log").exists()
    finally:
        for process in children:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        cancel.join(10)
