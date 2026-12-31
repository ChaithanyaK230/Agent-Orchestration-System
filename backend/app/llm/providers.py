"""The interface every model provider implements, and the Claude Code subscription provider."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from app.core.errors import LLMFatalError, LLMTransientError, OutputInvalidError


@dataclass(frozen=True)
class LLMRequest:
    role: str  # supervisor, specialist or reviewer
    purpose: str  # plan, act, review, synthesize or final_review
    system: str
    prompt: str
    response_model: type[BaseModel]
    step_key: str = ""
    attempt: int = 1
    turn: int = 0
    complexity: str = "medium"


@dataclass(frozen=True)
class RawResponse:
    data: dict[str, Any]
    model: str
    input_tokens: int = 0
    output_tokens: int = 0


class LLMClient(Protocol):
    def complete(self, request: LLMRequest, model: str) -> RawResponse: ...


LOGIN_PATTERN = re.compile(
    r"not logged in|please run /login|authentication|oauth token|invalid api key", re.I
)
LIMIT_PATTERN = re.compile(r"(usage|session|weekly|rate|opus|sonnet) limit|hit your.*limit", re.I)


def find_claude() -> list[str]:
    """Find the real program. The npm .cmd wrapper would let cmd.exe mangle JSON arguments."""
    found = shutil.which("claude")
    if not found:
        raise LLMFatalError("CLAUDE_NOT_FOUND", "Claude Code is not installed or not on PATH.")
    path = Path(found)
    if os.name == "nt" and path.suffix.lower() != ".exe":
        path = path.parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
        if not path.exists():
            raise LLMFatalError("CLAUDE_NOT_FOUND", f"Found {found}, but not claude.exe behind it.")
    return [str(path)]


def subscription_env() -> dict[str, str]:
    """Remove settings that would send requests to a paid API account instead."""
    blocked = ("ANTHROPIC_", "CLAUDE_CODE_USE_")
    return {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(blocked) and k.upper() != "CLAUDECODE"
    }


class ClaudeCliClient:
    """Personal use only: runs the installed `claude` program with your own login.

    Claude's built-in tools are switched off. It can only return JSON, and our own
    tool registry decides what actually happens. The login token is never read here.
    """

    def __init__(self, max_calls: int, timeout_s: float, command: list[str] | None = None):
        self._command = command or find_claude()
        self._max_calls = max_calls
        self._timeout_s = timeout_s
        self._calls = 0
        self._fatal: LLMFatalError | None = None
        self._lock = threading.Lock()  # one call at a time

    def check_login(self) -> None:
        """Confirm a claude.ai login before starting. Uses no allowance."""
        try:
            done = subprocess.run(
                [*self._command, "auth", "status"],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                env=subscription_env(),
                stdin=subprocess.DEVNULL,
            )
            status = json.loads(done.stdout)
        except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as error:
            raise LLMFatalError(
                "LOGIN_REQUIRED", "Could not read the Claude Code login status."
            ) from error
        if not status.get("loggedIn"):
            raise LLMFatalError("LOGIN_REQUIRED", "Run `claude` and log in with /login first.")
        if status.get("authMethod") not in ("claude.ai", "oauth_token"):
            raise LLMFatalError(
                "NOT_A_SUBSCRIPTION",
                f"Claude Code is using '{status.get('authMethod')}', which may bill an API "
                "account. Log in with your Claude subscription instead.",
            )

    def complete(self, request: LLMRequest, model: str) -> RawResponse:
        with self._lock:
            if self._fatal:
                raise self._fatal
            try:
                if self._calls >= self._max_calls:
                    raise LLMFatalError(
                        "CALL_LIMIT_REACHED",
                        f"This task used its limit of {self._max_calls} model calls.",
                    )
                self._calls += 1
                return self._run(request, model)
            except LLMFatalError as error:
                self._fatal = error  # stop parallel agents from trying as well
                raise

    def _run(self, request: LLMRequest, model: str) -> RawResponse:
        with tempfile.TemporaryDirectory(prefix="aos-claude-") as folder:
            system_file = Path(folder) / "system.md"
            system_file.write_text(request.system, encoding="utf-8")
            work = Path(folder) / "empty"
            work.mkdir()
            command = [
                *self._command,
                "-p",
                *("--output-format", "json"),
                *("--json-schema", json.dumps(request.response_model.model_json_schema())),
                *("--model", model),
                *("--system-prompt-file", str(system_file)),
                *("--tools", ""),
                "--safe-mode",
                "--strict-mcp-config",
                "--no-session-persistence",
            ]
            try:
                done = subprocess.run(
                    command,
                    input=request.prompt,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self._timeout_s,  # run() ends the process on timeout
                    env=subscription_env(),
                    cwd=work,
                )
            except subprocess.TimeoutExpired as error:
                raise LLMTransientError(
                    "LLM_TIMEOUT", f"No answer within {self._timeout_s:g} seconds."
                ) from error
            except OSError as error:
                raise LLMFatalError(
                    "CLAUDE_NOT_FOUND", f"Could not start Claude: {error}"
                ) from error
        return self._parse(done, model)

    @staticmethod
    def _parse(done: subprocess.CompletedProcess[str], model: str) -> RawResponse:
        try:
            body = json.loads(done.stdout)
        except json.JSONDecodeError:
            body = None
        if not isinstance(body, dict):
            body = {"is_error": True, "result": (done.stderr or done.stdout).strip()}

        if done.returncode != 0 or body.get("is_error"):
            text = str(body.get("result") or done.stderr or "Unknown error")[:500]
            status = body.get("api_error_status")
            if status == 429 or LIMIT_PATTERN.search(text):
                raise LLMFatalError("USAGE_LIMIT", f"Your Claude limit was reached: {text}")
            if status in (401, 403) or LOGIN_PATTERN.search(text):
                raise LLMFatalError("LOGIN_REQUIRED", f"Claude login problem: {text}")
            raise LLMTransientError("LLM_ERROR", text)

        data = body.get("structured_output")
        if not isinstance(data, dict):
            raise OutputInvalidError("OUTPUT_INVALID", "Claude did not return structured output.")
        usage = body.get("usage") or {}
        return RawResponse(
            data=data,
            model=next(iter(body.get("modelUsage") or {}), model),
            input_tokens=usage.get("input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
        )


def timed(client: LLMClient, request: LLMRequest, model: str) -> tuple[RawResponse, int]:
    start = time.perf_counter()
    response = client.complete(request, model)
    return response, round((time.perf_counter() - start) * 1000)
