"""Submit, follow and cancel tasks. The work itself happens in the worker."""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Query, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.deps import CurrentUser
from app.core.config import get_settings, load_yaml
from app.core.errors import AppError
from app.services import submission_service as service

router = APIRouter(tags=["tasks"])
TaskStatus = Literal[
    "QUEUED", "RUNNING", "WAITING_FOR_APPROVAL", "COMPLETED", "FAILED", "CANCELLED"
]


class CreateTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: str = Field(max_length=10_000, examples=["Compare three vector databases"])
    review_mode: Literal["none"] = Field("none", description="Other modes arrive in Phase 3")
    budget_usd: float = Field(1.0, ge=0.0001, le=20, description="Saved, but not enforced yet")

    @field_validator("request")
    @classmethod
    def has_text(cls, value: str) -> str:
        value = value.replace("\x00", "").strip()
        if not value:
            raise ValueError("Write what you want done.")
        return value


@router.post("/tasks", status_code=202)
def create_task(
    body: CreateTask,
    user: CurrentUser,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=200)],
) -> dict[str, Any]:
    limits = load_yaml("policy.yaml")["api"]
    accepted = service.submit(user["id"], body.model_dump(), idempotency_key, limits)
    response.headers["Location"] = f"/api/v1/tasks/{accepted['id']}"
    return accepted


@router.get("/tasks")
def list_tasks(
    user: CurrentUser,
    status: TaskStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> dict[str, Any]:
    return service.list_tasks(user["id"], status, limit, cursor)


@router.get("/tasks/{task_id}")
def get_task(task_id: UUID, user: CurrentUser) -> dict[str, Any]:
    return service.get_task(user["id"], task_id)


@router.get("/tasks/{task_id}/result")
def get_task_result(task_id: UUID, user: CurrentUser) -> dict[str, Any]:
    return service.get_result(user["id"], task_id)


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: UUID, user: CurrentUser) -> dict[str, Any]:
    return service.cancel(user["id"], task_id)


@router.get("/artifacts/{artifact_id}", response_class=FileResponse)
def download_artifact(artifact_id: UUID, user: CurrentUser) -> FileResponse:
    found = service.find_artifact(user["id"], artifact_id)
    path = get_settings().workspace_dir / found["storage_key"]
    if not path.is_file():
        raise AppError("NOT_FOUND", "The file is no longer on disk.")
    return FileResponse(  # always a download, never shown as a page
        path,
        filename=found["name"],
        media_type="application/octet-stream",
        headers={"X-Content-Type-Options": "nosniff"},
    )
