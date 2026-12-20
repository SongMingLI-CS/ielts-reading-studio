from __future__ import annotations

import errno
import hashlib
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel

from .lease import checked_write


class GateBusy(RuntimeError):
    """A concurrent local writer has not finished yet."""


class ArtifactStore:
    """Writes generation artifacts atomically underneath one output directory."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def write_json(self, relative_path: str | Path, value: object) -> Path:
        path = self._destination(relative_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.parent / f"{path.name}.{uuid4().hex}.tmp"
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                json.dump(self._json_value(value), handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            with checked_write():
                os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()
        return path

    def write_raw_response(self, unit_id: str, stage: str, attempt: int, value: object) -> Path:
        if attempt < 1:
            raise ValueError("attempt must be at least 1")
        return self.write_json(
            Path("raw_responses") / unit_id / f"{stage}-attempt-{attempt}.json",
            value,
        )

    def question_gate(self):
        """Serialize final local check and publication, outside model work."""
        return self._file_gate(".question-index.lock")

    def resource_gate(self, *parts: str):
        """Coordinate independent work on a shared local output volume."""
        raw = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()
        return self._file_gate(f".locks/{hashlib.sha256(raw).hexdigest()}.lock")

    @contextmanager
    def _file_gate(self, name: str, timeout: float = 10):
        path = self._destination(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as handle:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                    if time.monotonic() >= deadline:
                        raise GateBusy("同一任务正在处理，请稍后刷新") from exc
                    time.sleep(0.05)
            # The handle is released on errors or process death, too.
            yield

    def write_package(self, unit_id: str, value: object) -> Path:
        return self.write_json(Path("packages") / f"{unit_id}.json", value)

    def write_stage_payload(self, unit_id: str, stage: str, attempt: int, value: object) -> Path:
        if attempt < 1:
            raise ValueError("attempt must be at least 1")
        return self.write_json(
            Path("stage_payloads") / unit_id / f"{stage}-attempt-{attempt}.json",
            value,
        )

    @staticmethod
    def _json_value(value: object) -> object:
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json")
        return value

    def _destination(self, relative_path: str | Path) -> Path:
        relative = Path(relative_path)
        if relative.is_absolute():
            raise ValueError("artifact paths must be relative")
        root = self.root.resolve()
        candidate = root / relative
        # On Windows a concurrently created parent can change PATH_NOT_FOUND
        # to FILE_NOT_FOUND during realpath(), leaving an extended drive prefix.
        # Resolve the original name once more, never trust or trim the alias.
        for _ in range(2):
            destination = candidate.resolve()
            if destination.is_relative_to(root):
                return destination
        raise ValueError("artifact path must stay within the artifact root")
