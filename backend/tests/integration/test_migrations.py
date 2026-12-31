import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


def table_names(url: str) -> set[str]:
    engine = create_engine(url)
    try:
        return set(inspect(engine).get_table_names()) - {"alembic_version"}
    finally:
        engine.dispose()


def test_upgrade_downgrade_upgrade(alembic_config, empty_database_url):
    command.upgrade(alembic_config, "head")
    tables = table_names(empty_database_url)
    assert len(tables) == 18
    assert {"users", "tasks", "approvals", "jobs", "memories"} <= tables

    command.downgrade(alembic_config, "base")
    assert table_names(empty_database_url) == set()

    command.upgrade(alembic_config, "head")
    assert table_names(empty_database_url) == tables


def test_only_one_running_job_per_task(alembic_config, empty_database_url):
    command.upgrade(alembic_config, "head")
    engine = create_engine(empty_database_url)
    insert_job = text(
        "INSERT INTO jobs (task_id, kind, job_key, status, lease_token, lease_until) "
        "VALUES (:task, 'start', :key, 'running', gen_random_uuid(), now())"
    )
    try:
        with engine.begin() as c:
            user = c.scalar(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('a@example.com', 'x') RETURNING id"
                )
            )
            task = c.scalar(
                text("INSERT INTO tasks (user_id, request) VALUES (:u, 'hello') RETURNING id"),
                {"u": user},
            )
            c.execute(insert_job, {"task": task, "key": "one"})
        with pytest.raises(IntegrityError, match="jobs_one_running_uq"), engine.begin() as c:
            c.execute(insert_job, {"task": task, "key": "two"})
    finally:
        engine.dispose()
