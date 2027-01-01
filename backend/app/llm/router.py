"""Picks a model for each request, checks the answer's shape and records usage."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from app.core.errors import AppError, LLMTransientError, OutputInvalidError
from app.llm.cost_tracker import CallRecord, UsageTracker
from app.llm.providers import LLMClient, LLMRequest, RawResponse

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class LLMCall:
    """Everything worth saving about one call, including a failed one."""

    request: LLMRequest
    model: str
    latency_ms: int
    response: RawResponse | None = None
    error: str | None = None


class ModelRouter:
    def __init__(
        self,
        client: LLMClient,
        models: dict[str, Any],
        usage: UsageTracker,
        on_call: Callable[[LLMCall], None] = lambda call: None,
        guard: Callable[[], None] = lambda: None,
    ):
        self._client = client
        self._models = models
        self.usage = usage
        self._on_call = on_call
        self._guard = guard  # raises if this worker must stop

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
            response = self._call(request, model)
        except LLMTransientError:
            response = self._call(request, model)  # one more try
        try:
            return expect.model_validate(response.data)
        except ValidationError as error:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()[:8]
            )
            raise OutputInvalidError("OUTPUT_INVALID", problems) from error

    def _call(self, request: LLMRequest, model: str) -> RawResponse:
        self._guard()
        start = time.perf_counter()

        def elapsed() -> int:
            return round((time.perf_counter() - start) * 1000)

        try:
            response = self._client.complete(request, model)
        except AppError as error:
            problem = f"{error.code}: {error.message}"
            self._on_call(LLMCall(request, model, elapsed(), error=problem))
            raise
        latency_ms = elapsed()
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
        self._on_call(LLMCall(request, response.model, latency_ms, response=response))
        return response
