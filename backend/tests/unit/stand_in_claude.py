"""Pretends to be the claude program. The scenario comes from an environment variable."""

import json
import os
import sys
import time

scenario = os.environ["STAND_IN"]
if sys.argv[1:] == ["auth", "status"]:
    logged_in = {"loggedIn": scenario != "logged_out", "authMethod": "claude.ai"}
    if scenario == "api_account":
        logged_in["authMethod"] = "api_key"
    print(json.dumps(logged_in))
    sys.exit(0)

with open(os.environ["STAND_IN_LOG"], "a", encoding="utf-8") as log:
    log.write("called\n")
prompt = sys.stdin.buffer.read().decode("utf-8")
if scenario == "slow":
    time.sleep(20)
elif scenario == "garbage":
    print("not json")
elif scenario == "limit":
    print(json.dumps({"is_error": True, "result": "You've hit your session limit"}))
    sys.exit(1)
elif scenario == "login":
    print(json.dumps({"is_error": True, "result": "Not logged in. Please run /login"}))
    sys.exit(1)
elif scenario == "no_output":
    print(json.dumps({"is_error": False, "result": "hello"}))
else:
    system = open(sys.argv[sys.argv.index("--system-prompt-file") + 1], encoding="utf-8").read()
    answer = {
        "text": json.dumps(
            {
                "prompt": prompt,
                "system": system,
                "args": sys.argv[1:],
                "files_here": os.listdir("."),
                "paid_settings": [k for k in os.environ if k.startswith("ANTHROPIC_")],
            }
        )
    }
    usage = {"input_tokens": 2, "cache_creation_input_tokens": 10, "output_tokens": 5}
    print(
        json.dumps(
            {"is_error": False, "structured_output": answer, "usage": usage, "modelUsage": {"m": 1}}
        )
    )
