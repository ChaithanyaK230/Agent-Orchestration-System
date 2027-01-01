"""Copies what a running task does into tables the API can read.

The checkpoint is what the workflow continues from. These tables are a readable copy, rebuilt
from the state each time, so writing the same progress twice changes nothing.
"""

import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database.repositories import close_task, one, to_json
from app.database.session import new_session
from app.llm.router import LLMCall
from app.orchestration.scheduler import ready_steps
from app.services.job_service import Lease, lock_owned_task, mark_done
from app.tools.registry import ToolRecord

REFUSED = {
    "TOOL_UNKNOWN",
    "TOOL_FORBIDDEN",
    "TOOL_BAD_ARGUMENTS",
    "TOOL_RATE_LIMITED",
    "APPROVAL_REQUIRED",
}
MAX_TOOL_OUTPUT = 32_000

FIND_RUN = """
    (SELECT r.id FROM step_runs r JOIN steps st ON st.id = r.step_id
     JOIN plans p ON p.id = st.plan_id
     WHERE p.task_id = :task_id AND p.status = 'active'
       AND st.step_key = :step_key AND r.attempt = :attempt)
"""


def save_progress(lease: Lease, state: dict[str, Any], max_parallel: int, workspace: Path) -> None:
    with new_session() as s, s.begin():
        lock_owned_task(s, lease)
        _write(s, lease.task_id, state, max_parallel, workspace)


def finish(lease: Lease, state: dict[str, Any], max_parallel: int, workspace: Path) -> str:
    """Save the outcome and close the job in one transaction. Returns the task's final status."""
    with new_session() as s, s.begin():
        lock_owned_task(s, lease)
        _write(s, lease.task_id, state, max_parallel, workspace)
        status = "COMPLETED" if state.get("result") else "FAILED"
        close_task(s, lease.task_id, status, error=state.get("failure"), result=state.get("result"))
        mark_done(s, lease)
        return status


def _write(
    s: Session, task_id: UUID, state: dict[str, Any], max_parallel: int, workspace: Path
) -> None:
    s.execute(
        text("""
            UPDATE tasks SET
                cost_usd = (SELECT COALESCE(sum(cost_usd), 0) FROM llm_calls WHERE task_id = :id),
                total_tokens = (SELECT COALESCE(sum(input_tokens + output_tokens), 0)
                                FROM llm_calls WHERE task_id = :id)
            WHERE id = :id
        """),
        {"id": task_id},
    )
    plan, steps = state.get("plan"), state.get("steps")
    if not plan or not steps:
        return
    s.execute(
        text("UPDATE tasks SET task_type = :type WHERE id = :id"),
        {"id": task_id, "type": plan["task_type"].replace("\x00", "")[:100] or "general"},
    )
    plan_id = one(
        s,
        """
        INSERT INTO plans (task_id, version, author, body, confidence, status)
        VALUES (:task_id, 1, 'supervisor', CAST(:body AS jsonb), :confidence, 'active')
        ON CONFLICT (task_id, version) DO UPDATE SET body = excluded.body
        RETURNING id
        """,
        task_id=task_id,
        body=to_json(plan),
        confidence=state["plan_confidence"],
    )["id"]
    started = [] if state.get("failure") else ready_steps(steps)[:max_parallel]
    for position, spec in enumerate(plan["steps"]):
        key = spec["step_key"]
        _write_step(s, task_id, plan_id, position, steps[key], key in started, workspace)


def _write_step(
    s: Session,
    task_id: UUID,
    plan_id: UUID,
    position: int,
    step: dict[str, Any],
    started: bool,
    workspace: Path,
) -> None:
    spec = step["spec"]
    accepted = step["output"] if step["status"] == "ACCEPTED" else None
    step_id = one(
        s,
        """
        INSERT INTO steps (plan_id, step_key, position, description, agent, depends_on,
            required_inputs, expected_output, complexity, status, accepted_output)
        VALUES (:plan_id, :step_key, :position, :description, :agent, :depends_on,
            :required_inputs, CAST(:expected AS jsonb), :complexity, :status,
            CAST(:accepted AS jsonb))
        ON CONFLICT (plan_id, step_key) DO UPDATE
            SET status = excluded.status, accepted_output = excluded.accepted_output
        RETURNING id
        """,
        plan_id=plan_id,
        step_key=spec["step_key"],
        position=position,
        description=spec["description"].replace("\x00", ""),
        agent=spec["agent"],
        depends_on=spec["depends_on"],
        required_inputs=spec["required_inputs"],
        expected=to_json(spec["expected_output"]),
        complexity=spec["complexity"],
        status="RUNNING" if started else step["status"],
        accepted=to_json(accepted) if accepted else None,
    )["id"]

    runs = dict(step.get("runs", {}))
    if started:
        runs.setdefault(str(step["attempt"]), {"status": "running"})
    for attempt, run in runs.items():
        error = run.get("error") or {}
        review = {k: run[k] for k in ("score", "feedback") if k in run}
        run_id = one(
            s,
            """
            INSERT INTO step_runs (step_id, attempt, status, output, review, quality_score,
                error_code, error_message, finished_at)
            VALUES (:step_id, :attempt, :status, CAST(:output AS jsonb), CAST(:review AS jsonb),
                :score, :code, :message, CASE WHEN :status <> 'running' THEN now() END)
            ON CONFLICT (step_id, attempt) DO UPDATE SET status = excluded.status,
                output = excluded.output, review = excluded.review,
                quality_score = excluded.quality_score, error_code = excluded.error_code,
                error_message = excluded.error_message,
                finished_at = COALESCE(step_runs.finished_at, excluded.finished_at)
            RETURNING id
            """,
            step_id=step_id,
            attempt=int(attempt),
            status=run["status"],
            output=to_json(run["output"]) if run.get("output") else None,
            review=to_json(review) if review else None,
            score=run.get("score"),
            code=error.get("code"),
            message=(error.get("message") or "").replace("\x00", "") or None,
        )["id"]
        for file in (run.get("output") or {}).get("files", []):
            _write_artifact(s, task_id, run_id, file, workspace)


