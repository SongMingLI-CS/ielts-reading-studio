from __future__ import annotations

import datetime as dt
import tempfile
import zipfile
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from starlette.requests import Request

from app.exporters.delivery import copy_verified, read_delivery
from app.exporters.delivery import linked as _linked
from app.models import UnitStatus
from app.pipeline.service import ReadingStudioService

from .dependencies import get_service
from .templating import templates

router = APIRouter()
TEMPLATES = templates()

FORMAT_GUIDE: list[dict[str, str]] = [
    {
        "value": "html",
        "name": "HTML 单文件练习页",
        "who": "给自己或别人在手机、平板上做题",
        "what": "一个不依赖网络的 .html 文件，计时、判分、解析都在文件内部完成；交卷前界面不显示答案。",
        "keeps": "文章、题目、答案与解析、词汇",
    },
    {
        "value": "docx",
        "name": "DOCX 文档 / 练习册",
        "who": "要打印、批注或继续编辑",
        "what": "Word 文档，包含文章、题目、答案解析与词汇。选多篇时按「练习册」打包，每卷 20–50 篇。",
        "keeps": "文章、题目、答案与解析、词汇",
    },
    {
        "value": "json",
        "name": "JSON 规范数据",
        "who": "要二次加工或喂给别的程序",
        "what": "原始的 ReadingPackage，字段与数据库里完全一致，可被本项目或你自己的脚本重新读取。",
        "keeps": "全部字段（含来源覆盖、用量与质量报告）",
    },
]


def _exports_root(service: ReadingStudioService) -> Path:
    return service.config.output_dir / "exports"


def _resolve_export(service: ReadingStudioService, relative: str) -> Path:
    """Accept only ordinary files below the export root, with no link components."""
    root = _exports_root(service)
    part = Path(relative)
    missing = HTTPException(status_code=404, detail="Export not found")
    if not part.parts or part.anchor or ".." in part.parts or ":" in relative:
        raise missing
    try:
        if _linked(root):
            raise missing
        base = root.resolve(strict=True)
        current = base
        for name in part.parts:
            current = current / name
            if _linked(current):
                raise missing
        candidate = current.resolve(strict=True)
        if not candidate.is_relative_to(base) or not candidate.is_file():
            raise missing
        return candidate
    except (OSError, ValueError, RuntimeError):
        raise missing from None


def _receipt(service: ReadingStudioService, batch: str) -> dict[str, dict]:
    if (not batch or batch.startswith(".") or Path(batch).name != batch
            or any(ch in batch for ch in "/\\\\:") or batch.endswith((" ", "."))):
        raise HTTPException(status_code=404, detail="Export batch not found")
    try:
        return read_delivery(_exports_root(service) / batch)
    except (OSError, TypeError, ValueError, RuntimeError):
        raise HTTPException(status_code=404, detail="Export batch not found") from None


def _export_batches(service: ReadingStudioService) -> list[dict[str, Any]]:
    root = _exports_root(service)
    if _linked(root) or not root.is_dir():
        return []
    batches = []
    for directory in root.iterdir():
        try:
            entries = _receipt(service, directory.name)
            files = []
            for name, row in entries.items():
                relative = f"{directory.name}/{name}"
                path = _resolve_export(service, relative)
                if path.stat().st_size != row["bytes"]:
                    raise ValueError("交付文件大小不符")
                files.append({"name": path.name, "relative": relative,
                              "suffix": path.suffix.lstrip(".").upper(),
                              "kb": max(1, round(row["bytes"] / 1024))})
            batches.append({
                "name": directory.name,
                "created": dt.datetime.fromtimestamp(directory.stat().st_mtime, tz=dt.UTC),
                "files": files,
                "total_kb": round(sum(row["bytes"] for row in entries.values()) / 1024),
            })
        except (HTTPException, OSError, ValueError):
            continue
    return sorted(batches, key=lambda item: item["created"], reverse=True)


def _completed_rows(service: ReadingStudioService) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for corpus in service.repository.list_corpora():
        for unit in service.repository.list_units(corpus.id):
            if unit.status != UnitStatus.COMPLETED:
                continue
            row: dict[str, Any] = {
                "id": unit.id,
                "ordinal": unit.ordinal,
                "difficulty": unit.difficulty.value,
                "title": None,
                "questions": None,
                "passed": None,
            }
            try:
                package = service.deliverable_package(unit.id)
            except (FileNotFoundError, ValueError):
                row["passed"] = False
                rows.append(row)
                continue
            row.update(
                {
                    "title": package.passage.title,
                    "questions": sum(
                        len(group.questions) for group in package.question_groups
                    ),
                    "passed": package.quality_report.passed,
                }
            )
            rows.append(row)
    return rows


