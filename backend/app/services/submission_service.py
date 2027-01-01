"""What a user can do with their tasks. Every query includes the owner, so others get 404."""

import base64
import binascii
import hashlib
import json
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text

from app.core.errors import AppError
from app.database.repositories import FINAL_STATUSES, close_task, one, rows, to_json
from app.database.session import new_session

NOT_FOUND = AppError("NOT_FOUND", "There is no such task.")


def submit(
    user_id: UUID, body: dict[str, Any], idempotency_key: str, limits: dict[str, int]
) -> dict[str, Any]:
    """Save the task and its job together. Works even while Redis is down."""
    request_hash = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    key = {"user": user_id, "key": idempotency_key}
    with new_session() as s, s.begin():
        # one submission at a time per user, so the checks below cannot race
        one(s, "SELECT 1 FROM users WHERE id = :user FOR UPDATE", user=user_id)
        s.execute(
            text("""
                DELETE FROM idempotency_keys WHERE user_id = :user
                AND created_at < now() - interval '24 hours'
            """),
            key,
        )
        earlier = one(
            s,
            "SELECT request_hash, response_body FROM idempotency_keys "
            "WHERE user_id = :user AND endpoint = 'POST /tasks' AND key = :key",
            **key,
        )
        if earlier:
            if earlier["request_hash"] != request_hash:
                raise AppError("IDEMPOTENCY_CONFLICT", "This key was used for another request.")
            return earlier["response_body"]

        counts = one(
            s,
            """
            SELECT count(*) FILTER (WHERE created_at > now() - interval '1 minute') AS recent,
                   count(*) FILTER (WHERE finished_at IS NULL) AS active
            FROM tasks WHERE user_id = :user
            """,
            user=user_id,
        )
        if counts["recent"] >= limits["submissions_per_minute"]:
            raise AppError("RATE_LIMITED", "Too many tasks in one minute.")
        if counts["active"] >= limits["max_active_tasks"]:
            raise AppError("RATE_LIMITED", "Too many unfinished tasks. Wait or cancel one.")

        task_id = uuid4()
        s.execute(
            text("""
                INSERT INTO tasks (id, user_id, request, review_mode, budget_usd)
                VALUES (:id, :user, :request, :review_mode, :budget_usd)
            """),
            {"id": task_id, "user": user_id, **body},
        )
        s.execute(
            text("INSERT INTO jobs (task_id, kind, job_key) VALUES (:id, 'start', :key)"),
            {"id": task_id, "key": f"start:{task_id}"},
        )
        response = {"id": str(task_id), "status": "QUEUED", "version": 1}
        s.execute(
            text("""
                INSERT INTO idempotency_keys
                    (user_id, endpoint, key, request_hash, response_code, response_body)
                VALUES (:user, 'POST /tasks', :key, :hash, 202, CAST(:response AS jsonb))
            """),
            {**key, "hash": request_hash, "response": to_json(response)},
        )
        return response


def cancel(user_id: UUID, task_id: UUID) -> dict[str, Any]:
    """Cancelling again is fine. A running worker stops at its next lease check."""
    with new_session() as s, s.begin():
        task = one(
            s,
            "SELECT status FROM tasks WHERE id = :id AND user_id = :user FOR UPDATE",
            id=task_id,
            user=user_id,
        )
        if task is None:
            raise NOT_FOUND
        if task["status"] in ("COMPLETED", "FAILED"):
            raise AppError("TASK_FINISHED", f"The task is already {task['status']}.")
        if task["status"] != "CANCELLED":
            s.execute(
                text("""
                    UPDATE jobs SET status = 'cancelled', finished_at = now(),
                        lease_token = NULL, lease_until = NULL
                    WHERE task_id = :id AND status IN ('pending', 'dispatched', 'running')
                """),
                {"id": task_id},
            )
            close_task(s, task_id, "CANCELLED")
        return dict(one(s, "SELECT id, status, version FROM tasks WHERE id = :id", id=task_id))


SUMMARY = "id, request, task_type, status, cost_usd, replay_of_task_id, created_at, finished_at"


def _encode_cursor(row: Any) -> str:
    text_form = f"{row['created_at'].isoformat()}|{row['id']}"
    return base64.urlsafe_b64encode(text_form.encode()).decode()


def _plain(row: Any) -> dict[str, Any]:
    """Exact decimals would be sent as text. The API promises numbers."""
    return {k: float(v) if isinstance(v, Decimal) else v for k, v in row.items()}


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        created_at, task_id = base64.urlsafe_b64decode(cursor).decode().split("|")
        return datetime.fromisoformat(created_at), UUID(task_id)
    except (binascii.Error, UnicodeError, ValueError) as error:
        raise AppError("VALIDATION_ERROR", "The cursor is not valid.") from error


