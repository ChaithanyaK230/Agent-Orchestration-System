"""Chooses the next move. Plain rules in a fixed order, with no model call."""

from langgraph.types import Send

from app.orchestration.scheduler import ready_steps
from app.orchestration.state import TaskState


def next_move(state: TaskState) -> str:
    steps = state.get("steps") or {}
    if state.get("failure"):
        return "fail"
    if state.get("released"):
        return "deliver"
    if any(step["status"] == "NEEDS_HUMAN" for step in steps.values()):
        return "needs_human"
    if ready_steps(steps):
        return "specialist"
    if steps and all(step["status"] == "ACCEPTED" for step in steps.values()):
        return "synthesize"
    return "stalled"


def coordinate(state: TaskState) -> dict:
    """Turn dead ends into a clear failure instead of looping."""
    move = next_move(state)
    if move == "needs_human":
        key, step = next((k, s) for k, s in state["steps"].items() if s["status"] == "NEEDS_HUMAN")
        return {
            "failure": {
                "code": "NEEDS_HUMAN",
                "message": f"Step '{key}' failed {step['attempt']} times. "
                f"Last problem: {step.get('feedback')}",
            }
        }
    if move == "stalled":
        return {"failure": {"code": "ORCHESTRATION_STALLED", "message": "No step can run."}}
    return {}


def make_router(max_parallel: int):
    def route(state: TaskState) -> str | list[Send]:
        move = next_move(state)
        if move != "specialist":
            return move
        steps = state["steps"]
        return [
            Send(
                "specialist",
                {
                    "request": state["request"],
                    "step_key": key,
                    "step": steps[key],
                    # only the outputs this step declared it depends on
                    "inputs": {p: steps[p]["output"] for p in steps[key]["spec"]["depends_on"]},
                },
            )
            for key in ready_steps(steps)[:max_parallel]
        ]

    return route
