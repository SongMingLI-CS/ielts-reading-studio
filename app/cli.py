from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Annotated

import typer

from app.config import AppConfig, ConfigurationError, redact_secrets
from app.models import Difficulty
from app.pipeline.service import ReadingStudioService
from app.planning.units import default_question_types
from app.storage.backup import verify_backup
from app.storage.migrations import MigrationError, schema_status_for_path
from app.storage.snapshot import snapshot_database

app = typer.Typer(
    no_args_is_help=True,
    help="Local IELTS Academic Reading generation and practice studio.",
)


def build_service(config_path: Path, *, require_api_key: bool = False) -> ReadingStudioService:
    return ReadingStudioService(AppConfig.load(config_path, require_api_key=require_api_key))


@app.command("import")
def import_source(
    source: Annotated[Path, typer.Argument(exists=True, readable=True)],
    level: Annotated[Difficulty, typer.Option("--level")] = Difficulty.STANDARD,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Import and index a source without making any API request."""
    service = _service(config)
    manifest = _guard(
        lambda: service.import_source(
            source,
            difficulty=level,
            question_types=default_question_types(level),
        )
    )
    typer.echo(f"Corpus ID: {manifest.corpus.id}")
    typer.echo(f"章节: {manifest.chapter_count}; 生成单元: {manifest.unit_count}")
    typer.echo(f"解析置信度: {manifest.confidence:.3f}")
    if manifest.diagnostics:
        typer.echo("诊断: " + ", ".join(manifest.diagnostics))


@app.command()
def inspect(
    corpus_id: str,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Inspect corpus metadata, status counts, and sample approval."""
    details = _guard(lambda: _service(config).inspect_corpus(corpus_id))
    corpus = details["corpus"]
    typer.echo(f"Corpus ID: {corpus.id}")
    typer.echo(f"Name: {corpus.name}")
    typer.echo(f"Chapters: {corpus.chapter_count}; Units: {details['unit_count']}")
    typer.echo("Statuses: " + json.dumps(details["statuses"], ensure_ascii=False, sort_keys=True))
    typer.echo(f"Sample approved: {'yes' if details['approval'] else 'no'}")


@app.command()
def estimate(
    corpus_id: str,
    range_spec: Annotated[str | None, typer.Option("--range")] = None,
    level: Annotated[Difficulty, typer.Option("--level")] = Difficulty.STANDARD,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Estimate requests and tokens entirely offline."""
    service = _service(config)
    ordinals = _guard(lambda: parse_range(range_spec))
    value = _guard(lambda: service.estimate_corpus(corpus_id, ordinals))
    typer.echo(f"目标难度: {level.value}")
    _print_estimate(value)


@app.command()
def sample(
    corpus_id: str,
    level: Annotated[Difficulty, typer.Option("--level")] = Difficulty.STANDARD,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Generate exactly one sample; never approves it automatically."""
    service = _service(config, require_api_key=True)
    result = _guard(
        lambda: service.generate_sample(corpus_id, level, default_question_types(level))
    )
    typer.echo(f"Sample unit: {result.unit_id}")
    typer.echo(f"Status: {result.status.value}")
    typer.echo("Review this sample before running approve-sample.")


@app.command("approve-sample")
def approve_sample(
    corpus_id: str,
    unit_id: str,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Record explicit human approval of a completed sample."""
    approval = _guard(lambda: _service(config).approve_sample(corpus_id, unit_id))
    typer.echo(f"Approved sample: {approval['payload']['unit_id']}")


@app.command()
def generate(
    corpus_id: str,
    range_spec: Annotated[str | None, typer.Option("--range")] = None,
    all_units: Annotated[bool, typer.Option("--all")] = False,
    level: Annotated[Difficulty, typer.Option("--level")] = Difficulty.STANDARD,
    yes: Annotated[bool, typer.Option("--yes")] = False,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Create and synchronously run an approved batch."""
    if all_units and range_spec:
        _abort("--all and --range cannot be used together")
    service = _service(config)
    if not service.is_corpus_approved(corpus_id):
        _abort("样篇尚未批准；请先运行 approve-sample")
    ordinals = None if all_units else _guard(lambda: parse_range(range_spec))
    value = _guard(lambda: service.estimate_corpus(corpus_id, ordinals))
    _print_estimate(value)
    if all_units and not yes:
        confirmation = typer.prompt("输入“确认全部生成”以继续", default="")
        if confirmation != "确认全部生成":
            _abort("未开始生成")
    if service.config.deepseek_api_key is None:
        _abort("DEEPSEEK_API_KEY is required for API work")
    job = _guard(
        lambda: service.create_job(
            corpus_id,
            ordinals,
            difficulty=level,
            question_types=default_question_types(level),
        )
    )
    typer.echo(f"Job ID: {job['id']}")
    summary = _guard(lambda: service.run_job(job["id"]))
    typer.echo(
        f"Completed: {len(summary.completed)}; Failed: {len(summary.failed)}; "
        f"Needs review: {len(summary.needs_review)}"
    )


@app.command()
def resume(
    job_id: str,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Recover interrupted units and continue a job."""
    service = _service(config, require_api_key=True)
    summary = _guard(lambda: service.resume_job(job_id))
    typer.echo(f"Resumed {job_id}; completed this run: {len(summary.completed)}")


@app.command()
def retry(
    job_id: str,
    failed_only: Annotated[bool, typer.Option("--failed-only")] = False,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Create a retry job, optionally containing failed units only."""
    service = _service(config, require_api_key=True)
    job = _guard(lambda: service.retry_job(job_id, failed_only=failed_only))
    typer.echo(f"Retry Job ID: {job['id']}")
    summary = _guard(lambda: service.run_job(job["id"]))
    typer.echo(f"Completed this retry: {len(summary.completed)}")


@app.command("export")
def export_command(
    job_id: str,
    format_name: Annotated[str, typer.Option("--format")] = "json",
    workbook_size: Annotated[int, typer.Option("--workbook-size", min=20, max=50)] = 20,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Export completed packages without making an API request."""
    formats = {part.strip().lower() for part in format_name.split(",") if part.strip()}
    if not formats or not formats <= {"json", "html", "docx"}:
        _abort("--format must contain json, html, or docx")
    paths = _guard(lambda: _service(config).export_job(job_id, formats, workbook_size=workbook_size))
    for path in paths:
        typer.echo(str(path))


@app.command()
def snapshot(
    target: Annotated[Path, typer.Option("--target", help="新快照路径，已存在的文件将被保留")],
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Write a consistent SQLite snapshot; safe to run while the service is running."""
    settings = _guard(lambda: AppConfig.load(config))
    try:
        created = _guard(lambda: snapshot_database(settings.database_path, target))
    except (OSError, sqlite3.Error):
        _abort("快照写入失败，请使用全新文件名并检查数据库和磁盘权限")
        return
    if not created:
        typer.echo(f"数据库尚不存在，未生成快照: {settings.database_path}")
        return
    typer.echo(f"快照: {target}")


@app.command("verify-backup")
def verify_backup_command(
    archive: Annotated[Path, typer.Argument(help="格式 3 的备份 ZIP 文件")],
    restore_to: Annotated[
        Path | None, typer.Option("--restore-to", help="校验成功后还原到尚不存在的新目录")
    ] = None,
) -> None:
    """离线核验清单、附件及 SQLite 快照，可选还原到新目录。"""
    stats = _guard(lambda: verify_backup(archive, restore_to))
    typer.echo(f"校验通过。数据库 {stats['databases']} 个，附件 {stats['files']} 个，合计 {stats['bytes']} 字节。")
    if stats["unsettled"]:
        typer.echo(f"含 {stats['unsettled']} 个未结束任务。请人工核对任务与费用，禁止直接恢复并启动工作进程。")
    if restore_to is not None:
        typer.echo("已还原到指定的新目录，运行中的服务与数据路径保持不变。")
        typer.echo(f"原文已重绑 {stats['bound']} 份，需人工核对 {stats['manual']} 份。"
                   "外部来源请在材料库重新绑定。移动目录后请重新核对。")
        typer.echo(f"已清除会话、限流与工作进程心跳，已跳过诊断文件 {stats['diagnostics']} 个。请重新登录。")


@app.command()
def migrate(
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
    check: Annotated[bool, typer.Option("--check", help="只显示版本状态，不修改数据库")] = False,
) -> None:
    """Apply pending SQLite schema migrations, or report the current revision."""
    from app.storage.database import Database

    settings = _guard(lambda: AppConfig.load(config))
    database = Database(settings.database_path)
    current, head = _guard(lambda: schema_status_for_path(settings.database_path))
    typer.echo(f"数据库: {settings.database_path}")
    typer.echo(f"当前版本: {current or '未迁移'}")
    typer.echo(f"目标版本: {head}")
    if current == head:
        typer.echo("无需迁移。")
        return
    if check:
        _abort(f"数据库需要迁移: {current or '未迁移'} -> {head}")
    result = _guard(lambda: database.migrate())
    typer.echo(f"已迁移: {result.from_revision or '未迁移'} -> {result.to_revision}")


@app.command()
def worker(
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
    once: Annotated[bool, typer.Option("--once", help="只处理队列中的作业，然后退出")] = False,
    poll_interval: Annotated[float, typer.Option("--poll-interval", min=0.2)] = 2.0,
    lease_seconds: Annotated[int, typer.Option("--lease-seconds", min=30, max=3600)] = 300,
    max_jobs: Annotated[int | None, typer.Option("--max-jobs", min=1)] = None,
) -> None:
    """Run the durable job worker so long generations survive restarts."""
    import signal
    import threading

    from app.pipeline.worker import JobWorker

    service = _service(config)
    jobs = JobWorker(service, lease_seconds=lease_seconds, poll_interval=poll_interval)
    if once:
        finished = jobs.run_once()
        if finished is None:
            typer.echo("队列为空，没有可认领的作业。")
            return
        typer.echo(f"已处理: {finished.id} ({finished.status})")
        return

    stop = threading.Event()

    def handle_signal(signum, _frame) -> None:
        typer.echo(f"收到信号 {signum}，完成当前作业后退出。", err=True)
        stop.set()

    for name in ("SIGTERM", "SIGINT"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handle_signal)
    processed = jobs.run_forever(stop_event=stop, max_jobs=max_jobs)
    typer.echo(f"worker 退出，处理作业数: {processed}")


@app.command()
def serve(
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", min=1, max=65535)] = 8000,
    config: Annotated[Path, typer.Option("--config")] = Path("config.yaml"),
) -> None:
    """Start the FastAPI interface."""
    import uvicorn

    from app.web.app import create_app

    service = _service(config)
    local_hosts = {"127.0.0.1", "localhost", "::1"}
    remote = host not in local_hosts
    if remote:
        # Refuse to expose an unsafe configuration: credentials, HTTPS declaration,
        # proxy trust and a real session secret are all verified before binding.
        issues = service.config.production_issues(host=host)
        if issues:
            _abort(
                "拒绝以不安全的配置公开监听（详见 docs/security.md）:\n- "
                + "\n- ".join(issues)
            )
    typer.echo(f"http://{host}:{port}")
    if remote:
        typer.echo(
            "提示：公网访问请放在 HTTPS 反向代理之后。浏览器只在安全上下文"
            "（https 或 localhost）提供部分 Web API，且 Basic 口令不能在明文 HTTP 上传输。"
            "反代需转发 Host、X-Forwarded-For 与 X-Forwarded-Proto。"
        )
    uvicorn.run(
        create_app(config=service.config, service=service),
        host=host,
        port=port,
        proxy_headers=True,
    )


def parse_range(value: str | None) -> list[int] | None:
    if value is None or not value.strip() or value.strip().casefold() == "all":
        return None
    result: list[int] = []
    for part in value.split(","):
        token = part.strip()
        if not token:
            raise ValueError("Range contains an empty item")
        if "-" in token:
            pieces = token.split("-", 1)
            start, end = (int(piece) for piece in pieces)
            if start < 1 or end < start:
                raise ValueError(f"Invalid range: {token}")
            result.extend(range(start, end + 1))
        else:
            ordinal = int(token)
            if ordinal < 1:
                raise ValueError("Unit ordinals start at 1")
            result.append(ordinal)
    return list(dict.fromkeys(result))


def _service(config: Path, *, require_api_key: bool = False) -> ReadingStudioService:
    return _guard(lambda: build_service(config, require_api_key=require_api_key))


def _print_estimate(value) -> None:
    typer.echo(f"生成单元: {value.unit_count}")
    typer.echo(f"预计 API 请求: {value.minimum_requests}–{value.maximum_requests}")
    typer.echo(f"预计 Token: {value.minimum_tokens}–{value.maximum_tokens}")
    if not value.pricing_available:
        typer.echo("未配置价格，不显示金额估算。")


def _guard(action):
    try:
        return action()
    except (
        ConfigurationError,
        MigrationError,
        KeyError,
        ValueError,
        PermissionError,
        FileNotFoundError,
    ) as exc:
        _abort(redact_secrets(exc))


def _abort(message: object) -> None:
    typer.echo(str(message), err=True)
    raise typer.Exit(code=2)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
