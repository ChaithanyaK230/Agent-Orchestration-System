"""The graph's nodes. Each reads the state and returns only the fields it changes."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import wraps
from typing import Any

from app.agents.base import PlanStep, run_specialist
from app.agents.reviewer import cited_ids, review_work
from app.agents.supervisor import SPECIALISTS, combine, create_plan
from app.core.errors import AppError, LLMTransientError, StepError
from app.llm.router import ModelRouter
from app.orchestration.plan_validator import validate_plan
from app.orchestration.state import TaskState
from app.tools.files import FileStore
from app.tools.registry import ToolContext, ToolRegistry


@dataclass(frozen=True)
class Dependencies:
    llm: ModelRouter
    registry: ToolRegistry
    files: FileStore
    policy: dict[str, Any]
    emit: Callable[[str], None] = lambda message: None


MAX_FILE_TEXT = 20_000


def stops_task(node):
    """Turn a known error into a recorded failure. Unknown errors are bugs, so they surface."""

    @wraps(node)
    def wrapper(self, state):
        try:
            return node(self, state)
        except AppError as error:
            return {"failure": error.as_dict()}

    return wrapper


def with_run(step: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """Add what happened in the current attempt to the step's history."""
    runs, attempt = step.get("runs", {}), str(step["attempt"])
    return {"runs": {**runs, attempt: {**runs.get(attempt, {}), **changes}}}


