"""Each test gets its own empty database, so the development data is never touched."""

from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.config import Config
from redis import Redis
from sqlalchemy import create_engine, make_url, text

from app.core import redaction
from app.core.config import get_settings
from app.database import session
from app.database.setup import prepare_database

BACKEND = Path(__file__).parents[2]


@contextmanager
def temporary_database(template="template1"):
    base = make_url(get_settings().database_url)
    name = f"test_{uuid4().hex}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"CREATE DATABASE {name} TEMPLATE {template}"))
    try:
        yield base.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as c:
            c.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()


@pytest.fixture
def empty_database_url():
    with temporary_database() as url:
        yield url


@pytest.fixture(scope="session")
def prepared_database():
    """Migrated once. Each test then gets a quick copy of it."""
    with temporary_database() as url:
        prepare_database(url)
        yield make_url(url).database


@pytest.fixture
def database_url(prepared_database):
    with temporary_database(prepared_database) as url:
        yield url


@pytest.fixture
def alembic_config(empty_database_url):
    config = Config(BACKEND / "alembic.ini")
    config.attributes["database_url"] = empty_database_url
    return config


@pytest.fixture
def app_env(database_url, monkeypatch, tmp_path):
    """The app's own code, pointed at a fresh database, fake answers and a temporary folder."""
    redis_db_1 = get_settings().redis_url.rsplit("/", 1)[0] + "/1"
    env = {
        "DATABASE_URL": database_url,
        "REDIS_URL": redis_db_1,
        "LLM_MODE": "fake",
        "WORKSPACE_DIR": str(tmp_path),
        "JWT_SECRET": "only-used-in-tests-" + uuid4().hex,
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    caches = (
        get_settings,
        session.get_engine,
        session._session_factory,
        redaction._known_secrets,
    )
    for cached in caches:
        cached.cache_clear()
    with Redis.from_url(redis_db_1) as redis:
        redis.delete(*(redis.keys("rate:*") or ["rate:none"]))
    yield env
    session.get_engine().dispose()
    monkeypatch.undo()
    for cached in caches:
        cached.cache_clear()
