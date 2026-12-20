"""Context-novel jobs go through the same durable queue as reading jobs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import AppConfig
from app.pipeline.novel_runner import (
    ensure_system_corpus,
    failure_hint,
    failure_label,
    run_novel_job,
)
from app.pipeline.queue import NOVEL_KIND
from app.pipeline.service import ReadingStudioService
from app.pipeline.worker import JobWorker
from app.storage.repositories import SYSTEM_CORPUS_ID


def simulate_cli(monkeypatch, run):
    """Adapt the existing immediate-exit examples without replacing global subprocess APIs."""
    def popen(command, **kwargs):
        result = run(command, **kwargs)
        return SimpleNamespace(
            wait=lambda timeout: result.returncode, poll=lambda: result.returncode,
            returncode=result.returncode,
        )

    monkeypatch.setattr("app.pipeline.novel_runner.subprocess", SimpleNamespace(
        Popen=popen, run=run, STDOUT=subprocess.STDOUT, TimeoutExpired=subprocess.TimeoutExpired,
    ))


def make_studio(tmp_path: Path) -> ReadingStudioService:
    config = AppConfig(
        base_dir=tmp_path,
        output_dir=tmp_path / "output",
        database_path=tmp_path / "output" / "state.db",
    )
    return ReadingStudioService(config)


def test_system_corpus_is_created_once_and_hidden_from_corpus_lists(tmp_path: Path) -> None:
    studio = make_studio(tmp_path)

    first = ensure_system_corpus(studio)
    second = ensure_system_corpus(studio)

    assert first == second == SYSTEM_CORPUS_ID
    assert studio.repository.get_corpus(SYSTEM_CORPUS_ID) is not None
    assert studio.repository.list_corpora() == []


def test_worker_runs_a_novel_job_through_the_component_cli(
    tmp_path: Path, monkeypatch
) -> None:
    studio = make_studio(tmp_path)
    status_path = tmp_path / "output" / "context-novel" / "run_status.json"
    config_path = tmp_path / "output" / "context-novel" / "runtime-config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("output_dir: output\n", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):  # mirrors subprocess.run for this test
        calls.append(command)
        print('{"chapter_id": 1, "quality": {"passed": true, "metrics": {"inserted_count": 9}}}',
              file=kwargs["stdout"])
        return subprocess.CompletedProcess(command, 0)

    simulate_cli(monkeypatch, fake_run)
    studio.queue.enqueue(
        corpus_id=ensure_system_corpus(studio),
        kind=NOVEL_KIND,
        payload={
            "arguments": ["--chapter", "1"],
            "config_path": str(config_path),
            "status_path": str(status_path),
            "description": "第 1 章样章",
        },
    )

    finished = JobWorker(studio).run_once()

    assert finished.kind == NOVEL_KIND
    assert finished.status == "completed"
    assert "-m" in calls[0] and "ielts_novel.cli" in calls[0]
    report = json.loads(status_path.read_text(encoding="utf-8"))
    assert (report["status"], report["outcome"]) == ("completed", "ok")
    assert report["chapters_completed"] == 1 and report["inserted_total"] == 9


def test_novel_runner_marks_failures_and_propagates_them(tmp_path: Path, monkeypatch) -> None:
    status_path = tmp_path / "run_status.json"
    simulate_cli(monkeypatch, lambda command, **kwargs: subprocess.CompletedProcess(command, 2))

    try:
        run_novel_job(
            None,
            {"arguments": [], "config_path": str(tmp_path / "c.yaml"), "status_path": str(status_path)},
        )
    except RuntimeError as exc:
        assert "code 2" in str(exc)
    else:  # pragma: no cover - the runner must not swallow a component failure
        raise AssertionError("run_novel_job should raise when the component fails")

    payload = status_path.read_text(encoding="utf-8")
    assert '"failed"' in payload
    assert '"return_code": 2' in payload.replace("\n", " ").replace("  ", " ")


def test_exit_code_zero_without_chapters_is_recorded_not_hidden(
    tmp_path: Path, monkeypatch
) -> None:
    """进程退出码 0 但一章都没生成时，状态必须写明原因，不能让页面显示“成功”。"""

    status_path = tmp_path / "run_status.json"
    log_path = tmp_path / "reports" / "web-generation.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    output = (
        "总章节数 1 | 已完成 0\n"
        "ERROR: 分块合并后的章节质量检查失败：density_too_low\n"
        '{"requested": 1, "completed": [], "failed": {}, "inserted_total": 0}\n'
    )

    def emit(command, **kwargs):
        kwargs["stdout"].write(output)
        return subprocess.CompletedProcess(command, 0)

    simulate_cli(monkeypatch, emit)

    with pytest.raises(RuntimeError, match="no_chapters"):
        run_novel_job(
            None,
            {
                "arguments": ["--chapter", "1"],
                "config_path": str(tmp_path / "c.yaml"),
                "status_path": str(status_path),
                "description": "第 1 章样章",
            },
        )

    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert payload["return_code"] == 0
    assert payload["status"] == "failed"  # 进程返回成功不代表有可交付章节
    assert payload["outcome"] == "no_chapters"  # 但没有任何章节产出
    assert payload["chapters_completed"] == 0
    assert "density_too_low" in payload["failure_reason"]
    assert payload["failure_label"] == "词汇密度没达到下限"
    assert "每 500 字至少 20 个词条" in payload["failure_hint"]


def test_billing_failures_explain_the_balance_and_the_retry_path(
    tmp_path: Path, monkeypatch
) -> None:
    """余额不足是最常见的一类失败：提示必须说清怎么修、以及重试只跑失败章节。"""

    status_path = tmp_path / "run_status.json"
    log_path = tmp_path / "reports" / "web-generation.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    output = (
        "第 6 章失败：billing（连续失败 1）\n第 7 章失败：billing（连续失败 2）\n"
        "连续 5 章失败，已停止批处理\n"
        '{"requested": 20, "completed": [1, 2, 4, 5], "failed": {"6": "billing", "7": "billing"},'
        ' "inserted_total": 745}\n'
    )

    def emit(command, **kwargs):
        kwargs["stdout"].write(output)
        return subprocess.CompletedProcess(command, 1)

    simulate_cli(monkeypatch, emit)

    try:
        run_novel_job(
            None,
            {
                "arguments": ["--chapters", "1-20"],
                "config_path": str(tmp_path / "c.yaml"),
                "status_path": str(status_path),
            },
        )
    except RuntimeError:
        pass  # 非零退出码照旧抛给 worker

    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert payload["outcome"] == "failed"
    assert payload["chapters_failed"] == 2
    assert "billing" in payload["failure_reason"]
    assert payload["failure_label"] == "模型账户余额或配额不足"
    assert "重试失败章节" in payload["failure_hint"]
    assert "重复收费" in payload["failure_hint"]


def test_failure_labels_and_hints_agree_on_the_same_keyword() -> None:
    """`authentication` 不能被更宽泛的 `auth` 抢走，否则页面会说错原因。"""

    assert failure_label("ProviderAuthError: authentication failed") == "API 密钥无效或已过期"
    assert failure_hint("authentication") == "检查 .env.web 里的 DEEPSEEK_API_KEY 后重试失败章节。"
    assert failure_label("第 9 章失败：ChapterConversionError") == "这一章的正文转换失败"
    assert failure_label("density_too_low") == "词汇密度没达到下限"
    assert "每 500 字至少 20 个词条" in failure_hint("density_too_low")
    # 认不出来的原因原样显示，不编造解释
    assert failure_label("weird_new_error") == "weird_new_error"
    assert failure_hint("weird_new_error") == ""


def test_latest_run_in_the_append_only_log_decides_the_outcome(
    tmp_path: Path, monkeypatch
) -> None:
    """日志是追加写的：这次的结果要从自己新写的那几行里读，不能沿用上一轮的失败。"""

    status_path = tmp_path / "run_status.json"
    log_path = tmp_path / "reports" / "web-generation.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("ERROR: density_too_low\n", encoding="utf8")
    output = (
        '{"requested": 2, "completed": [1, 2], "failed": {}, "inserted_total": 40}\n'
    )

    def emit(command, **kwargs):
        kwargs["stdout"].write(output)
        return subprocess.CompletedProcess(command, 0)

    simulate_cli(monkeypatch, emit)

    run_novel_job(
        None,
        {
            "arguments": ["--chapters", "1-2"],
            "config_path": str(tmp_path / "c.yaml"),
            "status_path": str(status_path),
        },
    )

    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert payload["outcome"] == "ok"
    assert payload["chapters_completed"] == 2
    assert payload["inserted_total"] == 40
    assert not payload["failure_reason"]


def test_unreported_run_never_reuses_last_summary(tmp_path, monkeypatch):
    path = tmp_path / "run_status.json"
    log = tmp_path / "reports" / "web-generation.log"
    log.parent.mkdir()
    log.write_text('{"requested": 1, "completed": [1], "failed": {}}\n', encoding="utf8")
    simulate_cli(monkeypatch, lambda command, **kwargs: subprocess.CompletedProcess(command, 0))
    with pytest.raises(RuntimeError, match="summary"):
        run_novel_job(None, {"config_path": str(tmp_path / "config.yaml"), "status_path": str(path),
                             "run_id": "current"})
    state = json.loads(path.read_text("utf8"))
    assert state["run_id"] == "current" and state["outcome"] == "missing_summary"
    assert state["status"] == "failed" and state["chapters_completed"] == 0


@pytest.mark.parametrize(("report", "success"), [
    ({"requested": 0, "completed": [], "failed": {}}, True),
    ({"requested": 2, "completed": [1], "failed": {}}, False),
    ({"requested": 2, "completed": [1, 1], "failed": {}}, False),
    ({"chapter_id": 10, "quality": {"passed": False, "metrics": {}}}, False),
])
def test_runner_normalizes_real_cli_shapes(tmp_path, monkeypatch, report, success):
    def child(command, **kwargs):
        print(json.dumps(report), file=kwargs["stdout"])
        return subprocess.CompletedProcess(command, 0)

    simulate_cli(monkeypatch, child)
    path = tmp_path / "run_status.json"
    payload = {"config_path": str(tmp_path / "c.yaml"), "status_path": str(path)}
    if success:
        assert run_novel_job(None, payload) == 0
        assert json.loads(path.read_text("utf8"))["outcome"] == "nothing_pending"
    else:
        with pytest.raises(RuntimeError):
            run_novel_job(None, payload)
        assert json.loads(path.read_text("utf8"))["status"] == "failed"
