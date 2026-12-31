"""Checks a plan before any work starts. Returns readable errors so the model can repair it."""

from graphlib import CycleError, TopologicalSorter
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from app.agents.base import ExecutionPlan

FILE_WRITERS = ("writer", "coder")  # agents that may use file_write


def _contains_ref(value: Any) -> bool:
    if isinstance(value, dict):
        return "$ref" in value or any(_contains_ref(v) for v in value.values())
    return isinstance(value, list) and any(_contains_ref(v) for v in value)


def validate_plan(plan: ExecutionPlan, max_steps: int) -> list[str]:
    errors: list[str] = []
    keys = [step.step_key for step in plan.steps]
    if not 1 <= len(keys) <= max_steps:
        errors.append(f"The plan must have 1 to {max_steps} steps, but it has {len(keys)}.")
    for key in sorted({k for k in keys if keys.count(k) > 1}):
        errors.append(f"step_key '{key}' is used more than once.")

    for step in plan.steps:
        name = step.step_key
        for parent in step.depends_on:
            if parent not in keys:
                errors.append(f"Step '{name}' depends on '{parent}', which does not exist.")
        for item in step.required_inputs:
            if item.split(".")[0] not in step.depends_on:
                errors.append(f"Step '{name}' needs '{item}', but that step is not in depends_on.")
        if step.expected_output.format == "file" and step.agent not in FILE_WRITERS:
            errors.append(f"Step '{name}' must save a file, but the {step.agent} cannot.")
        schema = step.expected_output.json_schema
        if schema and _contains_ref(schema):
            errors.append(f"Step '{name}' uses $ref in its json_schema, which is not allowed.")
        elif schema:
            try:
                Draft202012Validator.check_schema(schema)
            except SchemaError as error:
                errors.append(f"Step '{name}' has an invalid json_schema: {error.message}")

    try:
        TopologicalSorter({s.step_key: s.depends_on for s in plan.steps}).prepare()
    except CycleError as error:
        errors.append(f"Steps depend on each other in a circle: {' -> '.join(error.args[1])}.")
    return errors
