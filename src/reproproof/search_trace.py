"""Append-only search evidence with bounded, redacted detail."""

import json
from dataclasses import asdict, dataclass
from enum import StrEnum

from reproproof.classifier import redact
from reproproof.search_control import CapacityExceeded, require_positive_count

MAX_DETAIL = 256
MAX_DETAIL_INPUT = 8192


class Action(StrEnum):
    GENERATED = "generated"
    SKIPPED = "skipped"
    REJECTED = "rejected"
    EXECUTED = "executed"


class Reason(StrEnum):
    RULE = "rule"
    DUPLICATE = "duplicate"
    BUDGET = "budget"
    CONSTRAINT = "constraint"
    NOT_ALLOWED = "not_allowed"
    VERIFIED = "verified"
    FAILED = "failed"


@dataclass(frozen=True)
class TraceEntry:
    action: Action
    reason: Reason
    detail: str


class SearchTrace:
    def __init__(self, limit: int) -> None:
        require_positive_count(limit)
        self._limit = limit
        self._entries: list[TraceEntry] = []

    @property
    def entries(self) -> tuple[TraceEntry, ...]:
        return tuple(self._entries)

    def append(self, action: Action, reason: Reason, detail: str = "") -> None:
        if len(self._entries) >= self._limit:
            raise CapacityExceeded("Search trace limit reached")
        if not isinstance(action, Action) or not isinstance(reason, Reason):
            raise TypeError("Expected a typed trace action and reason")
        if not isinstance(detail, str):
            raise TypeError("Search trace detail must be a string.")
        if len(detail) > MAX_DETAIL_INPUT:
            raise ValueError("Search trace detail exceeds its input limit")
        self._entries.append(TraceEntry(action, reason, redact(detail)[:MAX_DETAIL]))

    def to_json(self) -> str:
        return json.dumps([asdict(entry) for entry in self._entries])
