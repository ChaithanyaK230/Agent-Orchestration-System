"""The whole graph with scripted answers."""

import pytest

from app import cli
from app.agents.supervisor import create_plan
from app.core.config import load_yaml
from app.core.errors import AppError, LLMFatalError, LLMTransientError
from app.llm.cost_tracker import UsageTracker
from app.llm.fake import FakeLLM, demo_script, finish, search_call, step
from app.llm.router import ModelRouter
from app.services.task_service import build_registry, run_task


@pytest.fixture
def run(tmp_path):
    def go(script=None, request="Compare things"):
        client = FakeLLM(script)
        return run_task(request, mode="fake", workspace=tmp_path, client=client), client

    return go


def single_step(agent, **answers):
    """A plan with one step called 'only'. Keys such as a1t0 mean attempt 1, turn 0."""
    script = {
        ("plan", "", 1, 0): {
            "task_type": "t",
            "summary": "s",
            "steps": [step("only", agent, "d")],
            "self_confidence": 0.9,
        }
    }
    for name, answer in answers.items():
        script[("act", "only", int(name[1]), int(name[3]))] = answer
    return script


def test_parallel_steps_retry_and_final_answer(run):
    result, client = run()
    steps = result.state["steps"]
    assert {k: s["status"] for k, s in steps.items()} == dict.fromkeys(steps, "ACCEPTED")
    assert steps["options"]["attempt"] == 2 and steps["background"]["attempt"] == 1
    assert result.state["result"]["approved"]
    assert {s["id"] for s in result.state["result"]["sources"]} == {"background-S1", "options-S1"}

    acts = [r for r in client.requests if r.purpose == "act"]
    summary_at = next(i for i, r in enumerate(acts) if r.step_key == "summary")
    assert summary_at == len(acts) - 1  # waited for the retried step
    retry = next(r for r in acts if r.step_key == "options" and r.attempt == 2)
    assert "options-S9" in retry.prompt  # the reviewer's feedback reached the agent


def test_two_failures_stop_the_task(run):
    bad = finish("Invented [only-S7].", ["only-S7"])
    result, _ = run(single_step("researcher", a1t0=bad, a2t0=bad))
    assert result.state["failure"]["code"] == "NEEDS_HUMAN"
    assert "result" not in result.state


def test_forbidden_tool_is_reported_and_agent_can_recover(run):
    script = single_step("writer", a1t0=search_call("x"), a1t1=finish("Done without it."))
    result, client = run(script)
    assert result.registry.records[0].status == "TOOL_FORBIDDEN"
    assert "TOOL_FORBIDDEN" in client.requests[2].prompt
    assert result.state["result"]["approved"]


def test_agent_that_never_stops_calling_tools_is_stopped(run):
    turns = {f"a{a}t{t}": search_call(f"q{t}") for a in (1, 2) for t in range(5)}
    result, _ = run(single_step("researcher", **turns))
    assert "Still asking for tools" in result.state["failure"]["message"]
    assert len(result.registry.records) == 8


def test_usage_limit_in_parallel_steps_stops_cleanly(run):
    script = demo_script()
    script["act", "background", 1, 0] = LLMFatalError("USAGE_LIMIT", "limit")
    script["act", "options", 1, 0] = LLMFatalError("USAGE_LIMIT", "limit")
    result, client = run(script)
    assert result.state["failure"]["code"] == "USAGE_LIMIT"
    assert sum(r.purpose == "act" for r in client.requests) == 2


def test_timeouts_count_as_a_failed_attempt(run):
    script = single_step(
        "writer", a1t0=LLMTransientError("LLM_TIMEOUT", "slow"), a2t0=finish("Done.")
    )
    result, _ = run(script)
    assert result.state["steps"]["only"]["attempt"] == 2 and result.state["result"]["approved"]


def test_invalid_plan_is_repaired_once(run):
    script = single_step("writer", a1t0=finish("Done."))
    good = script["plan", "", 1, 0]
    script["plan", "", 1, 0] = {**good, "steps": [step("only", "writer", "d", ["ghost"])]}
    script["plan", "", 2, 0] = good
    result, client = run(script)
    assert "ghost" in client.requests[1].prompt
    assert result.state["result"]["approved"]

    script["plan", "", 2, 0] = script["plan", "", 1, 0]
    assert run(script)[0].state["failure"]["code"] == "PLAN_INVALID"


