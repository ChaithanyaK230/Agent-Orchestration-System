import time

import httpx
import pytest
from pydantic import BaseModel

from app.core.errors import ToolError
from app.tools import web_search
from app.tools.files import FileStore
from app.tools.registry import RateLimiter, ToolContext, ToolRegistry, ToolSpec


class Args(BaseModel):
    n: int


@pytest.fixture
def calls():
    return []


@pytest.fixture
def context(tmp_path):
    return ToolContext(agent="writer", step_key="s", files=FileStore(tmp_path / "task"))


def make(calls, **options):
    def handler(data, _context):
        calls.append(data.n)
        return {"n": data.n}

    settings = {"agents": frozenset({"writer"}), "handler": handler, **options}
    return ToolRegistry([ToolSpec(name="t", description="", input_model=Args, **settings)])


@pytest.mark.parametrize(
    ("options", "name", "arguments", "code"),
    [
        ({}, "other", {"n": 1}, "TOOL_UNKNOWN"),
        ({"agents": frozenset({"coder"})}, "t", {"n": 1}, "TOOL_FORBIDDEN"),
        ({}, "t", {"n": "x"}, "TOOL_BAD_ARGUMENTS"),
        ({"sensitive": True}, "t", {"n": 1}, "APPROVAL_REQUIRED"),
        ({"rate_limit_per_minute": 0}, "t", {"n": 1}, "TOOL_RATE_LIMITED"),
    ],
)
def test_refused_calls_never_reach_the_handler(calls, context, options, name, arguments, code):
    registry = make(calls, **options)
    with pytest.raises(ToolError) as error:
        registry.invoke(name, arguments, context)
    assert error.value.code == code
    assert calls == []
    assert registry.records[0].status == code


def test_allowed_call_runs_and_is_recorded(calls, context):
    registry = make(calls)
    assert registry.invoke("t", {"n": 3}, context)[1] == {"n": 3}
    assert calls == [3] and registry.records[0].status == "succeeded"


def test_slow_and_broken_tools_become_tool_errors(calls, context):
    slow = make(calls, handler=lambda d, c: time.sleep(0.3), timeout_s=0.02)
    broken = make(calls, handler=lambda d, c: 1 / 0)
    for registry, code in ((slow, "TOOL_TIMEOUT"), (broken, "TOOL_FAILED")):
        with pytest.raises(ToolError) as error:
            registry.invoke("t", {"n": 1}, context)
        assert error.value.code == code


def test_rate_limit_frees_up_after_a_minute():
    now = [0.0]
    limiter = RateLimiter(2, clock=lambda: now[0])
    assert [limiter.allow() for _ in range(3)] == [True, True, False]
    now[0] = 60
    assert limiter.allow()


@pytest.mark.parametrize(
    "name", ["../x.md", "a/b.md", "a\\b.md", "C:x.md", "", ".env", "x.md:stream", "a\n.md"]
)
def test_unsafe_file_names_are_refused(tmp_path, name):
    store = FileStore(tmp_path / "task")
    with pytest.raises(ToolError):
        store.write(name, "x")
    assert list(tmp_path.iterdir()) == []


def test_files_are_read_by_id_and_never_overwritten(tmp_path):
    store = FileStore(tmp_path / "task")
    first, second = store.write("a.md", "one"), store.write("a.md", "two")
    assert store.read(first["file_id"])["content"] == "one"
    assert store.read(second["file_id"])["content"] == "two"
    with pytest.raises(ToolError):
        store.read("../../.env")


def test_wikipedia_results_are_ordered(monkeypatch):
    pages = [
        {"title": "B", "index": 2, "fullurl": "u2", "extract": "b"},
        {"title": "A", "index": 1, "fullurl": "u1", "extract": "a"},
    ]
    reply = httpx.Response(
        200, json={"query": {"pages": pages}}, request=httpx.Request("GET", "http://x")
    )
    sent = {}
    monkeypatch.setattr(web_search.httpx, "get", lambda *a, **k: sent.update(k) or reply)
    monkeypatch.setattr(web_search, "SECONDS_BETWEEN_REQUESTS", 0)
    search = web_search.make_wikipedia_search("https://example.org/me")
    found = search(web_search.SearchInput(query="ab"), None)
    assert "(https://example.org/me)" in sent["headers"]["User-Agent"]
    assert [r["title"] for r in found["results"]] == ["A", "B"]