def list_tasks(user_id: UUID, status: str | None, limit: int, cursor: str | None) -> dict[str, Any]:
    conditions, params = ["user_id = :user"], {"user": user_id, "limit": limit + 1}
    if status:
        conditions.append("status = :status")
        params["status"] = status
    if cursor:
        conditions.append("(created_at, id) < (:before, :before_id)")
        params["before"], params["before_id"] = _decode_cursor(cursor)
    with new_session() as s:
        found = rows(
            s,
            f"SELECT {SUMMARY} FROM tasks WHERE {' AND '.join(conditions)} "
            "ORDER BY created_at DESC, id DESC LIMIT :limit",
            **params,
        )
    page = found[:limit]
    return {
        "items": [_plain(r) for r in page],
        "next_cursor": _encode_cursor(page[-1]) if len(found) > limit else None,
    }


def get_task(user_id: UUID, task_id: UUID) -> dict[str, Any]:
    with new_session() as s:
        task = one(
            s,
            f"""
            SELECT {SUMMARY}, version, review_mode, error_code, error_message, total_tokens,
                human_wait_ms, CAST(1000 * extract(epoch FROM
                    COALESCE(finished_at, now()) - COALESCE(started_at, created_at)) AS bigint)
                    AS wall_clock_ms
            FROM tasks WHERE id = :id AND user_id = :user
            """,
            id=task_id,
            user=user_id,
        )
        if task is None:
            raise NOT_FOUND
        plan = one(
            s,
            "SELECT id, version, author, confidence FROM plans "
            "WHERE task_id = :id AND status = 'active'",
            id=task_id,
        )
        steps = plan and rows(
            s,
            """
            SELECT st.step_key, st.description, st.agent, st.depends_on, st.required_inputs,
                st.expected_output, st.complexity, st.status, st.accepted_output,
                COALESCE(r.attempt, 0) AS attempts, r.quality_score
            FROM steps st LEFT JOIN LATERAL (
                SELECT attempt, quality_score FROM step_runs WHERE step_id = st.id
                ORDER BY attempt DESC LIMIT 1) r ON true
            WHERE st.plan_id = :plan ORDER BY st.position
            """,
            plan=plan["id"],
        )
        calls = rows(
            s,
            """
            SELECT agent, model, CAST(sum(input_tokens + output_tokens) AS bigint) AS tokens,
                CASE WHEN count(*) = count(cost_usd) THEN sum(cost_usd) END AS cost_usd
            FROM llm_calls WHERE task_id = :id GROUP BY agent, model ORDER BY agent, model
            """,
            id=task_id,
        )
        tools = one(s, "SELECT count(*) AS n FROM tool_calls WHERE task_id = :id", id=task_id)
    task = _plain(task)
    summary = {k.strip(): task[k.strip()] for k in SUMMARY.split(",")}
    return {
        **summary,
        "version": task["version"],
        "review_mode": task["review_mode"],
        "plan": plan
        and {
            "version": plan["version"],
            "author": plan["author"],
            "confidence": _plain(plan)["confidence"],
            "steps": [_plain(r) for r in steps],
        },
        "usage": {
            "total_tokens": task["total_tokens"],
            "tool_calls": tools["n"],
            "cost_usd": task["cost_usd"],
            "has_unpriced_calls": any(c["cost_usd"] is None for c in calls),
            "wall_clock_ms": task["wall_clock_ms"],
            "human_wait_ms": task["human_wait_ms"],
            "by_agent_model": [_plain(c) for c in calls],
        },
        "pending_approval_id": None,  # approvals arrive in Phase 3
        "error": {"code": task["error_code"], "message": task["error_message"]}
        if task["error_code"]
        else None,
    }


def get_result(user_id: UUID, task_id: UUID) -> dict[str, Any]:
    with new_session() as s:
        task = one(
            s,
            "SELECT status, result, result_details FROM tasks WHERE id = :id AND user_id = :user",
            id=task_id,
            user=user_id,
        )
        if task is None:
            raise NOT_FOUND
        if task["status"] != "COMPLETED":
            done = task["status"] in FINAL_STATUSES
            detail = f"The task is {task['status']}" + ("." if done else ". Try again later.")
            raise AppError("RESULT_NOT_READY", detail)
        files = rows(  # only files from accepted work
            s,
            """
            SELECT a.id, a.name, a.media_type, a.size_bytes
            FROM artifacts a JOIN step_runs r ON r.id = a.step_run_id
            WHERE a.task_id = :id AND r.status = 'succeeded' ORDER BY a.created_at, a.name
            """,
            id=task_id,
        )
    return {
        "task_id": task_id,
        "content": task["result"],
        **task["result_details"],
        "artifacts": [dict(f) for f in files],
    }


def find_artifact(user_id: UUID, artifact_id: UUID) -> dict[str, Any]:
    with new_session() as s:
        found = one(
            s,
            "SELECT a.name, a.storage_key FROM artifacts a JOIN tasks t ON t.id = a.task_id "
            "WHERE a.id = :id AND t.user_id = :user",
            id=artifact_id,
            user=user_id,
        )
    if found is None:
        raise AppError("NOT_FOUND", "There is no such file.")
    return dict(found)
