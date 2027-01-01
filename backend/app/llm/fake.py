"""Scripted answers: free, instant and identical every time. Used by tests and the demo."""

import re
import time
from collections.abc import Callable
from typing import Any

from app.llm.providers import LLMRequest, RawResponse

Key = tuple[str, str, int, int]  # purpose, step_key, attempt, turn
Answer = dict[str, Any] | Exception | Callable[[LLMRequest], dict[str, Any]]

GOOD_REVIEW = {
    "completeness": 5,
    "accuracy": 4,
    "grounding": 5,
    "format": 5,
    "issues": [],
    "feedback": "",
}


def search_call(query: str) -> dict[str, Any]:
    return {"action": "use_tool", "tool": "web_search", "arguments": {"query": query}}


def finish(content: Any, sources: list[str] | None = None) -> dict[str, Any]:
    return {
        "action": "finish",
        "content": content,
        "cited_sources": sources or [],
        "confidence": 0.9,
        "decision_summary": "Scripted answer.",
    }


def step(key: str, agent: str, description: str, depends_on: list[str] | None = None) -> dict:
    return {
        "step_key": key,
        "agent": agent,
        "description": description,
        "depends_on": depends_on or [],
        "required_inputs": depends_on or [],
        "expected_output": {"format": "text"},
        "complexity": "medium",
    }


def demo_script() -> dict[Key, Answer]:
    """Two parallel research steps, one rejected and retried, then a writing step."""
    return {
        ("plan", "", 1, 0): {
            "task_type": "research",
            "summary": "Research the background and the options, then write a summary.",
            "steps": [
                step("background", "researcher", "Find background facts"),
                step("options", "researcher", "Find the main options"),
                step("summary", "writer", "Write a summary", ["background", "options"]),
            ],
            "self_confidence": 0.9,
        },
        ("act", "background", 1, 0): search_call("background"),
        ("act", "background", 1, 1): finish("Background fact [background-S1].", ["background-S1"]),
        # deliberately invents a source, so the reviewer sends it back
        ("act", "options", 1, 0): search_call("options"),
        ("act", "options", 1, 1): finish("Two options exist [options-S9].", ["options-S9"]),
        ("act", "options", 2, 0): search_call("options, second try"),
        ("act", "options", 2, 1): finish("Two options exist [options-S1].", ["options-S1"]),
        ("act", "summary", 1, 0): finish(
            "Background [background-S1] and options [options-S1].",
            ["background-S1", "options-S1"],
        ),
    }


def _default_answer(request: LLMRequest) -> dict[str, Any]:
    if request.purpose in ("review", "final_review"):
        return GOOD_REVIEW
    if request.purpose == "synthesize":
        sources = list(dict.fromkeys(re.findall(r"\[([a-z][a-z0-9_]*-S\d+)\]", request.prompt)))
        cited = " ".join(f"[{s}]" for s in sources)
        return {
            "content": f"**This is a scripted demo answer, not a real one.**\n\nBased on {cited}.",
            "cited_sources": sources,
        }
    raise KeyError(
        f"FakeLLM has no answer for purpose={request.purpose!r}, step={request.step_key!r}, "
        f"attempt={request.attempt}, turn={request.turn}"
    )


class FakeLLM:
    def __init__(self, script: dict[Key, Answer] | None = None, delay_s: float = 0):
        self._delay_s = delay_s
        self._script = demo_script() if script is None else script
        self.requests: list[LLMRequest] = []

    def complete(self, request: LLMRequest, model: str) -> RawResponse:
        self.requests.append(request)
        time.sleep(self._delay_s)
        key = (request.purpose, request.step_key, request.attempt, request.turn)
        answer = self._script.get(key, _default_answer)
        if isinstance(answer, Exception):
            raise answer
        return RawResponse(data=answer(request) if callable(answer) else answer, model=model)
