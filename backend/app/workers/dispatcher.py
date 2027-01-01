"""Wakes workers for waiting jobs and rescues jobs whose worker died.

Start it with:  python -m app.workers.dispatcher
"""

import logging
import time
from uuid import UUID

from app.core.config import load_yaml
from app.services import job_service
from app.workers.celery_app import celery_app

log = logging.getLogger(__name__)


def publish(job_id: UUID) -> None:
    celery_app.send_task("run_job", args=[str(job_id)], retry=False)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    limits = load_yaml("policy.yaml")["jobs"]
    log.info("Dispatcher started. Press Ctrl+C to stop.")
    next_recovery = 0.0
    while True:
        try:
            if time.monotonic() >= next_recovery:
                next_recovery = time.monotonic() + limits["recover_every_s"]
                if count := job_service.recover(limits["redispatch_after_s"], limits["backoff_s"]):
                    log.info("Recovered %d job(s).", count)
            if count := job_service.dispatch(publish):
                log.info("Sent %d job(s) to the workers.", count)
            time.sleep(1)
        except KeyboardInterrupt:
            return
        except Exception as error:  # PostgreSQL or Redis is down: keep trying
            log.error("Not reachable, trying again in 5 s: %s", type(error).__name__)
            time.sleep(5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
