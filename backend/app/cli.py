"""Run one task from the terminal:  python -m app.cli "your request" --mode fake"""

import argparse
import sys

from app.core.config import get_settings
from app.core.errors import AppError
from app.services.task_service import TaskRun, run_task


def print_summary(run: TaskRun, mode: str) -> None:
    result = run.state.get("result")
    if result:
        print("\n" + "=" * 70)
        if not result["approved"]:
            print("NOT APPROVED BY THE REVIEWER. Check this answer carefully.")
            print(f"Reviewer said: {result['review_feedback']}\n")
        print(result["content"])
        if result["sources"]:
            print("\nSources")
            for source in result["sources"]:
                print(f"  [{source['id']}] {source['title']} - {source['url']}")
        print("=" * 70)
    for file_id, path in run.files.paths().items():
        print(f"File {file_id}: {path}")

    print("\nModel calls")
    for model, total in run.usage.by_model().items():
        print(
            f"  {model}: {total['calls']} calls, "
            f"{total['input_tokens']} tokens in, {total['output_tokens']} out"
        )
    print(f"Tool calls: {len(run.registry.records)}")
    for record in run.registry.records:
        if record.status != "succeeded":
            print(f"  {record.tool} by {record.agent} in {record.step_key}: {record.status}")
    cost = {"fake": "free (scripted answers)", "claude_cli": "counts toward your Claude plan"}
    print(f"Cost: {cost[mode]}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one task with the agent team.")
    parser.add_argument("request", help="what you want done, in plain English")
    parser.add_argument(
        "--mode",
        choices=["fake", "claude_cli"],
        help="fake: scripted and free. claude_cli: real answers through your own Claude login",
    )
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    settings = get_settings()
    mode = args.mode or settings.llm_mode
    try:
        run = run_task(
            args.request,
            mode=mode,
            workspace=settings.workspace_dir,
            wikipedia_contact=settings.wikipedia_contact,
            emit=lambda message: print(message, flush=True),
        )
    except AppError as error:
        print(f"Error ({error.code}): {error.message}", file=sys.stderr)
        return 2
    print_summary(run, mode)
    return 1 if run.state.get("failure") else 0


if __name__ == "__main__":
    raise SystemExit(main())
