"""The Claude Code client, tested against a stand-in program. Uses no real allowance."""

import json
import sys
import time
from pathlib import Path

import pytest
from pydantic import BaseModel

from app.core.errors import LLMFatalError, LLMTransientError, OutputInvalidError
from app.llm.providers import ClaudeCliClient, LLMRequest


class Reply(BaseModel):
    text: str


REQUEST = LLMRequest(
    role="specialist",
    purpose="act",
    system="Be kind. ✓",
    prompt='Say "hé" & <b> %PATH%',
    response_model=Reply,
)


@pytest.fixture
def client(monkeypatch, tmp_path):
    log = tmp_path / "calls.log"
    monkeypatch.setenv("STAND_IN_LOG", str(log))

    def make(scenario, max_calls=5, timeout_s=15):
        monkeypatch.setenv("STAND_IN", scenario)
        command = [sys.executable, str(Path(__file__).with_name("stand_in_claude.py"))]
        made = ClaudeCliClient(max_calls, timeout_s, command)
        made.count = lambda: len(log.read_text().splitlines()) if log.exists() else 0
        return made

    return make


def test_success_is_isolated_and_uses_no_paid_settings(client, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-paid")
    response = client("ok").complete(REQUEST, "some-model")
    seen = json.loads(response.data["text"])
    assert seen["prompt"] == REQUEST.prompt and seen["system"] == REQUEST.system
    assert seen["paid_settings"] == [] and seen["files_here"] == []
    args = seen["args"]
    assert args[args.index("--tools") + 1] == ""
    assert {"--safe-mode", "--strict-mcp-config", "--no-session-persistence"} <= set(args)
    assert (response.model, response.input_tokens, response.output_tokens) == ("m", 12, 5)


@pytest.mark.parametrize(
    ("scenario", "code"), [("limit", "USAGE_LIMIT"), ("login", "LOGIN_REQUIRED")]
)
def test_fatal_errors_stop_all_later_calls(client, scenario, code):
    c = client(scenario)
    for _ in range(3):
        with pytest.raises(LLMFatalError) as error:
            c.complete(REQUEST, "m")
        assert error.value.code == code
    assert c.count() == 1


def test_other_problems(client):
    with pytest.raises(LLMTransientError):
        client("garbage").complete(REQUEST, "m")
    with pytest.raises(OutputInvalidError):
        client("no_output").complete(REQUEST, "m")


def test_timeout_ends_the_program(client):
    start = time.monotonic()
    with pytest.raises(LLMTransientError) as error:
        client("slow", timeout_s=1).complete(REQUEST, "m")
    assert error.value.code == "LLM_TIMEOUT" and time.monotonic() - start < 8


def test_call_limit(client):
    c = client("ok", max_calls=1)
    c.complete(REQUEST, "m")
    with pytest.raises(LLMFatalError) as error:
        c.complete(REQUEST, "m")
    assert error.value.code == "CALL_LIMIT_REACHED" and c.count() == 1


def test_login_check(client):
    client("ok").check_login()
    for scenario, code in (("logged_out", "LOGIN_REQUIRED"), ("api_account", "NOT_A_SUBSCRIPTION")):
        with pytest.raises(LLMFatalError) as error:
            client(scenario).check_login()
        assert error.value.code == code
