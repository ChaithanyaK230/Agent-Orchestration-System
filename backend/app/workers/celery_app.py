"""Celery settings. Celery only delivers job ids; the jobs table decides who runs them.

Start a worker:  python -m celery -A app.workers.celery_app worker
"""

from celery import Celery

from app.core.config import get_settings

celery_app = Celery("aos", broker=get_settings().redis_url, include=["app.workers.tasks"])
celery_app.conf.update(
    task_default_queue="aos-jobs",
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_ignore_result=True,
    worker_pool="threads",  # Celery's default pool does not work on Windows
    worker_concurrency=2,  # tasks at once
    worker_loglevel="INFO",
    broker_connection_retry_on_startup=True,
    broker_transport_options={"socket_connect_timeout": 5, "socket_timeout": 30},
)
