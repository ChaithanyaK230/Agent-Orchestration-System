"""Jobs, leases and saved progress against a real database."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.core.errors import LeaseLost
from app.database.repositories import one, rows
from app.database.session import new_session
from app.llm.fake import FakeLLM, demo_script, finish
from app.services import job_service, submission_service
from app.services.user_service import create_user
from app.workers.tasks import run_job

LIMITS = {"submissions_per_minute": 100, "max_active_tasks": 100}


def query(sql, **params):
    with new_session() as s:
        return rows(s, sql, **params)


def change(sql, **params):
    with new_session() as s, s.begin():
        s.execute(text(sql), params)


@pytest.fixture
def submit(app_env):
    user = create_user("me@example.com", "long enough password")

    def go(request="Compare things"):
        body = {"request": request, "review_mode": "none", "budget_usd": 1.0}
        task = submission_service.submit(user["id"], body, uuid4().hex, LIMITS)
        job = query("SELECT id FROM jobs WHERE task_id = :t", t=task["id"])[0]["id"]
        return user["id"], UUID(task["id"]), job

    return go


def test_a_job_runs_once_and_leaves_full_records(submit):
    user, task, job = submit()
    client = FakeLLM()
    run_job(job, client)
    calls = len(client.requests)
    run_job(job, client)  # delivered twice
    assert len(client.requests) == calls

    result = submission_service.get_result(user, task)
    assert result["approved"] and len(result["sources"]) == 2
    attempts = query(
        "SELECT st.step_key, r.attempt, r.status, r.output IS NOT NULL AS kept FROM step_runs r "
        "JOIN steps st ON st.id = r.step_id ORDER BY 1, 2"
    )
    assert [tuple(a.values()) for a in attempts] == [
        ("background", 1, "succeeded", True),
        ("options", 1, "rejected", True),  # the rejected work is still there to inspect
        ("options", 2, "succeeded", True),
        ("summary", 1, "succeeded", True),
    ]
    saved = query("SELECT count(*) AS n, count(step_run_id) AS linked FROM llm_calls")[0]
    acts = sum(r.purpose in ("act", "review") for r in client.requests)
    assert (saved["n"], saved["linked"]) == (calls, acts)
    assert query("SELECT count(step_run_id) AS n FROM tool_calls")[0]["n"] == 3


def test_only_one_worker_can_claim(submit):
    _, _, job = submit()
    assert job_service.claim(job, 60)
    assert job_service.claim(job, 60) is None


def test_replaced_worker_can_no_longer_write(submit):
    _, task, job = submit()
    old = job_service.claim(job, 60)
    change("UPDATE jobs SET lease_until = now() - interval '1 second'")
    with pytest.raises(LeaseLost):
        old.check()
    assert job_service.recover(120, 0) == 1
    new = job_service.claim(job, 60)
    new.check()
    with new_session() as s, pytest.raises(LeaseLost):
        job_service.lock_owned_task(s, old)
    job_service.release(old, {"code": "X", "message": "late"}, 0)  # ignored
    new.check()


def test_three_lost_workers_fail_the_task(submit):
    _, task, job = submit()
    for _ in range(3):
        assert job_service.claim(job, 60)
        change("UPDATE jobs SET lease_until = now() - interval '1 second'")
        job_service.recover(120, 0)
    found = query("SELECT status, error_code FROM tasks")[0]
    assert tuple(found.values()) == ("FAILED", "WORKER_LOST")


def test_crash_then_continue_repeats_no_finished_step(submit):
    user, task, job = submit()
    script = demo_script()

    def crash(_request):
        raise RuntimeError("bug")

    broken = FakeLLM({**script, ("act", "summary", 1, 0): crash})
    run_job(job, broken)
    saved = query("SELECT status, last_error FROM jobs")[0]
    assert saved["status"] == "pending" and "RuntimeError" in saved["last_error"]

    fixed = FakeLLM(script)
    run_job(job, fixed)
    asked = [(r.purpose, r.step_key) for r in fixed.requests]
    assert asked == [
        ("act", "summary"),
        ("review", "summary"),
        ("synthesize", ""),
        ("final_review", ""),
    ]
    assert submission_service.get_task(user, task)["status"] == "COMPLETED"


def test_cancel_stops_a_running_worker(submit):
    user, task, job = submit()
    script = demo_script()

    def cancel_now(_request):
        submission_service.cancel(user, task)
        return finish("Too late.")

    client = FakeLLM({**script, ("act", "summary", 1, 0): cancel_now})
    run_job(job, client)
    assert client.requests[-1].purpose == "act"  # nothing after the cancelled call
    detail = submission_service.get_task(user, task)
    assert detail["status"] == "CANCELLED"
    assert {s["status"] for s in detail["plan"]["steps"]} == {"ACCEPTED", "CANCELLED"}
    assert submission_service.cancel(user, task)["version"] == detail["version"]


def test_task_failure_explains_itself(submit):
    user, task, job = submit()
    bad = finish("Invented [options-S9].", ["options-S9"])
    run_job(job, FakeLLM({**demo_script(), ("act", "options", 2, 1): bad}))
    detail = submission_service.get_task(user, task)
    assert detail["status"] == "FAILED" and detail["error"]["code"] == "NEEDS_HUMAN"
    assert {s["step_key"]: s["status"] for s in detail["plan"]["steps"]} == {
        "background": "ACCEPTED",
        "options": "FAILED",
        "summary": "CANCELLED",
    }


def test_files_survive_a_restart_and_secrets_are_not_recorded(submit, app_env, tmp_path):
    user, task, job = submit()
    script = demo_script()
    secret = app_env["JWT_SECRET"]
    write = {
        "action": "use_tool",
        "tool": "file_write",
        "arguments": {"name": "a.md", "content": f"key {secret} \x00 end"},
    }
    script["act", "summary", 1, 0] = write
    script["act", "summary", 1, 1] = finish("Saved.")

    def crash(_request):
        raise RuntimeError("bug")

    run_job(job, FakeLLM({**script, ("synthesize", "", 1, 0): crash}))
    run_job(job, FakeLLM(script))
    files = submission_service.get_result(user, task)["artifacts"]
    assert [f["name"] for f in files] == ["a.md"]
    path = submission_service.find_artifact(user, files[0]["id"])["storage_key"]
    assert "end" in (tmp_path / path).read_text()
    call = query("SELECT arguments::text AS a FROM tool_calls WHERE tool_name = 'file_write'")[0]
    assert secret not in call["a"] and "[REDACTED]" in call["a"]
    assert not any(secret in r["p"] for r in query("SELECT prompt::text AS p FROM llm_calls"))


def test_jobs_wait_when_redis_is_down(submit):
    submit()

    def broken(_job_id):
        raise ConnectionError

    with pytest.raises(ConnectionError):
        job_service.dispatch(broken)
    sent = []
    assert job_service.dispatch(sent.append) == 1 and len(sent) == 1
    assert job_service.dispatch(sent.append) == 0
    change("UPDATE jobs SET dispatched_at = now() - interval '5 minutes'")  # message got lost
    assert job_service.recover(120, 0) == 1
    assert job_service.dispatch(sent.append) == 1


def test_personal_claude_login_serves_one_user_only(submit, monkeypatch):
    user, task, job = submit()
    create_user("other@example.com", "long enough password")
    monkeypatch.setenv("LLM_MODE", "claude_cli")
    from app.core.config import get_settings

    get_settings.cache_clear()
    run_job(job)
    with new_session() as s:
        assert one(s, "SELECT error_code FROM tasks")["error_code"] == "PERSONAL_USE_ONLY"
