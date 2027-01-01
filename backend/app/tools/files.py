"""Files for one task. Agents use ids, never paths, and existing files are never overwritten."""

import os
import re
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from app.core.errors import ToolError

STORED_NAME = re.compile(r"(F\d+)_(.+)")
SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_ .-]{0,79}")
MAX_BYTES = 200_000


class FileStore:
    def __init__(self, folder: Path):
        self._folder = folder
        self._files: dict[str, tuple[str, Path]] = {}
        self._lock = threading.Lock()
        # a restarted worker must see the files saved before the restart
        for path in folder.iterdir() if folder.exists() else ():
            if match := STORED_NAME.fullmatch(path.name):
                self._files[match[1]] = (match[2], path)

    def write(self, name: str, content: str) -> dict[str, Any]:
        if not SAFE_NAME.fullmatch(name):
            raise ToolError("BAD_FILE_NAME", "Use a plain file name such as report.md, no folders.")
        data = content.encode("utf-8")
        if len(data) > MAX_BYTES:
            raise ToolError("FILE_TOO_LARGE", f"Files may be at most {MAX_BYTES} bytes.")
        with self._lock:
            file_id = f"F{max((int(i[1:]) for i in self._files), default=0) + 1}"
            path = self._folder / f"{file_id}_{name}"
            self._folder.mkdir(parents=True, exist_ok=True)
            part = self._folder / f"{uuid4().hex}.part"
            part.write_bytes(data)
            try:
                os.link(part, path)  # appears complete or not at all, and never overwrites
            finally:
                part.unlink()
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
