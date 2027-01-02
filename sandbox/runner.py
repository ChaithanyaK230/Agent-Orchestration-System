"""Inside the container: read code from stdin as JSON, run it, print the outcome as JSON."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

MAX_OUTPUT = 20_000


def main() -> None:
    request = json.load(sys.stdin)
    files, script = Path("/work/files"), Path("/work/code/main.py")
    files.mkdir()
    script.parent.mkdir()
    script.write_text(request["code"], encoding="utf-8")
    for name, content in request["files"].items():
        (files / name).write_text(content, encoding="utf-8")

    start = time.monotonic()
    process = subprocess.Popen(
        [sys.executable, "-u", str(script)],
        cwd=files,
        env={"PATH": os.environ["PATH"], "PYTHONPATH": str(files), "HOME": "/work"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    timed_out = threading.Event()

    def stop() -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)  # also ends anything the code started
        except ProcessLookupError:
            pass

    def time_is_up() -> None:
        timed_out.set()
        stop()

    timer = threading.Timer(request["timeout_s"], time_is_up)
    timer.start()
    output = process.stdout.read(MAX_OUTPUT + 1)
    if len(output) > MAX_OUTPUT:
        stop()
    exit_code = process.wait()
    timer.cancel()
    json.dump(
        {
            "exit_code": exit_code,
            "output": output[:MAX_OUTPUT].decode("utf-8", "replace"),
            "output_was_cut": len(output) > MAX_OUTPUT,
            "timed_out": timed_out.is_set(),
            "duration_ms": round((time.monotonic() - start) * 1000),
        },
        sys.stdout,
    )


main()
