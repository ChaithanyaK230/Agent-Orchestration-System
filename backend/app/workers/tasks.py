"""Runs one job: claim it, run or continue the graph, save the outcome."""

import logging
from pathlib import Path
from typing import Any
from uuid import UUID

from langgraph.errors import GraphRecursionError
from redis import Redis

from app.core.config import get_settings, load_yaml
from app.core.errors import AppError, LeaseLost
from app.database.repositories import one
from app.database.session import new_session
from app.llm.providers import LLMClient
from app.orchestration.checkpoints import open_saver
from app.orchestration.graph import build_graph
from app.services import job_service, progress_service
from app.services.job_service import Lease
from app.services.task_service import build_dependencies, make_client
from app.tools.rate_limit import RedisRateLimiter
from app.workers.celery_app import celery_app

log = logging.getLogger(__name__)


@celery_app.task(name="run_job")
def run_job_task(job_id: str) -> None:
    run_job(UUID(job_id))


def run_job(job_id: UUID, client: LLMClient | None = None) -> None:
    """`client` lets tests supply their own scripted model."""
    policy = load_yaml("policy.yaml")
    limits = policy["jobs"]
    lease = job_service.claim(job_id, limits["lease_s"])
    if lease is None:
        log.info("Job %s needs nothing from this worker.", job_id)
        return
    max_parallel, workspace = policy["steps"]["max_parallel"], get_settings().workspace_dir
    try:
        with job_service.heartbeat(lease, limits["heartbeat_s"], limits["lease_s"]):
            try:
                state = _run_graph(lease, policy, workspace, client)
            except AppError as error:  # could not even start, for example no Claude login
                state = {"failure": error.as_dict()}
            status = progress_service.finish(lease, state, max_parallel, workspace)
        log.info("Task %s: %s", lease.task_id, status)
    except LeaseLost:
        log.warning("Task %s was cancelled or moved to another worker.", lease.task_id)
    except Exception as error:
        log.exception("Task %s crashed.", lease.task_id)
        problem = {"code": "INTERNAL_ERROR", "message": f"{type(error).__name__}: {error}"}
        job_service.release(lease, problem, limits["backoff_s"])


def _check_personal_use() -> None:
    """A personal Claude login must not serve other people."""
    with new_session() as s:
        if one(s, "SELECT count(*) AS n FROM users WHERE is_active")["n"] > 1:
            raise AppError(
                "PERSONAL_USE_ONLY",
                "claude_cli mode uses your own Claude login, so only one active user is allowed.",
            )


def _run_graph(
    lease: Lease, policy: dict[str, Any], workspace: Path, client: LLMClient | None
) -> dict[str, Any]:
    settings, task_id = get_settings(), lease.task_id
    mode, max_parallel = settings.llm_mode, policy["steps"]["max_parallel"]
    if mode == "claude_cli":
        _check_personal_use()
    client = client or make_client(
        mode,
        policy,
        calls_used=progress_service.count_llm_calls(task_id),
        fake_delay_s=settings.fake_delay_s,
    )
    with open_saver(lease.check) as saver, Redis.from_url(settings.redis_url) as redis:
        deps = build_dependencies(
            mode=mode,
            policy=policy,
            client=client,
            folder=workspace / str(task_id),
            wikipedia_contact=settings.wikipedia_contact,
            emit=lambda message: log.info("[%s] %s", str(task_id)[:8], message),
            guard=lease.check,
            on_llm_call=lambda call: progress_service.record_llm_call(task_id, mode, call),
            on_record=lambda record: progress_service.record_tool_call(task_id, record),
            make_limiter=lambda name, limit: RedisRateLimiter(redis, name, limit),
        )
        graph = build_graph(deps, saver)
        config = {
            "configurable": {"thread_id": str(task_id)},
            "recursion_limit": policy["graph"]["recursion_limit"],
        }
        saved = graph.get_state(config)
        state: dict[str, Any] = saved.values
        if state.get("request") is None:
            with new_session() as s:
                task = one(s, "SELECT request FROM tasks WHERE id = :id", id=task_id)
            start = {"task_id": str(task_id), "request": task["request"]}
        elif saved.next:
            log.info("Task %s continues from its last saved stage.", task_id)
            progress_service.save_progress(lease, state, max_parallel, workspace)
            start = None  # tells LangGraph to continue from the checkpoint
        else:
            return state  # the graph had finished, only the outcome was not saved yet
        try:
            # "sync" saves each stage before the next one starts
            for state in graph.stream(start, config, stream_mode="values", durability="sync"):
                progress_service.save_progress(lease, state, max_parallel, workspace)
        except GraphRecursionError:
            log.exception("Task %s went round in circles.", task_id)
            stalled = {"code": "ORCHESTRATION_STALLED", "message": "The workflow did not end."}
            return {**state, "failure": stalled}
        return state