@router.get("/exports")
def export_center(
    request: Request,
    service: Annotated[ReadingStudioService, Depends(get_service)],
    created: str | None = None,
):
    units = _completed_rows(service)
    created_batch = created_count = None
    if created and ":" in created:
        created_batch, _, count = created.partition(":")
        created_count = count
    return TEMPLATES.TemplateResponse(
        request,
        "exports/index.html",
        {
            "exportable": [unit for unit in units if unit["passed"] is not False],
            "blocked": [unit for unit in units if unit["passed"] is False],
            "batches": _export_batches(service),
            "formats": FORMAT_GUIDE,
            "created_batch": created_batch,
            "created_count": created_count,
            "exports_dir": _exports_root(service),
        },
    )


@router.post("/exports")
def create_exports(
    unit_ids: Annotated[list[str], Form()],
    format_name: Annotated[str, Form(alias="format")],
    service: Annotated[ReadingStudioService, Depends(get_service)],
    workbook_size: Annotated[int, Form(ge=20, le=50)] = 20,
):
    unit_ids = list(dict.fromkeys(unit_ids))
    units = [service.repository.get_unit(unit_id) for unit_id in unit_ids]
    if any(unit is None or unit.status != UnitStatus.COMPLETED for unit in units):
        raise HTTPException(
            status_code=409, detail="Only completed units can be exported"
        )
    try:
        packages = [service.deliverable_package(unit_id) for unit_id in unit_ids]
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if any(not package.quality_report.passed for package in packages):
        raise HTTPException(
            status_code=409, detail="Only validated packages can be exported"
        )
    if format_name not in {"json", "html", "docx"}:
        raise HTTPException(status_code=422, detail="Unsupported export format")
    try:
        paths = service.exporter.export_batch(
            packages, service.config.output_dir, {format_name}, workbook_size
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="导出内容或目录不可用，请核对后重试") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail="导出未完成，请检查存储后重试") from exc
    batch = paths[0].parent.name
    return RedirectResponse(f"/exports?created={batch}:{len(paths)}", status_code=303)


class _TemporaryDownload(FileResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            Path(self.path).unlink(missing_ok=True)


def _verified_download(service, batch, entries, single=None):
    name = Path(single).name if single else f"{batch}.zip"
    snapshot = None
    try:
        with tempfile.NamedTemporaryFile(prefix="ielts-export-", suffix=Path(name).suffix,
                                         delete=False) as output:
            snapshot = Path(output.name)
            if single:
                path = _resolve_export(service, f"{batch}/{single}")
                copy_verified(path, entries[single], output)
            else:
                with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
                    for relative, entry in entries.items():
                        member = f"{batch}/{relative}"
                        path = _resolve_export(service, member)
                        with archive.open(member, "w", force_zip64=True) as target:
                            copy_verified(path, entry, target)
        response = _TemporaryDownload(snapshot, filename=name, media_type=_media_type(Path(name)))
        snapshot = None  # The response now owns cleanup, including client disconnects.
        return response
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="交付文件已变化，请重新导出") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail="暂时无法读取交付文件") from exc
    finally:
        if snapshot is not None:
            snapshot.unlink(missing_ok=True)


@router.get("/exports/file/{relative:path}")
def download_export(
    relative: str,
    service: Annotated[ReadingStudioService, Depends(get_service)],
):
    batch, _, name = relative.partition("/")
    entries = _receipt(service, batch)
    if name not in entries:
        raise HTTPException(status_code=404, detail="Export not found")
    return _verified_download(service, batch, entries, single=name)


@router.get("/exports/bundle/{batch}")
def download_export_batch(
    batch: str,
    service: Annotated[ReadingStudioService, Depends(get_service)],
):
    return _verified_download(service, batch, _receipt(service, batch))


def _media_type(path: Path) -> str:
    return {
        ".html": "text/html; charset=utf-8",
        ".json": "application/json",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".zip": "application/zip",
    }.get(path.suffix.casefold(), "application/octet-stream")
