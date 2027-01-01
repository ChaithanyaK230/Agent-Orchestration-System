"""Counts successful model calls for one run. The worker also saves every call to PostgreSQL."""

import threading
from collections import defaultdict
from dataclasses import dataclass


@dataclass(frozen=True)
class CallRecord:
    role: str
    purpose: str
    step_key: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int


class UsageTracker:
    def __init__(self) -> None:
        self._records: list[CallRecord] = []
        self._lock = threading.Lock()

    def add(self, record: CallRecord) -> None:
        with self._lock:
            self._records.append(record)

    @property
    def records(self) -> list[CallRecord]:
        with self._lock:
            return list(self._records)

    def by_model(self) -> dict[str, dict[str, int]]:
        totals: dict[str, dict[str, int]] = defaultdict(
            lambda: {"calls": 0, "input_tokens": 0, "output_tokens": 0}
        )
        for r in self.records:
            totals[r.model]["calls"] += 1
            totals[r.model]["input_tokens"] += r.input_tokens
            totals[r.model]["output_tokens"] += r.output_tokens
        return dict(totals)
