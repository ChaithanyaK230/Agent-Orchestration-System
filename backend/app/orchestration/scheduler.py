"""Decides which steps can run now."""

from app.orchestration.state import StepState


def ready_steps(steps: dict[str, StepState]) -> list[str]:
    return [
        key
        for key, step in steps.items()
        if step["status"] == "PENDING"
        and all(steps[parent]["status"] == "ACCEPTED" for parent in step["spec"]["depends_on"])
    ]
