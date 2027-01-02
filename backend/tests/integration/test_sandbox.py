"""The real sandbox, with code that misbehaves on purpose. Needs Docker."""

import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.core.config import REPO_ROOT
from app.core.errors import ToolError
from app.tools.files import FileStore
from app.tools.registry import ToolContext
from app.tools.sandbox import IMAGE, CodeInput, run_code, sandbox_is_ready


@pytest.fixture(scope="module", autouse=True)
def image():
    subprocess.run(["docker", "build", "-q", "-t", IMAGE, str(REPO_ROOT / "sandbox")], check=True)
    assert sandbox_is_ready()


@pytest.fixture
def context(tmp_path):
    return ToolContext("coder", "s", FileStore(tmp_path))


def test_runs_code_with_a_saved_file(context):
    file = context.files.write("maths.py", "def double(n):\n    return n * 2\n")
    code = "import maths\nprint(maths.double(21), 'é')"
    result = run_code(CodeInput(code=code, file_ids=[file["file_id"]]), context)
    assert (result["exit_code"], result["output"]) == (0, "42 é\n")
    failed = run_code(CodeInput(code="assert 1 == 2"), context)
    assert failed["exit_code"] == 1 and "AssertionError" in failed["output"]
    with pytest.raises(ToolError):
        run_code(CodeInput(code="1", file_ids=["F9"]), context)


PROBES = {
    "internet": "import socket; socket.create_connection(('1.1.1.1', 53), 3)",
    "this pc": "import socket; socket.create_connection(('host.docker.internal', 5433), 3)",
    "system files": "open('/usr/evil', 'w')",
    "runner": "open('/runner.py', 'a')",
    "becoming root": "import os; os.setuid(0)",
    "disk": "open('big', 'wb').write(b'x' * 100_000_000)",
}


def test_forbidden_things_fail(context):
    with ThreadPoolExecutor(3) as pool:
        runs = pool.map(lambda code: run_code(CodeInput(code=code), context), PROBES.values())
        results = dict(zip(PROBES, runs, strict=True))
    for name, result in results.items():
        assert result["exit_code"] == 1, (name, result)
        assert "Traceback" in result["output"], (name, result)


def test_no_settings_are_visible_inside(context, monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "must-not-appear")
    code = (
        "import os, pathlib\n"
        "print(sorted(os.environ), os.getuid(), pathlib.Path('/proc/1/environ').read_bytes())"
    )
    output = run_code(CodeInput(code=code), context)["output"]
    assert "65534" in output and "JWT" not in output and "must-not-appear" not in output


def test_runaway_code_is_stopped(context):
    def run(code):
        return run_code(CodeInput(code=code), context, run_limit_s=4)

    child = "import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', 'while 1: pass'])"
    bomb = (
        "import os\nmade = 0\ntry:\n    for _ in range(500):\n"
        "        if os.fork() == 0:\n            os.pause() if hasattr(os, 'pause') else "
        "__import__('time').sleep(60)\n        made += 1\n"
        "except OSError:\n    print('stopped at', made)"
    )
    with ThreadPoolExecutor(3) as pool:
        endless, flood, memory, left_behind, forks = pool.map(
            run,
            ["while True: pass", "while True: print('x' * 999)", "x = 'x' * 10**9", child, bomb],
        )
    assert "4 seconds" in endless["note"]
    assert "printed too much" in flood["note"] and len(flood["output"]) <= 20_000
    assert "memory" in memory["note"]
    assert "4 seconds" in left_behind["note"]
    assert int(forks["output"].split()[-1]) < 64
    running = subprocess.run(
        ["docker", "ps", "-q", "--filter", "name=aos-run-"], capture_output=True, text=True
    )
    assert running.stdout == ""
