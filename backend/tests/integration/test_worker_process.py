"""Real processes: kill a worker in the middle of a task and start another one."""

import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

from redis import Redis
from sqlalchemy import text

from app.database.repositories import rows
from app.database.session import new_session
from app.services import submission_service
from app.services.user_service import create_user

BACKEND = Path(__file__).parents[2]


@contextmanager
def process(log: Path, *arguments: str, **env: str):
    with log.open("ab") as output:
        running = subprocess.Popen(
            [sys.executable, "-m", *arguments],
            cwd=BACKEND,
            env={**os.environ, **env},
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        try:
            yield running
        finally:
            running.kill()
            running.wait(timeout=10)


def query(sql):
    with new_session() as s:
        return rows(s, sql)


def wait_for(sql, log, seconds=40):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if found := query(sql):
            return found
        time.sleep(0.1)
    raise AssertionError(f"Timed out: {sql}\n{log.read_text(errors='replace')[-5000:]}")


def test_killing_the_worker_does_not_lose_the_task(app_env, tmp_path):
    with Redis.from_url(app_env["REDIS_URL"]) as redis:
        redis.delete("aos-jobs", "unacked", "unacked_index")
    user = create_user("me@example.com", "long enough password")["id"]
    body = {"request": "Compare things", "review_mode": "none", "budget_usd": 1.0}
    limits = {"submissions_per_minute": 10, "max_active_tasks": 5}
    task = submission_service.submit(user, body, uuid4().hex, limits)
    log = tmp_path / "processes.log"
    worker = ("celery", "-A", "app.workers.celery_app", "worker")
    summary_started = (
        "SELECT 1 FROM step_runs r JOIN steps s ON s.id = r.step_id WHERE s.step_key = 'summary'"
    )
    with process(log, "app.workers.dispatcher"):
        with process(log, *worker, FAKE_DELAY_S="0.6") as first:
            wait_for(summary_started, log)
            first.kill()  # no chance to clean up
            first.wait(timeout=10)
        assert query("SELECT status FROM jobs")[0]["status"] == "running"
        before = query("SELECT purpose, agent, step_run_id FROM llm_calls WHERE purpose = 'act'")
        # do not wait 90 seconds for the dead worker's lease to run out
        with new_session() as s, s.begin():
            s.execute(text("UPDATE jobs SET lease_until = now() - interval '1 second'"))
            s.execute(text("UPDATE jobs SET max_attempts = 2"))
        from app.services.job_service import recover

        recover(120, 0)
        with process(log, *worker):
            wait_for("SELECT 1 FROM tasks WHERE status = 'COMPLETED'", log)

    assert submission_service.get_result(user, UUID(task["id"]))["approved"]
    acts = query("SELECT purpose, agent, step_run_id FROM llm_calls WHERE purpose = 'act'")
    researcher = [c for c in acts if c["agent"] == "researcher"]
    # the finished research steps were not run a second time
    assert len(researcher) == len([c for c in before if c["agent"] == "researcher"]) == 6
