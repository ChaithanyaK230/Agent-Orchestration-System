"""Picks a model for each request, checks the answer's shape and records usage."""

from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from app.core.errors import LLMTransientError, OutputInvalidError
from app.llm.cost_tracker import CallRecord, UsageTracker
from app.llm.providers import LLMClient, LLMRequest, timed

T = TypeVar("T", bound=BaseModel)


class ModelRouter:
    def __init__(self, client: LLMClient, models: dict[str, Any], usage: UsageTracker):
        self._client = client
        self._models = models
        self.usage = usage

    def pick_model(self, request: LLMRequest) -> str:
        choices = self._models[request.role]
        if request.attempt > 1 and "retry" in choices:
            return choices["retry"]
        if request.complexity == "low" and "low" in choices:
            return choices["low"]
        return choices["default"]

    def complete(self, request: LLMRequest, expect: type[T]) -> T:
        model = self.pick_model(request)
        try:
            response, latency_ms = timed(self._client, request, model)
        except LLMTransientError:
            response, latency_ms = timed(self._client, request, model)  # one more try
        self.usage.add(
            CallRecord(
                role=request.role,
                purpose=request.purpose,
                step_key=request.step_key,
                model=response.model,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                latency_ms=latency_ms,
            )
        )
        try:
            return expect.model_validate(response.data)
        except ValidationError as error:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()[:8]
            )
            raise OutputInvalidError("OUTPUT_INVALID", problems) from error
