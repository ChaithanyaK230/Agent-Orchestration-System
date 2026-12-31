"""Files for one task. Agents use ids, never paths, and existing files are never overwritten."""

import re
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.core.errors import ToolError

SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_ .-]{0,79}")
MAX_BYTES = 200_000


class FileStore:
    def __init__(self, folder: Path):
        self._folder = folder
        self._files: dict[str, tuple[str, Path]] = {}
        self._lock = threading.Lock()

    def write(self, name: str, content: str) -> dict[str, Any]:
        if not SAFE_NAME.fullmatch(name):
            raise ToolError("BAD_FILE_NAME", "Use a plain file name such as report.md, no folders.")
        data = content.encode("utf-8")
        if len(data) > MAX_BYTES:
            raise ToolError("FILE_TOO_LARGE", f"Files may be at most {MAX_BYTES} bytes.")
        with self._lock:
            file_id = f"F{len(self._files) + 1}"
            path = self._folder / f"{file_id}_{name}"
            self._folder.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as file:  # "x" refuses to overwrite
                file.write(data)
            self._files[file_id] = (name, path)
        return {"file_id": file_id, "name": name, "size_bytes": len(data)}

    def read(self, file_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._files.get(file_id)
        if entry is None:
            raise ToolError("FILE_NOT_FOUND", f"This task has no file with id '{file_id}'.")
        name, path = entry
        return {"file_id": file_id, "name": name, "content": path.read_text(encoding="utf-8")}

    def paths(self) -> dict[str, Path]:
        with self._lock:
            return {file_id: path for file_id, (_, path) in self._files.items()}


class FileWriteInput(BaseModel):
    name: str = Field(description="Plain file name, for example report.md")
    content: str


class FileReadInput(BaseModel):
    file_id: str = Field(description="Id of a file made in this task, for example F1")
