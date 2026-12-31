import pytest

from app.agents.base import ExecutionPlan
from app.llm.fake import step
from app.orchestration.plan_validator import validate_plan
from app.orchestration.routing import coordinate, make_router, next_move
from app.orchestration.scheduler import ready_steps
from app.orchestration.state import keep_first, merge_steps


def plan(*steps):
    return ExecutionPlan(task_type="t", summary="s", steps=list(steps), self_confidence=0.9)


def state_step(status, depends_on=(), **extra):
    return {"status": status, "attempt": 1, "spec": {"depends_on": list(depends_on)}, **extra}


def test_valid_plan_has_no_errors():
    good = plan(step("one", "researcher", "d"), step("two", "writer", "d", ["one"]))
    assert validate_plan(good, 10) == []


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        ([], "1 to 10 steps"),
        (
            [{**step("one", "analyst", "d"), "expected_output": {"format": "file"}}],
            "must save a file",
        ),
        ([step("one", "coder", "d"), step("one", "coder", "d")], "more than once"),
        ([step("one", "coder", "d", ["ghost"])], "does not exist"),
        ([step("one", "coder", "d", ["two"]), step("two", "coder", "d", ["one"])], "circle"),
        ([step("one", "coder", "d", ["one"])], "circle"),
        ([{**step("one", "coder", "d"), "required_inputs": ["x.rows"]}], "not in depends_on"),
        (
            [
                {
                    **step("one", "coder", "d"),
                    "expected_output": {"format": "json", "json_schema": {"type": "nonsense"}},
                }
            ],
            "invalid json_schema",
        ),
        (
            [
                {
                    **step("one", "coder", "d"),
                    "expected_output": {
                        "format": "json",
                        "json_schema": {"properties": {"a": {"$ref": "http://x/y"}}},
                    },
                }
            ],
            "$ref",
        ),
    ],
)
def test_invalid_plans_are_explained(steps, expected):
    assert expected in " ".join(validate_plan(plan(*steps), 10))


def test_plan_with_too_many_steps():
    assert validate_plan(plan(*[step(f"s{i}", "coder", "d") for i in range(4)]), 3)


def test_step_waits_for_all_parents():
    steps = {
        "a": state_step("ACCEPTED"),
        "b": state_step("IN_REVIEW"),
        "c": state_step("PENDING", ["a", "b"]),
    }
    assert ready_steps(steps) == []
    steps["b"]["status"] = "ACCEPTED"
    assert ready_steps(steps) == ["c"]


@pytest.mark.parametrize(
    ("state", "move"),
    [
        ({"failure": {"code": "X"}, "released": True}, "fail"),
        ({"released": True, "steps": {"a": state_step("PENDING")}}, "deliver"),
        ({"steps": {"a": state_step("NEEDS_HUMAN"), "b": state_step("PENDING")}}, "needs_human"),
        ({"steps": {"a": state_step("ACCEPTED"), "b": state_step("PENDING")}}, "specialist"),
        ({"steps": {"a": state_step("ACCEPTED")}}, "synthesize"),
        ({"steps": {"a": state_step("IN_REVIEW")}}, "stalled"),
        ({"steps": {}}, "stalled"),
        ({}, "stalled"),
    ],
)
def test_next_move(state, move):
    assert next_move(state) == move


def test_dead_ends_become_failures():
    stuck = {"steps": {"a": state_step("NEEDS_HUMAN", feedback="bad data")}}
    failure = coordinate(stuck)["failure"]
    assert failure["code"] == "NEEDS_HUMAN" and "bad data" in failure["message"]
    assert coordinate({})["failure"]["code"] == "ORCHESTRATION_STALLED"


def test_router_limits_parallel_work_and_passes_only_declared_inputs():
    steps = {
        "a": state_step("ACCEPTED", output={"content": "A"}),
        "secret": state_step("ACCEPTED", output={"content": "S"}),
        **{f"n{i}": state_step("PENDING", ["a"]) for i in range(5)},
    }
    sends = make_router(3)({"request": "r", "steps": steps})
    assert len(sends) == 3
    assert sends[0].arg["inputs"] == {"a": {"content": "A"}}


def test_merge_keeps_parallel_updates_and_reset_clears():
    merged = merge_steps({"a": {"status": "PENDING", "attempt": 1}}, {"a": {"status": "X"}})
    merged = merge_steps(merged, {"b": {"status": "Y"}})
    assert merged == {"a": {"status": "X", "attempt": 1}, "b": {"status": "Y"}}
    assert merge_steps(merged, {"__reset__": True, "c": {}}) == {"c": {}}
    assert keep_first({"code": "1"}, {"code": "2"}) == {"code": "1"}
