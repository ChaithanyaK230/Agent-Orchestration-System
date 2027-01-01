"""Who runs what. The jobs table is the source of truth; Redis only carries wake-up calls.

A worker must hold a job's lease to work on it. The lease is a token with an expiry time that
the worker keeps extending. If the worker dies, the lease runs out and another worker takes over.
"""

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.errors import LeaseLost
from app.core.redaction import clean
from app.database.repositories import FINAL_STATUSES, close_task, lock_task, one, rows
from app.database.session import new_session

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Lease:
    job_id: UUID
    task_id: UUID
    token: UUID

    def check(self) -> None:
        """Raise LeaseLost if the job was cancelled, finished or given to another worker."""
        with new_session() as s:
            if not one(
                s,
                "SELECT 1 FROM jobs "
                "WHERE id = :id AND lease_token = :token AND lease_until > now()",
                id=self.job_id,
                token=self.token,
            ):
                raise LeaseLost(str(self.job_id))


def lock_owned_task(s: Session, lease: Lease) -> dict[str, Any]:
    """Lock the task and prove we still own its job. Returns the job."""
    lock_task(s, lease.task_id)
    job = one(
        s,
        "SELECT * FROM jobs WHERE id = :id AND lease_token = :token",
        id=lease.job_id,
        token=lease.token,
    )
    if job is None:
        raise LeaseLost(str(lease.job_id))
    return dict(job)


def claim(job_id: UUID, lease_s: float) -> Lease | None:
    """Take the job, or return None if it is a duplicate, cancelled or already being worked on."""
    token = uuid4()
    try:
        with new_session() as s, s.begin():
            found = one(s, "SELECT task_id FROM jobs WHERE id = :id", id=job_id)
            task = lock_task(s, found["task_id"]) if found else None
            if task is None or task["status"] in FINAL_STATUSES:
                return None
            job = one(
                s,
                """
                UPDATE jobs SET status = 'running', lease_token = :token, attempts = attempts + 1,
                    lease_until = now() + make_interval(secs => :lease_s)
                WHERE id = :id AND status IN ('pending', 'dispatched') RETURNING id
                """,
                id=job_id,
                token=token,
                lease_s=lease_s,
            )
            if job is None:
                return None
            s.execute(
                text("""
                    UPDATE tasks SET status = 'RUNNING', version = version + 1,
                        started_at = COALESCE(started_at, now())
                    WHERE id = :id AND status <> 'RUNNING'
                """),
                {"id": task["id"]},
            )
            return Lease(job_id, task["id"], token)
    except IntegrityError:  # jobs_one_running_uq: another job of this task is running
        return None


@contextmanager
def heartbeat(lease: Lease, every_s: float, lease_s: float) -> Iterator[None]:
    """Keep extending the lease in the background while the work runs."""
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(every_s):
            try:
                with new_session() as s, s.begin():
                    extended = one(
                        s,
                        """
                        UPDATE jobs SET lease_until = now() + make_interval(secs => :lease_s)
                        WHERE id = :id AND lease_token = :token RETURNING id
                        """,
                        id=lease.job_id,
                        token=lease.token,
                        lease_s=lease_s,
                    )
                if extended is None:
                    return
            except SQLAlchemyError:
                log.exception("Could not extend the lease. Trying again.")

    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def mark_done(s: Session, lease: Lease) -> None:
    s.execute(
        text("""
            UPDATE jobs SET status = 'done', finished_at = now(),
                lease_token = NULL, lease_until = NULL
            WHERE id = :id
        """),
        {"id": lease.job_id},
    )


def _retry_or_fail(s: Session, job: dict[str, Any], error: dict[str, str], backoff_s: float):
    """For a locked task whose job stopped unexpectedly."""
    give_up = job["attempts"] >= job["max_attempts"]
    s.execute(
        text("""
            UPDATE jobs SET status = :status, lease_token = NULL, lease_until = NULL,
                last_error = :error, run_after = now() + make_interval(secs => :wait),
                finished_at = CASE WHEN :give_up THEN now() END
            WHERE id = :id
        """),
        {
            "id": job["id"],
            "status": "failed" if give_up else "pending",
            "give_up": give_up,
            "error": clean(f"{error['code']}: {error['message']}")[:2000],
            "wait": backoff_s * 2 ** (job["attempts"] - 1),
        },
    )
    if give_up:
        close_task(s, job["task_id"], "FAILED", error=error)


def release(lease: Lease, error: dict[str, str], backoff_s: float) -> None:
    """The work crashed but this worker is alive: hand the job back for another try."""
    with new_session() as s, s.begin():
        try:
            job = lock_owned_task(s, lease)
        except LeaseLost:
            return
        _retry_or_fail(s, job, error, backoff_s)


def recover(redispatch_after_s: float, backoff_s: float) -> int:
    """Find jobs whose worker died or whose wake-up call got lost. Returns how many."""
    with new_session() as s, s.begin():
        recovered = len(
            rows(
                s,
                """
                UPDATE jobs SET status = 'pending', dispatched_at = NULL
                WHERE status = 'dispatched'
                  AND dispatched_at < now() - make_interval(secs => :wait) RETURNING id
                """,
                wait=redispatch_after_s,
            )
        )
        expired = rows(
            s, "SELECT id, task_id FROM jobs WHERE status = 'running' AND lease_until < now()"
        )
    for found in expired:
        with new_session() as s, s.begin():
            lock_task(s, found["task_id"])
            job = one(  # look again, now that nothing else can change it
                s,
                "SELECT * FROM jobs WHERE id = :id AND status = 'running' AND lease_until < now()",
                id=found["id"],
            )
            if job:
                message = f"The worker stopped {job['attempts']} times while running this task."
                _retry_or_fail(s, dict(job), {"code": "WORKER_LOST", "message": message}, backoff_s)
                recovered += 1
    return recovered


def dispatch(publish: Callable[[UUID], None]) -> int:
    """Send a wake-up call for each job that is due. Returns how many were sent."""
    with new_session() as s, s.begin():
        due = rows(
            s,
            """
            UPDATE jobs SET status = 'dispatched', dispatched_at = now()
            WHERE id IN (
                SELECT id FROM jobs WHERE status = 'pending' AND run_after <= now()
                ORDER BY run_after LIMIT 50 FOR UPDATE SKIP LOCKED)
            RETURNING id
            """,
        )
    for index, job in enumerate(due):
        try:
            publish(job["id"])
        except Exception:
            with new_session() as s, s.begin():
                s.execute(
                    text("""
                        UPDATE jobs SET status = 'pending', dispatched_at = NULL
                        WHERE id = ANY(:ids) AND status = 'dispatched'
                    """),
                    {"ids": [j["id"] for j in due[index:]]},
                )
            raise
    return len(due)
