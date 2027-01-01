"""SQL shared by several services. Functions take an open session; the caller owns the commit."""

import json
from typing import Any
from uuid import UUID

from sqlalchemy import RowMapping, text
from sqlalchemy.orm import Session

from app.core.redaction import clean

FINAL_STATUSES = ("COMPLETED", "FAILED", "CANCELLED")


def to_json(value: Any, *, redact: bool = False) -> str:
    return json.dumps(clean(value, redact=redact), ensure_ascii=False, default=str)


def one(s: Session, sql: str, **params: Any) -> RowMapping | None:
    return s.execute(text(sql), params).mappings().first()


def rows(s: Session, sql: str, **params: Any) -> list[RowMapping]:
    return list(s.execute(text(sql), params).mappings())


def lock_task(s: Session, task_id: UUID) -> RowMapping | None:
    """Every change to a task or its job takes this lock first, so changes happen in turn."""
    return one(s, "SELECT * FROM tasks WHERE id = :id FOR UPDATE", id=task_id)


def close_task(
    s: Session,
    task_id: UUID,
    status: str,
    *,
    error: dict[str, str] | None = None,
    result: dict[str, Any] | None = None,
) -> None:
    """Give a locked task its final status and close anything still open under it."""
    error = clean(error or {})
    result = clean(result, redact=False) if result else None
    details = {k: v for k, v in result.items() if k != "content"} if result else None
    s.execute(
        text("""
            UPDATE tasks SET status = :status, version = version + 1, finished_at = now(),
                result = :result, result_details = CAST(:details AS jsonb),
                error_code = :code, error_message = :message
            WHERE id = :id
        """),
        {
            "id": task_id,
            "status": status,
            "result": result["content"] if result else None,
            "details": to_json(details) if details else None,
            "code": error.get("code"),
            "message": error.get("message"),
        },
    )
    s.execute(
        text("""
            UPDATE step_runs SET status = 'cancelled', finished_at = now()
            WHERE status = 'running' AND step_id IN (
                SELECT st.id FROM steps st JOIN plans p ON p.id = st.plan_id WHERE p.task_id = :id)
        """),
        {"id": task_id},
    )
    s.execute(
        text("""
            UPDATE steps SET status = CASE status WHEN 'NEEDS_HUMAN' THEN 'FAILED'
                                                  ELSE 'CANCELLED' END
            WHERE status NOT IN ('ACCEPTED', 'FAILED', 'CANCELLED')
              AND plan_id IN (SELECT id FROM plans WHERE task_id = :id)
        """),
        {"id": task_id},
    )
