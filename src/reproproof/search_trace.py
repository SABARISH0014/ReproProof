"""Append-only search evidence with bounded, redacted detail."""

import json
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Literal, get_args

from reproproof.classifier import redact
from reproproof.search_control import CapacityExceeded, require_positive_count

MAX_DETAIL = 256
MAX_DETAIL_INPUT = 8192


class Action(StrEnum):
    GENERATED = "generated"
    SELECTED = "selected"
    SKIPPED = "skipped"
    REJECTED = "rejected"
    EXECUTED = "executed"


class Reason(StrEnum):
    RULE = "rule"
    DUPLICATE = "duplicate"
    BUDGET = "budget"
    CONSTRAINT = "constraint"
    NOT_ALLOWED = "not_allowed"
    DEPTH_LIMIT = "depth_limit"
    # One run passed. A second is needed before anything is verified.
    PASSED = "passed"
    VERIFIED = "verified"
    FAILED = "failed"


@dataclass(frozen=True)
class TraceEntry:
    action: Action
    reason: Reason
    detail: str


RejectionReason = Literal[
    Reason.NOT_ALLOWED,
    Reason.CONSTRAINT,
    Reason.DUPLICATE,
    Reason.DEPTH_LIMIT,
    Reason.BUDGET,
]


def bounded_detail(detail: str) -> str:
    if not isinstance(detail, str):
        raise TypeError("Search trace detail must be a string.")
    if len(detail) > MAX_DETAIL_INPUT:
        raise ValueError("Search trace detail exceeds its input limit")
    return redact(detail)[:MAX_DETAIL]


@dataclass(frozen=True)
class Rejection:
    reason: RejectionReason
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.reason, Reason) or self.reason not in get_args(
            RejectionReason
        ):
            raise ValueError("Expected a pre-execution rejection reason")
        object.__setattr__(self, "detail", bounded_detail(self.detail))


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
        self._entries.append(TraceEntry(action, reason, bounded_detail(detail)))

    def reject(self, rejection: Rejection) -> None:
        self.append(Action.REJECTED, rejection.reason, rejection.detail)

    def to_json(self) -> str:
        return json.dumps([asdict(entry) for entry in self._entries])