def test_rejected_final_answer_is_labelled(run):
    script = single_step("writer", a1t0=finish("Done."))
    poor = {"completeness": 2, "accuracy": 4, "grounding": 4, "format": 4, "feedback": "Too thin"}
    script["final_review", "", 1, 0] = script["final_review", "", 2, 0] = poor
    result = run(script)[0].state
    assert result["synthesis_round"] == 2
    assert result["result"]["approved"] is False
    assert "Too thin" in result["result"]["review_feedback"]


def test_files_are_saved_and_runs_share_nothing(run):
    write = {
        "action": "use_tool",
        "tool": "file_write",
        "arguments": {"name": "a.md", "content": "hello"},
    }
    script = single_step("writer", a1t0=write, a1t1=finish("Saved."))
    first, second = run(script, "first")[0], run(script, "second")[0]
    assert first.task_id != second.task_id and second.state["request"] == "second"
    assert list(second.files.paths()) == ["F1"]
    assert first.files.paths()["F1"].read_text() == "hello"


def test_empty_request_is_refused(run):
    with pytest.raises(AppError):
        run(request="   ")


def test_command_line(capsys, monkeypatch, tmp_path):
    settings = cli.get_settings().model_copy(update={"workspace_dir": tmp_path})
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    assert cli.main(["Compare things", "--mode", "fake"]) == 0
    assert "scripted demo answer" in capsys.readouterr().out
    assert cli.main([" ", "--mode", "fake"]) == 2


def test_without_search_the_researcher_is_not_offered():
    script = single_step("writer", a1t0=finish("Done."))
    good = script["plan", "", 1, 0]
    script["plan", "", 1, 0] = {**good, "steps": [step("only", "researcher", "d")]}
    script["plan", "", 2, 0] = good
    client = FakeLLM(script)
    router = ModelRouter(client, load_yaml("models.yaml")["fake"], UsageTracker())
    plan, _ = create_plan("Do it", router, build_registry(None), validate=lambda p: [])
    assert plan.steps[0].agent == "writer"
    assert '"researcher"' not in client.requests[0].prompt
    assert "not available" in client.requests[1].prompt


def test_claiming_a_file_was_saved_is_not_enough(run):
    script = single_step("coder", a1t0=finish("Saved it!"), a2t0=finish("Saved it!"))
    script["plan", "", 1, 0]["steps"][0]["expected_output"] = {"format": "file"}
    assert "must save a file" in run(script)[0].state["failure"]["message"]


def test_code_runs_are_shown_to_the_reviewer(tmp_path):
    call = {"action": "use_tool", "tool": "code_exec", "arguments": {"code": "print(1)"}}
    script = single_step("coder", a1t0=call, a1t1=finish("Tested."))
    for run_code, seen in (
        (lambda data, context: {"exit_code": 0, "output": "ran fine"}, "ran fine"),
        (None, "TOOL_UNKNOWN"),
    ):
        client = FakeLLM(script)
        run_task("x", mode="fake", workspace=tmp_path, client=client, run_code=run_code)
        act = next(r for r in client.requests if r.purpose == "act" and r.turn == 1)
        assert seen in act.prompt
        for purpose in ("review", "synthesize", "final_review"):
            prompt = next(r for r in client.requests if r.purpose == purpose).prompt
            assert "code_runs" in prompt and ("ran fine" in prompt) == bool(run_code)


def test_saved_files_are_shown_to_every_later_stage(run):
    write = {
        "action": "use_tool",
        "tool": "file_write",
        "arguments": {"name": "a.py", "content": "print('inside the file')"},
    }
    _, client = run(single_step("coder", a1t0=write, a1t1=finish("Saved.")))
    for purpose in ("review", "synthesize", "final_review"):
        request = next(r for r in client.requests if r.purpose == purpose)
        assert "inside the file" in request.prompt
