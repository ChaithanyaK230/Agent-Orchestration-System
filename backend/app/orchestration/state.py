"""The data that flows through the graph. Everything in it must be JSON-serializable."""

from typing import Annotated, Any, TypedDict


class StepState(TypedDict, total=False):
    spec: dict[str, Any]  # a PlanStep
    status: str  # PENDING, IN_REVIEW, ACCEPTED or NEEDS_HUMAN
    attempt: int  # number of the current attempt, starting at 1
    output: dict[str, Any] | None
    score: float | None
    feedback: str | None
    runs: dict[str, dict[str, Any]]  # every attempt by number, so a retry hides nothing


def merge_steps(old: dict[str, StepState] | None, new: dict[str, Any]) -> dict[str, StepState]:
    """Merge field by field, so parallel specialists never overwrite each other.

    The special key "__reset__" drops all earlier steps, for when a new plan is adopted.
    """
    new = dict(new)
    merged = {} if new.pop("__reset__", False) else dict(old or {})
    for key, changes in new.items():
        merged[key] = {**merged.get(key, {}), **changes}
    return merged


def keep_first(old: Any, new: Any) -> Any:
    """Parallel branches may fail together. Report the first failure."""
    return old if old is not None else new


class TaskState(TypedDict, total=False):
    task_id: str
    request: str
    plan: dict[str, Any]
    plan_confidence: float
    steps: Annotated[dict[str, StepState], merge_steps]
    draft: dict[str, Any] | None
    draft_feedback: str | None
    draft_approved: bool
    synthesis_round: int
    released: bool
    result: dict[str, Any]
    failure: Annotated[dict[str, str] | None, keep_first]
