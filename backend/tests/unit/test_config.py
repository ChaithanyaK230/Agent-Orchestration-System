import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_reads_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@db/x")
    assert Settings(_env_file=None).database_url == "postgresql+psycopg://u:p@db/x"


def test_database_url_is_required(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
