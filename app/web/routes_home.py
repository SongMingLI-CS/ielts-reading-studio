import datetime as dt
import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from starlette.requests import Request

from app.models import Corpus, GenerationUnit, UnitStatus
from app.novel_paths import current_novel_root
from app.pipeline.service import ReadingStudioService
from app.vocabulary import due_rows, study_rows

from .dependencies import get_service
from .progress import draft_progress, question_numbers

# 复习待办必须与错题页用同一份判定，否则首页和错题页会对同一批作答给出不同数字。
from .routes_practice import _attempt_package, mistake_items
from .templating import templates

router = APIRouter()
TEMPLATES = templates()


@lru_cache(maxsize=2)
def _catalog_size(path: Path, modified_ns: int, size: int) -> int:
    """Cache the count only, invalidating on asset replacement."""
    catalog = json.loads(path.read_text(encoding="utf-8"))
    return len(catalog) if isinstance(catalog, list) else 0


@router.get("/")
def dashboard(
    request: Request,
    service: Annotated[ReadingStudioService, Depends(get_service)],
):
    library = service.repository.completed_library()
    attempts = service.repository.list_practice_attempts()
    root = current_novel_root(service.config)
    novel_report_path = root / "reports" / "chapter_detection.json" if root else None
    novel_chapters = 0
    catalog_size = 0
    if novel_report_path and novel_report_path.exists():
        try:
            novel_chapters = int(
                json.loads(novel_report_path.read_text(encoding="utf-8")).get(
                    "detected_chapters", 0
                )
            )
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    catalog_path = (
        Path(__file__).parents[2]
        / "components"
        / "context-novel"
        / "data"
        / "vocabulary.json"
    )
    try:
        info = catalog_path.stat()
        catalog_size = _catalog_size(catalog_path, info.st_mtime_ns, info.st_size)
    except (OSError, ValueError):
        pass
    return TEMPLATES.TemplateResponse(
        request,
        "home.html",
        {
            "corpora_count": service.repository.corpus_count(),
            "reading_count": len(library),
            "novel_chapters": novel_chapters,
            "catalog_size": catalog_size,
            "next_step": next_step(service, library=library, attempts=attempts),
            "review": review_workload(service, library=library, attempts=attempts),
        },
    )


def next_step(
    service: ReadingStudioService,
    *,
    library: list[tuple[Corpus, GenerationUnit]] | None = None,
    attempts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """首页只回答一个问题：现在该点哪里。

    有草稿就先继续草稿——而且**不能**带 ``?fresh=1``，那会丢掉已经写好的答案；
    没有草稿就推荐第一篇没做过的；全部都做过就重做最近一篇；一篇都没有则引导导入。
    """

    if attempts is None:
        attempts = service.repository.list_practice_attempts()
    for attempt in attempts:
        if attempt["status"] != "in_progress":
            continue
        card = _resume_card(service, attempt)
        if card is not None:
            return card
    attempted = {attempt["unit_id"] for attempt in attempts}
    if library is None:
        library = service.repository.completed_library()
    held = {row["unit_id"] for row in service.repository.list_review_samples("failed")}
    library = [pair for pair in library if pair[1].id not in held]
    for corpus, unit in library:
        if unit.id not in attempted:
            card = _unit_card(service, corpus, unit, kind="start", cta="开始练习 →")
            if card is not None:
                return card
    by_unit = {pair[1].id: pair for pair in library}
    for attempt in attempts:
        match = by_unit.get(attempt["unit_id"])
        if match is not None:
            card = _unit_card(
                service,
                match[0],
                match[1],
                kind="redo",
                cta="重新开始 →",
                href_suffix="?fresh=1",
            )
            if card is not None:
                return card
    return {"kind": "empty"}


def review_workload(
    service: ReadingStudioService,
    *,
    library: list[tuple[Corpus, GenerationUnit]] | None = None,
    attempts: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """今天有什么在等你：错题、生词本、到期复习词。全部来自真实记录。"""

    vocabulary = study_rows(service, library=library)
    return {
        "mistakes": len(mistake_items(service, attempts=attempts)),
        "words": sum(1 for row in vocabulary if row["status"] == "saved"),
        "due": len(due_rows(vocabulary, dt.datetime.now(dt.UTC))),
    }


def _resume_card(
    service: ReadingStudioService, attempt: dict[str, Any]
) -> dict[str, Any] | None:
    """草稿卡：标明答到第几题、还剩多少、已经花了多久。"""

    unit = service.repository.get_unit(attempt["unit_id"])
    if unit is None or unit.status != UnitStatus.COMPLETED:
        return None
    try:
        package = _attempt_package(service, unit.id, attempt)
    except (FileNotFoundError, ValueError, HTTPException):
        return None
    progress = draft_progress(package, attempt["payload"])
    numbers = question_numbers(package)
    answered = int(progress["answered"] or 0)
    upcoming = progress["upcoming"]
    elapsed = attempt["payload"].get("elapsed_seconds")
    corpus = service.repository.get_corpus(unit.corpus_id)
    return {
        "kind": "resume",
        "unit_id": unit.id,
        "title": package.passage.title,
        "source": corpus.name if corpus else "",
        "href": f"/practice/{unit.id}",
        "cta": f"继续第 {upcoming} 题 →" if upcoming is not None else "继续作答 →",
        "answered": answered,
        "total": len(numbers),
        "elapsed": elapsed if isinstance(elapsed, int) and elapsed > 0 else 0,
        "question_count": len(numbers),
        "word_count": package.passage.word_count,
    }


def _unit_card(
    service: ReadingStudioService,
    corpus: Corpus,
    unit: GenerationUnit,
    *,
    kind: str,
    cta: str,
    href_suffix: str = "",
) -> dict[str, Any] | None:
    """没有草稿时的卡片：推荐一篇没做过的，或重做最近一篇。"""

    try:
        package = service.deliverable_package(unit.id)
    except (FileNotFoundError, ValueError):
        return None
    numbers = question_numbers(package)
    return {
        "kind": kind,
        "unit_id": unit.id,
        "title": package.passage.title,
        "source": corpus.name,
        "href": f"/practice/{unit.id}{href_suffix}",
        "cta": cta,
        "answered": 0,
        "total": len(numbers),
        "elapsed": 0,
        "question_count": len(numbers),
        "word_count": package.passage.word_count,
    }
