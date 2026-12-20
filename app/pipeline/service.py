from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from app.agents.author import AuthorAgent
from app.agents.deepseek import DeepSeekProvider
from app.agents.examiner import ExaminerAgent
from app.config import AppConfig
from app.exporters.service import ExportService
from app.models import (
    Corpus,
    Difficulty,
    GenerationUnit,
    QuestionType,
    ReadingPackage,
    UnitStatus,
)
from app.planning.boundaries import BoundaryEdit, apply_boundary_edits
from app.planning.estimate import estimate_run
from app.planning.importer import CorpusImporter
from app.planning.units import (
    build_manifest,
    default_question_types,
    plan_units,
    unit_source_text,
)
from app.security.budget import check_batch_cost, enforce
from app.storage.artifacts import ArtifactStore
from app.storage.database import Database
from app.storage.lease import owned_by, owns_job
from app.storage.metering import RequestMeter
from app.storage.repositories import (
    RUNNING_RECOVERY_STATUSES,
    CapacityExceeded,
    PackageUnavailable,
    Repository,
    package_digest,
    review_blocks,
)
from app.validators.similarity import QuestionIndex
from app.writing.models import WritingEvaluationRequest, WritingEvaluationResponse
from app.writing.service import WritingEvaluationService

from .batch_runner import BatchRunner
from .queue import READING_KIND, JobQueue, QueueLimitError, new_worker_id
from .unit_runner import UnitRunner


