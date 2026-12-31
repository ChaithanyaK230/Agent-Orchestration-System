"""Each test gets its own empty database, so the development data is never touched."""

from pathlib import Path
from uuid import uuid4

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, make_url, text

from app.core.config import get_settings

BACKEND = Path(__file__).parents[2]


@pytest.fixture
def empty_database_url():
    base = make_url(get_settings().database_url)
    name = f"test_{uuid4().hex}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f"CREATE DATABASE {name}"))
    try:
        yield base.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as c:
            c.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()


@pytest.fixture
def alembic_config(empty_database_url):
    config = Config(BACKEND / "alembic.ini")
    config.attributes["database_url"] = empty_database_url
    return config
