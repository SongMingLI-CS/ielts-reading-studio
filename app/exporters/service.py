from __future__ import annotations

import re
from pathlib import Path

from app.models import ReadingPackage

from .delivery import new_directory, register
from .docx_exporter import export_docx, export_workbooks
from .html_exporter import export_html
from .json_exporter import export_json


class ExportService:
    def export_batch(
        self, packages: list[ReadingPackage], output: Path, formats: set[str],
        workbook_size: int, *, job_id: str | None = None,
    ) -> list[Path]:
        if not packages or not formats:
            return []
        if not formats <= {"html", "docx", "json"}:
            raise ValueError("Unsupported export format")
        ids = [package.unit.id for package in packages]
        if len({name.casefold() for name in ids}) != len(ids):
            raise ValueError("Duplicate export unit")
        directory = new_directory(output, "manual" if job_id is None else "job")
        individual = formats if len(packages) == 1 else formats - {"docx"}
        paths = []
        for package in packages:
            if individual:
                paths.extend(self.export_package(package, directory, individual))
        if "docx" in formats and len(packages) > 1:
            paths.extend(self.export_workbooks(packages, directory, workbook_size))
        register(directory, paths, job_id=job_id)
        return paths

    def export_package(
        self,
        package: ReadingPackage,
        directory: str | Path,
        formats: set[str],
    ) -> list[Path]:
        if not re.fullmatch("[A-Za-z0-9_-]+", package.unit.id):
            raise ValueError("Invalid export unit identifier")
        output_dir = Path(directory)
        handlers = {"json": export_json, "html": export_html, "docx": export_docx}
        unknown = formats - handlers.keys()
        if unknown:
            raise ValueError(f"Unsupported export formats: {', '.join(sorted(unknown))}")
        return [
            handlers[format_name](package, output_dir / f"{package.unit.id}.{format_name}")
            for format_name in sorted(formats)
        ]

    def export_workbooks(
        self,
        packages: list[ReadingPackage],
        directory: str | Path,
        size: int,
    ) -> list[Path]:
        return export_workbooks(packages, directory, size=size)
