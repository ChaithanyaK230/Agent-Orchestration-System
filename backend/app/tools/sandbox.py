"""Runs agent-written Python in a throwaway container: no network, no secrets, strict limits."""

import json
import subprocess
import threading
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from app.core.errors import ToolError
from app.tools.registry import ToolContext

IMAGE = "aos-sandbox"
RUN_LIMIT_S = 30
START_ALLOWANCE_S = 20
MAX_REPLY = 200_000  # the container's reply is untrusted too, so never read without a limit

LIMITS = [
    *("--network", "none"),
    "--read-only",
    *("--tmpfs", "/work:size=64m,mode=1777"),
    *("--memory", "512m"),
    *("--memory-swap", "512m"),  # the same number means no swap
    *("--cpus", "1"),
    *("--pids-limit", "64"),
    *("--cap-drop", "ALL"),
    *("--security-opt", "no-new-privileges"),
    *("--user", "65534:65534"),
]


class CodeInput(BaseModel):
    code: str = Field(min_length=1, max_length=100_000, description="Python code. Print results")
    file_ids: list[str] = Field(
        [],
        max_length=10,
        description="Ids of files from this task to place in the working folder, for example "
        "['F1']. The code can import or open them by name.",
    )


def sandbox_is_ready() -> bool:
    try:
        found = subprocess.run(
            ["docker", "image", "inspect", IMAGE], capture_output=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return found.returncode == 0


def run_code(
    data: CodeInput, context: ToolContext, *, run_limit_s: float = RUN_LIMIT_S
) -> dict[str, Any]:
    chosen = [context.files.read(file_id) for file_id in data.file_ids]
    request = {
        "code": data.code,
        "files": {f["name"]: f["content"] for f in chosen},
        "timeout_s": run_limit_s,
    }
    name = f"aos-run-{uuid4().hex}"
    process = subprocess.Popen(
        [
            *("docker", "run", "--rm", "--interactive", "--init", "--pull", "never"),
            *("--name", name, "--log-driver", "none", *LIMITS, IMAGE),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )

    def stop() -> None:
        # ending the docker command alone would leave the container running
        subprocess.run(["docker", "kill", name], capture_output=True, timeout=15)
        process.kill()

    timer = threading.Timer(run_limit_s + START_ALLOWANCE_S, stop)
    timer.start()
    try:
        try:
            process.stdin.write(json.dumps(request).encode())
            process.stdin.close()
        except OSError:
            pass  # the container did not start; the missing reply is reported below
        reply = process.stdout.read(MAX_REPLY + 1)
        if len(reply) > MAX_REPLY:
            stop()
        process.wait()
    finally:
        timer.cancel()
        process.stdout.close()
    return _read_reply(reply, run_limit_s)


def _read_reply(reply: bytes, run_limit_s: float) -> dict[str, Any]:
    try:
        result = json.loads(reply)
        outcome = {
            "exit_code": int(result["exit_code"]),
            "output": str(result["output"]),
            "duration_ms": int(result["duration_ms"]),
        }
        notes = {
            f"Stopped after {run_limit_s:g} seconds.": result["timed_out"],
            "Stopped because it printed too much. This is the start of it.": result[
                "output_was_cut"
            ],
        }
    except (ValueError, KeyError, TypeError) as error:
        raise ToolError("SANDBOX_FAILED", "The sandbox did not return a result.") from error
    note = " ".join(text for text, applies in notes.items() if applies)
    if not note and outcome["exit_code"] == -9:
        note = "Stopped by the system, most likely for using more than 512 MB of memory."
    return {**outcome, **({"note": note} if note else {})}


CodeRunner = Callable[[CodeInput, ToolContext], dict[str, Any]]