class Nodes:
    def __init__(self, deps: Dependencies):
        self.d = deps

    def _for_reader(self, output: dict[str, Any]) -> dict[str, Any]:
        """What other agents see of an output, including the text of saved files."""
        files = [
            {**f, "text": self.d.files.read(f["file_id"])["content"][:MAX_FILE_TEXT]}
            for f in output["files"]
        ]
        seen = {k: output[k] for k in ("content", "evidence", "code_runs")}
        return {**seen, "files": files}

    @stops_task
    def plan(self, state: TaskState) -> dict:
        self.d.emit("Supervisor is planning...")
        max_steps = self.d.policy["plan"]["max_steps"]
        plan, confidence = create_plan(
            state["request"],
            self.d.llm,
            self.d.registry,
            validate=lambda p: validate_plan(p, max_steps),
        )
        self.d.emit(f"Plan: {plan.summary} (confidence {confidence:.2f})")
        for step in plan.steps:
            after = f" (after {', '.join(step.depends_on)})" if step.depends_on else ""
            self.d.emit(f"  - {step.step_key} [{step.agent}]{after}: {step.description}")
        if confidence < self.d.policy["plan"]["notify_below"]:
            self.d.emit("Warning: the supervisor is not very sure about this plan.")
        steps: dict[str, Any] = {
            s.step_key: {"spec": s.model_dump(), "status": "PENDING", "attempt": 1}
            for s in plan.steps
        }
        return {
            "plan": plan.model_dump(),
            "plan_confidence": confidence,
            "steps": {"__reset__": True, **steps},
        }

    @stops_task
    def specialist(self, work: dict[str, Any]) -> dict:
        key, current = work["step_key"], work["step"]
        step = PlanStep.model_validate(current["spec"])
        attempt = current["attempt"]
        self.d.emit(f"[{key}] {step.agent} started (attempt {attempt})")
        try:
            output = run_specialist(
                step=step,
                request=work["request"],
                inputs={k: self._for_reader(v) for k, v in work["inputs"].items()},
                feedback=current.get("feedback"),
                attempt=attempt,
                llm=self.d.llm,
                registry=self.d.registry,
                context=ToolContext(step.agent, key, self.d.files, attempt),
                max_tool_calls=self.d.policy["steps"]["max_tool_calls"],
            )
        except (StepError, LLMTransientError) as error:
            self.d.emit(f"[{key}] failed: {error.message}")
            run = {"status": "failed", "error": error.as_dict()}
            return {"steps": {key: self._after_failure(current, error.message, run)}}
        self.d.emit(f"[{key}] finished: {output['decision_summary']}")
        runs = with_run(current, {"status": "running", "output": output})
        return {"steps": {key: {"status": "IN_REVIEW", "output": output, **runs}}}

    def _after_failure(
        self, step: dict[str, Any], feedback: str, run: dict[str, Any], **extra: Any
    ) -> dict[str, Any]:
        attempt = step["attempt"]
        extra |= with_run(step, run)
        if attempt >= self.d.policy["steps"]["max_attempts"]:
            return {"status": "NEEDS_HUMAN", "feedback": feedback, **extra}
        return {"status": "PENDING", "attempt": attempt + 1, "feedback": feedback, **extra}

    @stops_task
    def review(self, state: TaskState) -> dict:
        updates: dict[str, Any] = {}
        if state.get("failure"):
            return {}
        for key, step in state["steps"].items():
            if step["status"] != "IN_REVIEW":
                continue
            output, spec = step["output"], step["spec"]
            result = review_work(
                purpose="review",
                task=spec,
                output={**output, **self._for_reader(output)},
                evidence=output["evidence"],
                inputs={p: state["steps"][p]["output"]["content"] for p in spec["depends_on"]},
                needs_sources=SPECIALISTS[spec["agent"]].needs_sources,
                llm=self.d.llm,
                policy=self.d.policy["review"],
                step_key=key,
                attempt=step["attempt"],
            )
            if result.accepted:
                self.d.emit(f"[{key}] accepted by reviewer (score {result.score:.2f})")
                updates[key] = {
                    "status": "ACCEPTED",
                    "score": result.score,
                    "feedback": None,
                    **with_run(step, {"status": "succeeded", "score": result.score}),
                }
            else:
                self.d.emit(f"[{key}] sent back by reviewer: {result.feedback}")
                run = {"status": "rejected", "score": result.score, "feedback": result.feedback}
                updates[key] = self._after_failure(step, result.feedback, run, score=result.score)
        return {"steps": updates}

    @stops_task
    def synthesize(self, state: TaskState) -> dict:
        round_number = state.get("synthesis_round", 0) + 1
        self.d.emit(f"Supervisor is writing the final answer (draft {round_number})...")
        outputs = {k: self._for_reader(s["output"]) for k, s in state["steps"].items()}
        draft = combine(
            state["request"], outputs, state.get("draft_feedback"), round_number, self.d.llm
        )
        return {"draft": draft.model_dump(), "synthesis_round": round_number}

    @stops_task
    def final_review(self, state: TaskState) -> dict:
        if state.get("failure"):
            return {}
        outputs = [s["output"] for s in state["steps"].values()]
        evidence = list({e["id"]: e for o in outputs for e in o["evidence"]}.values())
        result = review_work(
            purpose="final_review",
            task={"user_request": state["request"]},
            output=state["draft"],
            evidence=evidence,
            inputs={k: self._for_reader(s["output"]) for k, s in state["steps"].items()},
            needs_sources=any(cited_ids(o) for o in outputs),
            llm=self.d.llm,
            policy=self.d.policy["review"],
            attempt=state["synthesis_round"],
        )
        last_round = state["synthesis_round"] >= self.d.policy["review"]["max_synthesis_rounds"]
        if result.accepted:
            self.d.emit(f"Final answer accepted (score {result.score:.2f})")
        else:
            self.d.emit(f"Final answer rejected: {result.feedback}")
        return {
            "draft_approved": result.accepted,
            "draft_feedback": result.feedback,
            "released": result.accepted or last_round,
        }

    def deliver(self, state: TaskState) -> dict:
        cited = cited_ids(state["draft"])
        sources = {
            e["id"]: {"id": e["id"], "title": e["title"], "url": e["url"]}
            for s in state["steps"].values()
            for e in s["output"]["evidence"]
            if e["id"] in cited
        }
        return {
            "result": {
                "content": state["draft"]["content"],
                "approved": state["draft_approved"],
                "review_feedback": None if state["draft_approved"] else state["draft_feedback"],
                "sources": list(sources.values()),
            }
        }

    def fail(self, state: TaskState) -> dict:
        self.d.emit(f"Stopped: {state['failure']['message']}")
        return {}
