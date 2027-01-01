"""Saves the graph's progress in PostgreSQL after every stage, so a restart can continue."""

import os

os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")  # before LangGraph is imported

from collections.abc import Callable, Iterator  # noqa: E402
from contextlib import contextmanager  # noqa: E402
from typing import Any  # noqa: E402

import psycopg  # noqa: E402
from langgraph.checkpoint.postgres import PostgresSaver  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from sqlalchemy import make_url  # noqa: E402

from app.core.config import get_settings  # noqa: E402


class GuardedSaver(PostgresSaver):
    """Checks the lease before each write, so a replaced worker cannot overwrite newer progress."""

    def __init__(self, connection: psycopg.Connection, guard: Callable[[], None]):
        super().__init__(connection)
        self._guard = guard

    def put(self, *args: Any, **kwargs: Any) -> Any:
        self._guard()
        return super().put(*args, **kwargs)

    def put_writes(self, *args: Any, **kwargs: Any) -> None:
        self._guard()
        super().put_writes(*args, **kwargs)


@contextmanager
def open_saver(
    guard: Callable[[], None] = lambda: None, database_url: str | None = None
) -> Iterator[GuardedSaver]:
    url = make_url(database_url or get_settings().database_url).set(drivername="postgresql")
    with psycopg.connect(
        url.render_as_string(hide_password=False),
        autocommit=True,
        row_factory=dict_row,
        options="-c search_path=langgraph",  # LangGraph's tables stay apart from ours
    ) as connection:
        yield GuardedSaver(connection, guard)