class ReadingStudioService:
    """Application-facing facade shared by the CLI and local web UI."""

    def __init__(
        self,
        config: AppConfig,
        *,
        provider: Any | None = None,
    ) -> None:
        self.config = config
        self.database = Database(config.database_path)
        # Migration must succeed before anything else is wired: a half-migrated schema
        # is not something the rest of the application can reason about.
        self.migration = self.database.migrate()
        self.repository = Repository(self.database)
        self.meter = RequestMeter(self.database)
        # Shared with the worker process: the web side only enqueues, the worker claims.
        self.queue = JobQueue(self.database, lease_seconds=config.job_lease_seconds)
        self.store = ArtifactStore(config.output_dir)
        self.importer = CorpusImporter(config, repository=self.repository, store=self.store)
        self.exporter = ExportService()
        self._provider = provider
        self._question_index = QuestionIndex(threshold=config.question_duplicate_threshold)

    def evaluate_writing(
        self, submission: WritingEvaluationRequest
    ) -> WritingEvaluationResponse:
        provider = self._provider
        if provider is None:
            provider = DeepSeekProvider(self.config, meter=self.meter)
            self._provider = provider
        return WritingEvaluationService(provider, self.config, self.repository).evaluate(
            submission
        )

    def import_source(
        self,
        path: str | Path,
        *,
        difficulty: Difficulty = Difficulty.STANDARD,
        question_types: list[QuestionType] | None = None,
    ):
        return self.importer.import_source(
            Path(path),
            difficulty=difficulty,
            question_types=question_types,
        )

    def source_text_for_unit(self, unit: GenerationUnit) -> str:
        chapters = {
            chapter_id: self.repository.get_source_chapter(chapter_id)
            for chapter_id in unit.source_chapter_ids
        }
        if any(chapter is None for chapter in chapters.values()):
            raise KeyError(f"Source chapters missing for unit {unit.id}")
        return unit_source_text(unit, chapters)  # type: ignore[arg-type]

    def build_question_index(self, *, refresh: bool = False) -> QuestionIndex:
        """Refresh only changed on-disk editions, even when their IDs are stable."""
        with self.store.question_gate():
            self._sync_index(self._question_index, refresh=refresh)
            return self._question_index

    def _sync_index(self, index: QuestionIndex, *, refresh: bool = False) -> None:
        versions = {}
        revised = self.repository.revised_versions()
        for uid in self.repository.completed_ids():
            if uid in revised:
                versions[uid] = revised[uid]
                continue
            try:
                stat = self.store._destination(Path("packages") / f"{uid}.json").stat()
            except (FileNotFoundError, ValueError):
                versions[uid] = None
            else:
                versions[uid] = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        index.sync(versions, self.load_package, refresh=refresh)

    def duplicate_report(
        self, *, threshold: float | None = None
    ) -> list[dict[str, Any]]:
        """已完成篇目之间的近似重复题，供审阅页展示。"""
        index = self.build_question_index(refresh=True)
        pairs = index.duplicate_pairs(
            threshold=self.config.question_report_threshold
            if threshold is None
            else threshold
        )
        return [
            {
                "score": round(pair.score * 100),
                "left": pair.left.as_dict(),
                "right": pair.right.as_dict(),
            }
            for pair in pairs
        ]

    def unit_runner(self, question_index: QuestionIndex | None = None) -> UnitRunner:
        provider = self._provider
        if provider is None:
            provider = DeepSeekProvider(self.config, meter=self.meter)
            self._provider = provider
        return UnitRunner(
            config=self.config,
            repository=self.repository,
            store=self.store,
            author=AuthorAgent(provider, self.config),
            examiner=ExaminerAgent(provider, self.config),
            source_text_loader=self.source_text_for_unit,
            question_index=question_index,
            sync_index=self._sync_index,
        )

    def inspect_corpus(self, corpus_id: str) -> dict[str, Any]:
        corpus = self.repository.get_corpus(corpus_id)
        if corpus is None:
            raise KeyError(f"Unknown corpus: {corpus_id}")
        units = self.repository.list_units(corpus_id)
        return {
            "corpus": corpus,
            "unit_count": len(units),
            "statuses": _counts(unit.status.value for unit in units),
            "approval": self.current_approval(corpus_id),
        }

    def apply_boundary_overrides(
        self,
        corpus_id: str,
        edits: list[BoundaryEdit],
    ):
        with self.store.resource_gate("corpus", corpus_id):
            return self._edit_boundaries(corpus_id, edits)

    def _edit_boundaries(self, corpus_id: str, edits: list[BoundaryEdit]):
        corpus = self.repository.get_corpus(corpus_id)
        if corpus is None:
            raise KeyError(f"Unknown corpus: {corpus_id}")
        units = self.repository.list_units(corpus_id)
        if any(unit.status != UnitStatus.INDEXED for unit in units):
            raise PermissionError("Chapter boundaries are frozen after generation starts")
        if (
            self.repository.list_jobs(corpus_id)
            or self.repository.get_latest_corpus_approval(corpus_id)
            or self.repository.corpus_has_stage_attempts(corpus_id)
        ):
            raise PermissionError("Chapter boundaries are frozen after job creation or sample approval")
        chapters = self.repository.list_source_chapters(corpus_id)
        changed_chapters = apply_boundary_edits(chapters, edits)
        difficulty = units[0].difficulty if units else Difficulty.STANDARD
        question_types = units[0].question_types if units else default_question_types(difficulty)
        changed_units = plan_units(
            changed_chapters,
            self.config,
            difficulty,
            question_types,
            corpus_id=corpus_id,
        )
        changed_corpus = corpus.model_copy(update={"chapter_count": len(changed_chapters)})
        previous = self.importer.load_manifest(corpus)
        manifest = build_manifest(
            changed_corpus,
            changed_chapters,
            changed_units,
            confidence=previous.confidence if previous else 1.0,
            diagnostics=previous.diagnostics if previous else [],
            candidate_chapters=[],
        )
        relative = self.importer.writable_manifest(changed_corpus)
        self.repository.replace_corpus_index(changed_corpus, changed_chapters, changed_units)
        self.store.write_json(relative, manifest)
        self.store.write_json(
            relative.parent / "boundary-overrides.json",
            {"edits": [edit.model_dump(mode="json") for edit in edits]},
        )
        return manifest

    def selected_units(self, corpus_id: str, ordinals: list[int] | None = None) -> list[GenerationUnit]:
        units = self.repository.list_units(corpus_id)
        if self.repository.get_corpus(corpus_id) is None:
            raise KeyError(f"Unknown corpus: {corpus_id}")
        if ordinals is None:
            return units
        requested = set(ordinals)
        selected = [unit for unit in units if unit.ordinal in requested]
        missing = sorted(requested - {unit.ordinal for unit in selected})
        if missing:
            raise ValueError(f"Unknown unit ordinals: {missing}")
        return selected

    def estimate_corpus(self, corpus_id: str, ordinals: list[int] | None = None):
        return estimate_run(
            self.selected_units(corpus_id, ordinals),
            self.config.author_revision_limit,
            self.config.examiner_revision_limit,
        )

    def corpus_deletion_impact(self, corpus_id: str) -> dict[str, Any]:
        """Everything a corpus deletion would remove, so it can be reviewed first."""
        corpus = self.repository.get_corpus(corpus_id)
        if corpus is None:
            raise KeyError(f"Unknown corpus: {corpus_id}")
        units = self.repository.list_units(corpus_id)
        unit_ids = {unit.id for unit in units}
        statuses = _counts(unit.status.value for unit in units)
        jobs = self.repository.list_jobs(corpus_id)
        attempts = [
            attempt
            for attempt in self.repository.list_practice_attempts()
            if attempt["unit_id"] in unit_ids
        ]
        artifacts = [path for path in self._corpus_artifact_paths(corpus, unit_ids) if path.exists()]
        return {
            "corpus": corpus,
            "statuses": statuses,
            "units": len(units),
            "chapters": self.repository.count_source_chapters(corpus_id),
            "completed": statuses.get(UnitStatus.COMPLETED.value, 0),
            "needs_review": statuses.get(UnitStatus.NEEDS_REVIEW.value, 0),
            "failed": statuses.get(UnitStatus.FAILED.value, 0),
            "running": sum(
                statuses.get(status.value, 0) for status in RUNNING_RECOVERY_STATUSES
            ),
            "practice_attempts": len(attempts),
            "graded_attempts": sum(
                1 for attempt in attempts if attempt["status"] == "submitted"
            ),
            "jobs": len(jobs),
            "active_jobs": [
                job["id"] for job in jobs if job["status"] in {"queued", "running", "paused", "blocked"}
            ],
            "approved": self.is_corpus_approved(corpus_id),
            "artifacts": artifacts,
            "artifact_count": len(artifacts),
            "artifact_bytes": sum(_path_size(path) for path in artifacts),
        }

    def delete_corpus(self, corpus_id: str) -> dict[str, Any]:
        """Delete a corpus, its rows and its artifacts. Callers confirm first."""
        with self.store.resource_gate("corpus", corpus_id):
            return self._delete_locked(corpus_id)

    def _delete_locked(self, corpus_id: str) -> dict[str, Any]:
        impact = self.corpus_deletion_impact(corpus_id)
        if impact["running"] or impact["active_jobs"]:
            raise PermissionError(
                "Corpus has running units or an active job; finish or cancel it first"
            )
        units = self.repository.list_units(corpus_id)
        removed = [
            path
            for path in self._corpus_artifact_paths(
                impact["corpus"], {unit.id for unit in units}
            )
            if path.exists()
        ]
        roots = (self.store.root.resolve(), self.config.input_dir.resolve())
        for path in removed:
            if path.is_symlink() or not any(root in path.resolve().parents for root in roots):
                raise PermissionError("清理范围超出材料目录，已停止删除")
        # A database rollback must never remove a live corpus's only copy.
        counts = self.repository.delete_corpus(corpus_id)
        pending = []
        for path in removed:
            try:
                _remove_path(path)
            except OSError:
                pending.append(path)
        return {
            "counts": counts, "removed": [path for path in removed if path not in pending],
            "cleanup_pending": pending, "impact": impact,
        }

    def _corpus_artifact_paths(self, corpus: Corpus, unit_ids: set[str]) -> list[Path]:
        manifest = self.importer.locate_manifest(corpus)
        paths: list[Path] = [self.config.input_dir / corpus.id]
        if manifest is not None:
            paths.append(manifest.parent)
        for unit_id in sorted(unit_ids):
            paths.extend(
                [
                    self.store.root / "packages" / f"{unit_id}.json",
                    self.store.root / "stage_payloads" / unit_id,
                    self.store.root / "raw_responses" / unit_id,
                    self.store.root / "reports" / unit_id,
                    self.store.root / "failed" / f"{unit_id}.json",
                ]
            )
        for job in self.repository.list_jobs(corpus.id):
            paths.append(self.store.root / "reports" / f"{job['id']}-summary.json")
        return paths

    def generate_sample(
        self,
        corpus_id: str,
        difficulty: Difficulty = Difficulty.STANDARD,
        question_types: list[QuestionType] | None = None,
    ):
        units = self.selected_units(corpus_id)
        if not units:
            raise ValueError("Corpus has no reliable generation units")
        selected_types = question_types or default_question_types(difficulty)
        unit = self.configure_units(
            corpus_id, [units[0].ordinal], difficulty, selected_types, persist=False,
        )[0]
        runner = self.unit_runner(self.build_question_index())
        job_id = self.repository.start_sample(unit)
        return runner.run(unit.id, job_id=job_id)

    def configure_units(
        self,
        corpus_id: str,
        ordinals: list[int] | None,
        difficulty: Difficulty,
        question_types: list[QuestionType],
        *,
        persist: bool = True,
    ) -> list[GenerationUnit]:
        if len(question_types) != 3 or len(set(question_types)) != 3:
            raise ValueError("Exactly three distinct question types are required")
        configured: list[GenerationUnit] = []
        for unit in self.selected_units(corpus_id, ordinals):
            if unit.difficulty == difficulty and unit.question_types == question_types:
                configured.append(unit)
                continue
            if unit.status != UnitStatus.INDEXED:
                raise ValueError(f"Unit {unit.ordinal} has started and its generation settings are frozen")
            changed = unit.model_copy(
                update={
                    "difficulty": difficulty,
                    "question_types": list(question_types),
                    "config_snapshot": {
                        **unit.config_snapshot,
                        "difficulty": difficulty.value,
                        "question_types": [value.value for value in question_types],
                    },
                }
            )
            if persist and not self.repository.update_indexed_unit(changed):
                raise RuntimeError(f"Could not configure unit {unit.id}")
            configured.append(changed)
        return configured

    def approve_sample(self, corpus_id: str, unit_id: str) -> dict[str, Any]:
        unit = self.repository.get_unit(unit_id)
        if unit is None or unit.corpus_id != corpus_id:
            raise ValueError("Sample unit does not belong to the corpus")
        if unit.status != UnitStatus.COMPLETED:
            raise ValueError("Sample unit must be completed before approval")
        try:
            package = self.deliverable_package(unit_id)
        except FileNotFoundError as exc:
            raise PackageUnavailable("样篇题包缺失，请恢复后再审批") from exc
        approval_id = f"{corpus_id}:{unit_id}"
        payload = {
            "unit_id": unit_id,
            "approved": True,
            "package_version": package_digest(package),
            "difficulty": unit.difficulty.value,
            "question_types": [value.value for value in unit.question_types],
        }
        self.repository.record_corpus_approval(approval_id, corpus_id, "approved", payload)
        return {"id": approval_id, "corpus_id": corpus_id, "status": "approved", "payload": payload}

    def is_corpus_approved(self, corpus_id: str) -> bool:
        return self.current_approval(corpus_id) is not None

    def current_approval(self, corpus_id: str) -> dict | None:
        approval = self.repository.get_latest_corpus_approval(corpus_id)
        return approval if self._approval_matches(approval) else None

    def _approval_matches(self, approval: dict | None) -> bool:
        if not approval or approval["status"] != "approved":
            return False
        payload = approval["payload"]
        try:
            package = self.deliverable_package(payload["unit_id"])
        except (KeyError, FileNotFoundError, ValueError):
            return False
        return payload.get("package_version") == package_digest(package)

    def deliverable_package(self, unit_id: str) -> ReadingPackage:
        package = self.load_package(unit_id)
        if not package.quality_report.passed or review_blocks(
            self.repository.get_review_sample(unit_id), package_digest(package)
        ):
            raise PackageUnavailable("题包未通过质量检查或正待人工复核")
        return package

    def create_job(
        self,
        corpus_id: str,
        ordinals: list[int] | None = None,
        *,
        batch_size: int | None = None,
        concurrency: int | None = None,
        difficulty: Difficulty | None = None,
        question_types: list[QuestionType] | None = None,
        idempotency_key: str | None = None,
        retry_of: str | None = None,
        expected_approval: tuple[str | None, str | None] | None = None,
    ) -> dict[str, Any]:
        approval = self.repository.get_latest_corpus_approval(corpus_id)
        if not self._approval_matches(approval):
            raise PermissionError("A completed sample must be explicitly approved before batch generation")
        if expected_approval is not None and expected_approval != (
            approval["payload"]["unit_id"], approval["payload"]["package_version"]
        ):
            raise PermissionError("样篇或批准版本已变化，请从材料页重新核对范围")
        approved_difficulty = Difficulty(approval["payload"]["difficulty"])
        approved_types = [QuestionType(value) for value in approval["payload"]["question_types"]]
        selected_difficulty = difficulty or approved_difficulty
        selected_types = question_types or approved_types
        if selected_difficulty != approved_difficulty or selected_types != approved_types:
            raise PermissionError("Batch settings must match the explicitly approved sample")

        def reuse(existing):
            # The same sorted key may refer to another order or a superseded approval.
            snapshot = existing.payload
            if (existing.kind != READING_KIND or existing.corpus_id != corpus_id
                    or snapshot.get("sample_id") != approval["payload"]["unit_id"]
                    or snapshot.get("sample_version") != approval["payload"]["package_version"]
                    or snapshot.get("difficulty") != selected_difficulty.value
                    or snapshot.get("question_types") != [value.value for value in selected_types]):
                raise ValueError("同一请求的作业配置或样篇版本已变化，请先核对原任务")
            return self.repository.get_job(existing.id)

        if idempotency_key:
            # A double-clicked "start" must not buy two batches of model calls.
            existing = self.queue.find_active_by_key(idempotency_key)
            if existing is not None:
                return reuse(existing)
        running = self.queue.running_count()
        if running >= self.config.max_active_jobs:
            raise QueueLimitError(
                f"已有 {running} 个排队或运行中的任务（上限 {self.config.max_active_jobs}）；"
                "请等待完成，或先暂停/取消旧任务再提交"
            )
        units = [
            unit
            for unit in self.configure_units(
                corpus_id,
                ordinals,
                selected_difficulty,
                selected_types,
                persist=False,
            )
            if unit.status != UnitStatus.COMPLETED
        ]
        # Refuse a batch whose offline estimate already exceeds the run budget: a job that
        # cannot finish within the configured cost must not occupy the queue.
        estimate = estimate_run(
            units,
            self.config.author_revision_limit,
            self.config.examiner_revision_limit,
        )
        enforce(
            check_batch_cost(
                estimated_tokens=estimate.maximum_tokens,
                limit=self.config.max_estimated_tokens_per_run,
                units=len(units),
            )
        )
        job_id = str(uuid4())
        selected_batch_size = self.config.batch_size if batch_size is None else batch_size
        selected_concurrency = self.config.concurrency if concurrency is None else concurrency
        if not 1 <= selected_batch_size <= 100:
            raise ValueError("batch_size must be between 1 and 100")
        if not 1 <= selected_concurrency <= 8:
            raise ValueError("concurrency must be between 1 and 8")
        if not units:
            raise ValueError("没有可处理的单元，请刷新后重新选择")
        limit = min(selected_batch_size, self.config.max_units_per_run)
        if len(units) > limit:
            raise ValueError(
                f"本次选择了 {len(units)} 个待处理单元，超过 batch_size 或运行上限 {limit}，"
                "请缩小范围后分批提交。尚未启动生成。"
            )
        payload = {
            "unit_ids": [unit.id for unit in units],
            "sample_id": approval["payload"]["unit_id"],
            "sample_version": approval["payload"]["package_version"],
            "ordinals": [unit.ordinal for unit in units],
            "batch_size": selected_batch_size,
            "concurrency": selected_concurrency,
            "difficulty": selected_difficulty.value,
            "question_types": [value.value for value in selected_types],
        }
        if retry_of is not None:
            payload["retry_of"] = retry_of
        try:
            self.repository.create_job(
                job_id,
                corpus_id,
                "queued",
                payload,
                idempotency_key=idempotency_key,
                bind_units=payload["unit_ids"],
                configured=units,
                active_limit=self.config.max_active_jobs,
                approved_sample=(approval["payload"]["unit_id"], approval["payload"]["package_version"]),
            )
        except CapacityExceeded as exc:
            raise QueueLimitError(str(exc)) from exc
        except IntegrityError:
            # Another request with the same key won the race; reuse its job.
            if not idempotency_key:
                raise
            existing = self.queue.find_active_by_key(idempotency_key)
            if existing is None:  # pragma: no cover - the winner is committed
                raise
            return reuse(existing)
        return self.repository.get_job(job_id)
    def run_job(self, job_id: str, *, question_index: QuestionIndex | None = None):
        if owns_job(job_id):
            return self._run_claimed(job_id, question_index)

        # Synchronous commands use the same fencing token as a background worker.
        from .worker import Heartbeat

        worker_id = new_worker_id("cli")
        job = self.queue.claim(worker_id, kinds=(READING_KIND,), job_id=job_id)
        if job is None:
            raise ValueError("作业已由其他执行器领取或当前不可运行")
        heartbeat = Heartbeat(self.queue, job_id, worker_id)
        heartbeat.attempt = job.attempts
        heartbeat.start()
        error = None
        try:
            with owned_by(self.database, job):
                return self._run_claimed(job_id, question_index)
        except Exception as exc:
            error = f"cli_failed:{type(exc).__name__}"
            raise
        finally:
            heartbeat.stop()
            if not heartbeat.lost:
                current = self.queue.get(job_id)
                status = ("failed" if error else "completed") if current and current.status == "running" else None
                self.queue.release(job_id, worker_id, status=status, attempt=job.attempts, error_code=error)

    def _run_claimed(self, job_id: str, question_index: QuestionIndex | None):
        job = self.repository.get_job(job_id)
        if job and job["payload"].get("sample_version"):
            approval = self.current_approval(job["corpus_id"])
            if (
                not approval
                or approval["payload"]["unit_id"] != job["payload"]["sample_id"]
                or approval["payload"]["package_version"] != job["payload"]["sample_version"]
            ):
                from .batch_runner import BatchRunSummary

                self.repository.update_job(
                    job_id, status="blocked", expected="running",
                    payload={**job["payload"], "error": "样篇批准已失效，重新核对样篇后再继续"},
                )
                return BatchRunSummary(job_id=job_id, blocked=True)
        summary = BatchRunner(
            self.config,
            self.repository,
            self.store,
            self.unit_runner(
                question_index
                if question_index is not None
                else self.build_question_index()
            ),
        ).run(job_id)
        # 一批跑完后自动抽样，把"人工看一眼"变成批任务的最后一道工序。
        self.sample_job_units(job_id)
        return summary

    def sample_job_units(
        self, job_id: str, *, size: int | None = None, force: bool = False
    ) -> list[dict[str, Any]]:
        """从一批的已完成单元里抽几篇进审阅队列。

        抽样用 job_id 做随机种子：同一次抽样结果稳定，重复调用不会换样本；
        ``force=True`` 才重抽（网页上的「重新抽样」按钮）。已经人工审过的单元
        不会被重新抽出来，避免把做过的工作覆盖掉。
        """
        units = [
            unit
            for unit in self.repository.list_job_units(job_id)
            if unit.status == UnitStatus.COMPLETED
        ]
        if not units:
            return []
        if size is None:
            ratio = max(0.0, min(1.0, self.config.review_sample_rate))
            size = max(self.config.review_sample_min, round(len(units) * ratio))
        size = max(0, min(size, len(units)))
        if size == 0:
            return []
        decided = {
            row["unit_id"]
            for row in self.repository.list_review_samples()
            if row["status"] != "pending"
        }
        pending = {
            row["unit_id"]
            for row in self.repository.list_review_samples()
            if row["status"] == "pending"
        }
        unit_ids = {unit.id for unit in units}
        if force:
            candidates = list(units)
            missing = size
        else:
            # 已经在队列里等人工看的不重复写；抽够了就直接返回。
            queued = len(pending & unit_ids)
            if queued >= size:
                return []
            candidates = [
                unit for unit in units if unit.id not in decided and unit.id not in pending
            ]
            missing = size - queued
        if not candidates or missing <= 0:
            return []
        chooser = random.Random(job_id)
        picked = sorted(
            chooser.sample(candidates, min(missing, len(candidates))),
            key=lambda unit: unit.ordinal if unit.ordinal is not None else 0,
        )
        rows = [
            {
                "unit_id": unit.id,
                "job_id": job_id,
                "status": "pending",
                "payload": {"ordinal": unit.ordinal, "reason": "batch sample"},
            }
            for unit in picked
        ]
        self.repository.upsert_review_samples(rows, job_id=job_id)
        return rows

    def review_queue(self) -> dict[str, Any]:
        """审阅页数据：待审样本 + 已决样本 + 统计。"""
        samples = self.repository.list_review_samples()
        unit_ids = [row["unit_id"] for row in samples]
        units = {unit_id: self.repository.get_unit(unit_id) for unit_id in unit_ids}
        rows: list[dict[str, Any]] = []
        for sample in samples:
            unit = units.get(sample["unit_id"])
            try:
                payload = json.loads(sample.get("payload") or "{}")
            except ValueError:
                payload = {}
            row = {
                "sample": sample,
                "unit": unit,
                "package": None,
                "ordinal": (unit.ordinal if unit else payload.get("ordinal")),
                "title": None,
                "difficulty": unit.difficulty.value if unit else None,
                "questions": 0,
                "note": payload.get("note", ""),
                "reason": payload.get("reason", ""),
            }
            if unit is not None:
                try:
                    package = self.load_package(unit.id)
                except (FileNotFoundError, ValueError):
                    pass
                else:
                    row["package"] = package
                    row["package_version"] = package_digest(package)
                    row["outdated"] = bool(
                        payload.get("package_version") and
                        payload["package_version"] != row["package_version"]
                    )
                    row["title"] = package.passage.title
                    row["questions"] = sum(
                        len(group.questions) for group in package.question_groups
                    )
                    row["passed"] = package.quality_report.passed
            rows.append(row)
        pending = [row for row in rows if row["sample"]["status"] == "pending"]
        return {
            "rows": rows,
            "automatic_rejections": self.repository.rejected_units(),
            "pending": pending,
            "decided": [row for row in rows if row["sample"]["status"] != "pending"],
            "totals": {
                "all": len(rows),
                "pending": len(pending),
                "passed": sum(row["sample"]["status"] == "passed" for row in rows),
                "failed": sum(row["sample"]["status"] == "failed" for row in rows),
            },
        }

    def decide_sample(
        self, unit_id: str, *, approved: bool, note: str = "", package_version: str | None = None
    ) -> dict[str, Any]:
        with self.store.question_gate():
            return self._decide_checked(unit_id, approved, note, package_version)

    def _decide_checked(self, unit_id, approved, note, package_version):
        sample = self.repository.get_review_sample(unit_id)
        if sample is None:
            raise KeyError(f"Unit {unit_id} is not in the review queue")
        package = self.load_package(unit_id)
        if package_version is not None and package_version != package_digest(package):
            raise PackageUnavailable("题包已更新，请刷新后重新审阅")
        if approved and not package.quality_report.passed:
            raise PackageUnavailable("自动质检未通过，不能人工放行")
        status = "passed" if approved else "failed"
        self.repository.decide_review_sample(
            unit_id,
            status=status,
            decision="approve" if approved else "rework",
            note=note,
            package=package,
        )
        return {"unit_id": unit_id, "status": status, "note": note}

    def resume_job(self, job_id: str):
        job = self.repository.get_job(job_id)
        if job is None:
            raise KeyError(f"Unknown job: {job_id}")
        if job["status"] in {"paused", "blocked"}:
            if not self.queue.resume(job_id, active_limit=self.config.max_active_jobs):
                raise ValueError("原任务尚未释放，请稍后重试")
        elif job["status"] != "queued":
            raise ValueError("该状态不能直接继续，请检查任务或重试失败单元")
        return self.run_job(job_id)

    def retry_job(self, job_id: str, *, failed_only: bool = True):
        job = self.queue.get(job_id)
        if job is None:
            raise KeyError(f"Unknown job: {job_id}")
        if job.kind != READING_KIND:
            raise ValueError("只有阅读批次可以在此重试，请从对应材料页重新提交")
        units = self.repository.list_job_units(job_id, current_only=True)
        if failed_only:
            units = [unit for unit in units if unit.status == UnitStatus.FAILED]
        if not units:
            raise ValueError("本批暂无可重试单元，请核对后续作业")
        return self.create_job(job.corpus_id, [unit.ordinal for unit in units], retry_of=job_id)

    def continue_undispatched(self, job_id: str):
        """Enqueue only the unsubmitted tail, never repairs or failed attempts."""
        job = self.queue.get(job_id)
        if not job or job.kind != READING_KIND or job.status != "completed_with_errors":
            raise ValueError("只能接续部分完成的阅读生成任务")
        payload = job.payload
        units = undispatched_units(payload, self.repository.list_job_units(job_id, current_only=True))
        if not units:
            raise ValueError("本批没有可接续的未派发单元，请刷新后核对")
        return self.create_job(
            job.corpus_id, [unit.ordinal for unit in units], retry_of=job_id,
            batch_size=payload.get("batch_size"), concurrency=payload.get("concurrency"),
            difficulty=units[0].difficulty, question_types=units[0].question_types,
            expected_approval=(payload.get("sample_id"), payload.get("sample_version")),
        )

    def load_package(self, unit_id: str) -> ReadingPackage:
        sample = self.repository.get_review_sample(unit_id)
        revision = json.loads(sample["payload"]).get("active_revision") if sample else None
        if revision:
            package = ReadingPackage.model_validate_json(self.repository.practice_snapshot(unit_id, revision))
            if package.unit.id != unit_id:
                raise PackageUnavailable("修订稿与单元不匹配")
            return package
        path = self.store._destination(Path("packages") / f"{unit_id}.json")
        if not path.is_file():
            raise FileNotFoundError(f"Package not found for unit {unit_id}")
        package = ReadingPackage.model_validate_json(path.read_text(encoding="utf-8"))
        if package.unit.id != unit_id:
            raise PackageUnavailable("题包与单元不匹配")
        return package

    def export_job(
        self,
        job_id: str,
        formats: set[str],
        *,
        workbook_size: int = 20,
    ) -> list[Path]:
        job = self.repository.get_job(job_id)
        if job is None:
            raise KeyError(f"Unknown job: {job_id}")
        packages = [
            self.deliverable_package(unit.id)
            for unit in self.repository.list_job_units(job_id)
            if unit.status == UnitStatus.COMPLETED
        ]
        destination = self.config.output_dir / "exports" / job_id
        paths: list[Path] = []
        for package in packages:
            paths.extend(self.exporter.export_package(package, destination, formats - {"docx"}))
        if "docx" in formats:
            if len(packages) == 1:
                paths.extend(self.exporter.export_package(packages[0], destination, {"docx"}))
            elif packages:
                paths.extend(self.exporter.export_workbooks(packages, destination, workbook_size))
        return paths


def _counts(values) -> dict[str, int]:
    result: dict[str, int] = {}
    for value in values:
        result[value] = result.get(value, 0) + 1
    return result


def _path_size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(child.stat().st_size for child in path.rglob("*") if child.is_file())


def _remove_path(path: Path) -> None:
    """Delete a corpus artifact, refusing anything outside the known roots."""
    if path.is_file() or path.is_symlink():
        path.unlink()
        return
    if path.is_dir():
        for child in sorted(path.rglob("*"), reverse=True):
            if child.is_file() or child.is_symlink():
                child.unlink()
            elif child.is_dir():
                child.rmdir()
        path.rmdir()


def undispatched_units(payload: dict, units: list[GenerationUnit]) -> list[GenerationUnit]:
    """Legacy and interrupted jobs cannot infer dispatch from unit state alone."""
    ids = payload.get("undispatched_unit_ids")
    if not isinstance(ids, list) or not all(isinstance(uid, str) for uid in ids):
        return []
    pending = set(ids).intersection(payload.get("unit_ids") or ())
    pending.difference_update(payload.get("released_units") or {})
    return [u for u in units if u.id in pending and u.status == UnitStatus.INDEXED]
