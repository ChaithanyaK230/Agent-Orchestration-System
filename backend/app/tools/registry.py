"""Every tool call goes through here. A model may ask for a tool; this code decides."""

import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from app.core.errors import ToolError
from app.tools.files import FileStore


@dataclass(frozen=True)
class ToolContext:
    agent: str
    step_key: str
    files: FileStore
    attempt: int = 1


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_model: type[BaseModel]
    agents: frozenset[str]
    handler: Callable[[Any, ToolContext], dict[str, Any]]
    rate_limit_per_minute: int = 30
    timeout_s: float = 30
    sensitive: bool = False  # sensitive tools need human approval, which arrives in Phase 3
    gives_evidence: bool = False  # results become numbered sources


@dataclass(frozen=True)
class ToolRecord:
    tool: str
    agent: str
    step_key: str
    status: str  # succeeded, or the error code
    latency_ms: int
    attempt: int = 1
    arguments: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] | None = None
    error: str | None = None


class Limiter(Protocol):
    def allow(self) -> bool: ...


class RateLimiter:
    """Allows `limit` calls in any 60 seconds. The worker uses Redis instead."""

    def __init__(self, limit: int, clock: Callable[[], float] = time.monotonic):
        self._limit = limit
        self._clock = clock
        self._times: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            now = self._clock()
            while self._times and now - self._times[0] >= 60:
                self._times.popleft()
            if len(self._times) >= self._limit:
                return False
            self._times.append(now)
            return True


class ToolRegistry:
    def __init__(
        self,
        specs: list[ToolSpec],
        *,
        make_limiter: Callable[[str, int], Limiter] = lambda name, limit: RateLimiter(limit),
        on_record: Callable[[ToolRecord], None] = lambda record: None,
        guard: Callable[[], None] = lambda: None,
    ):
        self._specs = {spec.name: spec for spec in specs}
        self._limiters = {s.name: make_limiter(s.name, s.rate_limit_per_minute) for s in specs}
        self._on_record = on_record
        self._guard = guard  # raises if this worker must stop
        self._records: list[ToolRecord] = []
        self._lock = threading.Lock()

    def for_agent(self, agent: str) -> list[ToolSpec]:
        return [spec for spec in self._specs.values() if agent in spec.agents]

    @property
    def records(self) -> list[ToolRecord]:
        with self._lock:
            return list(self._records)

    def invoke(
        self, name: str, arguments: dict[str, Any], context: ToolContext
    ) -> tuple[ToolSpec, dict[str, Any]]:
        self._guard()
        start = time.perf_counter()

        def record(status: str, **details: Any) -> None:
            elapsed = round((time.perf_counter() - start) * 1000)
            entry = ToolRecord(
                name,
                context.agent,
                context.step_key,
                status,
                elapsed,
                context.attempt,
                arguments,
                **details,
            )
            with self._lock:
                self._records.append(entry)
            self._on_record(entry)

        try:
            spec, parsed = self._check(name, arguments, context)
            output = self._run(spec, parsed, context)
        except ToolError as error:
            record(error.code, error=error.message)
            raise
        record("succeeded", output=output)
        return spec, output

    def _check(
        self, name: str, arguments: dict[str, Any], context: ToolContext
    ) -> tuple[ToolSpec, BaseModel]:
        """Nothing here touches the outside world."""
        spec = self._specs.get(name)
        if spec is None:
            raise ToolError("TOOL_UNKNOWN", f"There is no tool called '{name}'.")
        if context.agent not in spec.agents:
            raise ToolError("TOOL_FORBIDDEN", f"The {context.agent} may not use '{name}'.")
        try:
            parsed = spec.input_model.model_validate(arguments)
        except ValidationError as error:
            details = "; ".join(f"{e['loc']}: {e['msg']}" for e in error.errors())
            raise ToolError("TOOL_BAD_ARGUMENTS", details) from error
        if spec.sensitive:
            raise ToolError("APPROVAL_REQUIRED", f"'{name}' needs human approval (Phase 3).")
        if not self._limiters[name].allow():
            raise ToolError("TOOL_RATE_LIMITED", f"'{name}' was used too often. Work without it.")
        return spec, parsed

    @staticmethod
    def _run(spec: ToolSpec, parsed: BaseModel, context: ToolContext) -> dict[str, Any]:
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            return pool.submit(spec.handler, parsed, context).result(timeout=spec.timeout_s)
        except FutureTimeout as error:
            raise ToolError("TOOL_TIMEOUT", f"No result in {spec.timeout_s:g} s.") from error
        except ToolError:
            raise
        except Exception as error:
            raise ToolError("TOOL_FAILED", f"{type(error).__name__}: {error}") from error
        finally:
            pool.shutdown(wait=False)
