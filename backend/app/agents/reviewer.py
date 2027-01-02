"""Checks work. Simple facts are checked by code first, then a model scores quality."""

import json
import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from app.agents.base import as_data
from app.core.config import load_prompt
from app.llm.providers import LLMRequest
from app.llm.router import ModelRouter

BRACKETS = re.compile(r"\[([^\[\]]+)\]")
SOURCE_ID = re.compile(r"(?<![\w-])[a-z][a-z0-9_]*-S\d+(?!\w)")


class ReviewVerdict(BaseModel):
    completeness: int = Field(ge=1, le=5)
    accuracy: int = Field(ge=1, le=5)
    grounding: int = Field(ge=1, le=5)
    format: int = Field(ge=1, le=5)
    issues: list[str] = []
    feedback: str = ""


@dataclass(frozen=True)
class Review:
    accepted: bool
    score: float
    feedback: str


def cited_ids(output: dict[str, Any]) -> set[str]:
    """Only ids in square brackets count, so ordinary text such as aws-S3 is ignored."""
    text = json.dumps(output["content"], ensure_ascii=False)
    in_text = {i for group in BRACKETS.findall(text) for i in SOURCE_ID.findall(group)}
    return set(output["cited_sources"]) | in_text


def check_sources(
    output: dict[str, Any], evidence: list[dict[str, Any]], needs_sources: bool
) -> str | None:
    """Return a problem, or None. An invented source is caught here without a model call."""
    cited = cited_ids(output)
    unknown = sorted(cited - {e["id"] for e in evidence})
    if unknown:
        return f"These sources do not exist: {', '.join(unknown)}. Cite only sources you received."
    if needs_sources and not cited:
        return "No source is cited. Every factual claim needs a source id."
    return None


def score(verdict: ReviewVerdict) -> float:
    weighted = (
        0.3 * verdict.completeness
        + 0.3 * verdict.accuracy
        + 0.3 * verdict.grounding
        + 0.1 * verdict.format
    )
    return round((weighted - 1) / 4, 3)


def judge(verdict: ReviewVerdict, accept_at: float, min_dimension: int) -> Review:
    value = score(verdict)
    lowest = min(verdict.completeness, verdict.accuracy, verdict.grounding, verdict.format)
    feedback = " ".join([*verdict.issues, verdict.feedback]).strip()
    return Review(value >= accept_at and lowest >= min_dimension, value, feedback)


def review_work(
    *,
    purpose: str,
    task: Any,
    output: dict[str, Any],
    evidence: list[dict[str, Any]],
    inputs: dict[str, Any],
    needs_sources: bool,
    llm: ModelRouter,
    policy: dict[str, Any],
    step_key: str = "",
    attempt: int = 1,
) -> Review:
    problem = check_sources(output, evidence, needs_sources)
    if problem:
        return Review(False, 0.0, problem)
    # The author's own confidence is left out, because it could bias the reviewer.
    prompt = (
        f"<assignment>\n{as_data(task)}\n</assignment>\n\n"
        f"<inputs>\n{as_data(inputs)}\n</inputs>\n\n"
        f"<evidence>\n{as_data(evidence)}\n</evidence>\n\n"
        f"<work>\n{as_data(output['content'])}\n</work>"
    )
    if "code_runs" in output:
        prompt += (
            "\n\nRecorded by the system, not claimed by the agent. An empty list means none.\n"
            f"<saved_files>\n{as_data(output['files'])}\n</saved_files>\n"
            f"<code_runs>\n{as_data(output['code_runs'])}\n</code_runs>"
        )
    verdict = llm.complete(
        LLMRequest(
            role="reviewer",
            purpose=purpose,
            system=load_prompt("reviewer"),
            prompt=prompt,
            response_model=ReviewVerdict,
            step_key=step_key,
            attempt=attempt,
        ),
        ReviewVerdict,
    )
    return judge(verdict, policy["accept_at"], policy["min_dimension"])