def _write_artifact(
    s: Session, task_id: UUID, run_id: UUID, file: dict[str, Any], workspace: Path
) -> None:
    storage_key = f"{task_id}/{file['file_id']}_{file['name']}"
    if one(s, "SELECT 1 FROM artifacts WHERE storage_key = :key", key=storage_key):
        return
    data = (workspace / storage_key).read_bytes()
    s.execute(
        text("""
            INSERT INTO artifacts (task_id, step_run_id, name, version, media_type, storage_key,
                size_bytes, sha256)
            SELECT :task_id, :run_id, :name, COALESCE(max(version), 0) + 1, 'text/plain',
                :key, :size, :sha256
            FROM artifacts WHERE task_id = :task_id AND name = :name
        """),
        {
            "task_id": task_id,
            "run_id": run_id,
            "name": file["name"],
            "key": storage_key,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        },
    )


def count_llm_calls(task_id: UUID) -> int:
    with new_session() as s:
        return one(s, "SELECT count(*) AS n FROM llm_calls WHERE task_id = :id", id=task_id)["n"]


def record_llm_call(task_id: UUID, provider: str, call: LLMCall) -> None:
    request, response = call.request, call.response
    content = [request.purpose, call.model, request.system, request.prompt]
    free = provider == "fake"
    with new_session() as s, s.begin():
        s.execute(
            text(f"""
                INSERT INTO llm_calls (task_id, step_run_id, agent, purpose, provider, model,
                    prompt_version, request_hash, prompt, response, input_tokens, output_tokens,
                    cost_usd, latency_ms, status, error_message)
                VALUES (:task_id, {FIND_RUN}, :agent, :purpose, :provider, :model,
                    :prompt_version, :request_hash, CAST(:prompt AS jsonb),
                    CAST(:response AS jsonb), :input_tokens, :output_tokens, :cost, :latency,
                    :status, :error)
            """),
            {
                "task_id": task_id,
                "step_key": request.step_key,
                "attempt": request.attempt,
                "agent": request.agent or request.role,
                "purpose": request.purpose,
                "provider": provider,
                "model": call.model,
                "prompt_version": hashlib.sha256(request.system.encode()).hexdigest()[:12],
                "request_hash": hashlib.sha256(json.dumps(content).encode()).hexdigest(),
                "prompt": to_json(
                    {"system": request.system, "prompt": request.prompt}, redact=True
                ),
                "response": to_json(response.data, redact=True) if response else None,
                "input_tokens": response.input_tokens if response else 0,
                "output_tokens": response.output_tokens if response else 0,
                "cost": 0 if free else None,  # a subscription has no price per call
                "latency": call.latency_ms,
                "status": "ok" if response else "error",
                "error": json.loads(to_json(call.error, redact=True)),
            },
        )


def record_tool_call(task_id: UUID, record: ToolRecord) -> None:
    arguments = json.dumps(record.arguments, sort_keys=True, default=str)
    output = to_json(record.output, redact=True) if record.output is not None else None
    if output and len(output) > MAX_TOOL_OUTPUT:
        output = to_json({"truncated": True, "start": output[:MAX_TOOL_OUTPUT]})
    ok = record.status == "succeeded"
    status = "succeeded" if ok else "denied" if record.status in REFUSED else "failed"
    with new_session() as s, s.begin():
        s.execute(
            text(f"""
                INSERT INTO tool_calls (task_id, step_run_id, action_key, tool_name, agent,
                    arguments, arguments_hash, output, status, error_code, error_message,
                    latency_ms)
                VALUES (:task_id, {FIND_RUN}, :action_key, :tool, :agent,
                    CAST(:arguments AS jsonb), :hash, CAST(:output AS jsonb), :status, :code,
                    :message, :latency)
            """),
            {
                "task_id": task_id,
                "step_key": record.step_key,
                "attempt": record.attempt,
                # Every current tool is safe to repeat. Sensitive ones will need a fixed key.
                "action_key": str(uuid4()),
                "tool": record.tool.replace("\x00", ""),
                "agent": record.agent,
                "arguments": to_json(record.arguments, redact=True),
                "hash": hashlib.sha256(arguments.encode()).hexdigest(),
                "output": output,
                "status": status,
                "code": None if ok else record.status,
                "message": json.loads(to_json(record.error, redact=True)),
                "latency": record.latency_ms,
            },
        )
