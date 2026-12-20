"""Run one context-novel batch as a queued job.

The component keeps its own progress store, so the worker only has to launch its CLI and
record the outcome; the component's existing resume logic does the rest.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.resources import COMPONENT_ROOT
from app.storage.artifacts import ArtifactStore
from app.storage.lease import LeaseLost, checked_write, current_job_id, owns_job

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids an import cycle
    from app.pipeline.service import ReadingStudioService
    from app.pipeline.worker import JobContext


def _write_status(path: Path, payload: dict[str, Any]) -> None:
    ArtifactStore(path.parent).write_json(path.name, payload)


def ensure_system_corpus(service: ReadingStudioService) -> str:
    """Return the id of the system corpus used by non-reading jobs, creating it once."""

    from app.models import Corpus
    from app.storage.repositories import SYSTEM_CORPUS_ID

    if service.repository.get_corpus(SYSTEM_CORPUS_ID) is None:
        service.repository.add_corpus(
            Corpus(
                id=SYSTEM_CORPUS_ID,
                name="情境小说组件（系统）",
                source_path="context-novel",
                source_hash="system-context-novel",
                format="component",
                chapter_count=0,
                parser_version="n/a",
            )
        )
    return SYSTEM_CORPUS_ID


#: 组件报出的失败关键词，从具体到宽泛排列：命中第一个即用（`authentication` 必须先于 `auth`）。
FAILURE_KEYWORDS = (
    "billing",
    "authentication",
    "rate_limit",
    "density_too_low",
    "invalid_response",
    "empty_response",
    "ChapterConversionError",
    "RunLimitError",
    "auth",
)

#: 关键词 → 给操作者看的中文说法。页面不直接甩 `ChapterConversionError` 这种内部标识。
FAILURE_LABELS = {
    "billing": "模型账户余额或配额不足",
    "authentication": "API 密钥无效或已过期",
    "rate_limit": "被模型侧限流",
    "density_too_low": "词汇密度没达到下限",
    "invalid_response": "模型返回的内容不是合法 JSON",
    "empty_response": "模型返回了空响应",
    "ChapterConversionError": "这一章的正文转换失败",
    "RunLimitError": "超出单次运行的章节上限",
    "auth": "密钥或余额问题",
}

#: 关键词 → 给操作者的下一步建议。
FAILURE_HINTS = {
    "billing": (
        "充值或换一个可用的密钥后点「重试失败章节」：只跑失败的那几章，已完成的章节不会重跑、"
        "恢复前请核对进度和账单，确认重复收费风险。"
    ),
    "authentication": "检查 .env.web 里的 DEEPSEEK_API_KEY 后重试失败章节。",
    "rate_limit": "等几分钟再点「断点继续」或「重试失败章节」。",
    "density_too_low": (
        "换一章更长的、或把密度下限（每 500 字至少 20 个词条）调低后重试；已成功的章节不受影响。"
    ),
    "invalid_response": "重试这一章通常即可恢复。",
    "empty_response": "重试这一章通常即可恢复。",
    "ChapterConversionError": "换一章，或按章节范围分批重试。",
    "RunLimitError": "按章节范围分批生成即可（样章确认前每次只能生成一章）。",
    "auth": "检查 .env.web 里的 DEEPSEEK_API_KEY 与账户余额。",
}


def _failure_keyword(text: str) -> str | None:
    """在失败文本里找出最具体的那个关键词（拿到的是组件自己的 error_type 或其日志行）。"""

    lowered = text.lower()
    for keyword in FAILURE_KEYWORDS:
        if keyword.lower() in lowered:
            return keyword
    return None


def failure_label(text: str) -> str:
    """失败原因的人话说法；认不出就原样返回组件给的关键词，不编造解释。"""

    keyword = _failure_keyword(text)
    return FAILURE_LABELS.get(keyword, text) if keyword else text


def failure_hint(text: str) -> str:
    keyword = _failure_keyword(text)
    return FAILURE_HINTS.get(keyword, "") if keyword else ""


def _read_back_attempt(log_path: Path) -> dict[str, Any]:
    """从本次运行的日志里读出结果摘要与失败原因。

    组件的 CLI 会把最终汇总以一行 JSON 打出来（requested/completed/failed/…），失败章节则
    写成 ``第 N 章失败：原因`` 或 ``ERROR: …``。进程退出码为 0 并不等于有章节产出，所以
    这里把两者都记下来，页面才能区分“跑完了”和“什么都没生成”。
    """

    with log_path.open("rb") as stream:
        stream.seek(max(0, log_path.stat().st_size - 512_000))
        lines = stream.read().decode("utf-8", errors="replace").splitlines()[-400:]
    summary: dict[str, Any] = {}
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            data = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if "chapter_id" in data and isinstance(data.get("quality"), dict):
            quality = data["quality"]
            metrics = quality.get("metrics")
            if (quality.get("passed") is True and type(data["chapter_id"]) is int
                    and data["chapter_id"] > 0 and isinstance(metrics, dict)):
                summary = {"completed": [data["chapter_id"]], "requested": 1, "failed": {},
                           "inserted_total": metrics.get("inserted_count")}
            break
        if "requested" in data:
            ids = data.get("completed")
            if (type(data["requested"]) is int and data["requested"] >= 0
                    and isinstance(ids, list) and all(type(n) is int and n > 0 for n in ids)
                    and len(ids) == len(set(ids)) and len(ids) <= data["requested"]
                    and isinstance(data.get("failed"), dict)):
                summary = data
            break
    completed = summary.get("completed") if isinstance(summary.get("completed"), list) else []
    failed = summary.get("failed") if isinstance(summary.get("failed"), dict) else {}
    reason = ""
    for line in reversed(lines):
        if line.startswith("ERROR:") or "章失败：" in line:
            reason = _failure_keyword(line) or "组件运行出错，请核对本次任务日志"
            break
    payload: dict[str, Any] = {
        "chapters_requested": summary.get("requested"),
        "chapters_completed": len(completed),
        "chapters_failed": len(failed),
        "inserted_total": summary.get("inserted_total"),
        "failure_reason": reason,
        "failure_label": failure_label(reason) if reason else "",
    }
    hint = failure_hint(reason)
    if hint:
        payload["failure_hint"] = hint
    return payload


def _require_running(context: JobContext | None) -> None:
    """Observe cancellation promptly, independently of the slower heartbeat thread."""
    if context is None:
        if current_job_id() is not None:
            raise LeaseLost("a queued novel run requires its worker context")
        return
    job = context.job
    current = context.queue.get(job.id)
    if (not owns_job(job.id) or context.heartbeat.lost or current is None
            or current.status != "running" or current.worker_id != job.worker_id
            or current.attempts != job.attempts or current.lease_expires_at is None
            or current.lease_expired):
        raise LeaseLost("novel job stopped, expired or reassigned")


def _stop_child(child: subprocess.Popen, marker: Path) -> None:
    """Only signal the handle we started and bound both waits."""
    try:
        for stop in (child.terminate, child.kill):
            if child.poll() is not None:
                return
            try:
                stop()
            except OSError:
                # The child may be in the middle of exiting. Reap or escalate.
                pass
            try:
                child.wait(timeout=2.0)
                return
            except subprocess.TimeoutExpired:
                continue
        if child.poll() is None:
            raise RuntimeError("novel CLI exit unconfirmed; inspect the book before retrying")
    except BaseException:
        # Do not let a successor run on top of an unconfirmed child.
        marker.touch(exist_ok=True)
        raise


def _run_child(command: list[str], log: Any, context: JobContext | None, marker: Path) -> int:
    child = None
    try:
        _require_running(context)
        database = context.queue.database if context is not None else None
        # Only the launch is serialized against cancellation. No SQL transaction
        # remains open while the component runs or while we stop the child.
        with checked_write(database, for_dispatch=True):
            if context is not None and context.heartbeat.lost:
                raise LeaseLost("novel worker heartbeat lost")
            child = subprocess.Popen(
                command, cwd=COMPONENT_ROOT, stdout=log, stderr=subprocess.STDOUT,
            )
        while True:
            try:
                code = child.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                _require_running(context)
                continue
            _require_running(context)
            return code
    except BaseException:
        if child is not None:
            _stop_child(child, marker)
        raise


def run_novel_job(
    _service: Any, payload: dict[str, Any], *, context: JobContext | None = None,
) -> int:
    """Serialize same-book runs through shutdown, including handoff after cancellation."""
    root = Path(payload["status_path"]).parent
    with ArtifactStore(root).resource_gate("novel-component"):
        _require_running(context)
        marker = root / ".novel-component-exit-unconfirmed"
        if marker.exists():
            raise RuntimeError("请核实上次小说组件进程已经退出，再移除退出状态待核实标记")
        return _run_batch(payload, context, marker)


def _run_batch(payload: dict[str, Any], context: JobContext | None, marker: Path) -> int:
    config_path = Path(payload["config_path"])
    status_path = Path(payload["status_path"])
    description = str(payload.get("description") or "情境小说生成")
    arguments = [str(value) for value in payload.get("arguments", [])]
    info = {"run_id": payload.get("run_id"), "description": description}
    _write_status(status_path, {**info, "status": "running"})
    log_path = status_path.parent / "reports" / "web-generation.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Retain interrupted attempts separately. A later run never parses them.
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix="attempt-", suffix=".log",
            dir=log_path.parent, delete=False,
        ) as log:
            current = Path(log.name)
            code = _run_child(
                [sys.executable, "-X", "utf8", "-m", "ielts_novel.cli", *arguments,
                 "--config", str(config_path)],
                log, context, marker,
            )
        attempt = _read_back_attempt(current)
        _require_running(context)
        with current.open("rb") as stream, log_path.open("ab") as archive:
            shutil.copyfileobj(stream, archive)
        current.unlink()
    except LeaseLost:
        raise
    except Exception:
        _require_running(context)
        _write_status(status_path, {**info, "status": "failed", "outcome": "failed"})
        raise
    requested = attempt["chapters_requested"]
    if code or attempt["chapters_failed"]:
        outcome = "failed"
    elif requested is None:
        outcome = "missing_summary"
    elif requested == 0:
        outcome = "nothing_pending"
    elif not attempt["chapters_completed"]:
        outcome = "no_chapters"
    elif attempt["chapters_completed"] != requested:
        outcome = "failed"
    else:
        outcome = "ok"
    success = outcome in {"ok", "nothing_pending"}
    _require_running(context)
    _write_status(status_path, {
        **info, **attempt, "status": "completed" if success else "failed",
        "return_code": code, "outcome": outcome,
    })
    if not success:
        raise RuntimeError(f"novel component exited with code {code} ({outcome})")
    return 0
