"""In-memory records for search paths, final results, and proposal provenance."""

import hashlib
import json
from collections.abc import Iterable, MappingView
from dataclasses import InitVar, dataclass, field, replace
from enum import StrEnum
from typing import Literal

from reproproof.search_control import (
    Budget,
    BudgetExceeded,
    CapacityExceeded,
    Exhaustion,
    Meter,
    Visited,
    require_positive_count,
)
from reproproof.search_state import (
    ConstraintEdit,
    SearchState,
    StateKey,
    validate_rule_id,
)
from reproproof.search_trace import bounded_detail


@dataclass(frozen=True, init=False)
class SearchNode:
    """A canonical state and the incremental edits that reached it."""

    state: SearchState
    parent: "SearchNode | None" = field(compare=False, repr=False)
    edits: tuple[ConstraintEdit, ...] = field(compare=False)
    depth: int = field(compare=False)
    node_id: str = field(compare=False)

    def __init__(
        self,
        edits: tuple[ConstraintEdit, ...],
        *,
        parent: "SearchNode | None" = None,
        visited: Visited,
        budget: Budget,
    ) -> None:
        depth = 0 if parent is None else parent.depth + 1
        if depth > budget.max_depth:
            raise BudgetExceeded(Exhaustion.DEPTH)
        step = SearchState(edits)
        if (parent is None) != (not step.edits):
            raise ValueError("Only the root has an empty edit step")
        state = step if parent is None else _compose(parent.state, step)
        ancestor = parent
        while ancestor is not None:
            if ancestor.state.key == state.key:
                raise ValueError("Search path would cycle to an ancestor")
            ancestor = ancestor.parent
        if not visited.add(state.key):
            raise ValueError("Search node has already been visited")
        encoded = json.dumps(state.key, separators=(",", ":")).encode("ascii")
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "parent", parent)
        object.__setattr__(self, "edits", step.edits)
        object.__setattr__(self, "depth", depth)
        object.__setattr__(self, "node_id", hashlib.sha256(encoded).hexdigest())

    @property
    def tie_break_key(self) -> StateKey:
        return self.state.key

    def edit_path(self) -> tuple[tuple[ConstraintEdit, ...], ...]:
        """Return the ordered non-root edit steps from the baseline."""
        steps = []
        node = self
        while node.parent is not None:
            steps.append(node.edits)
            node = node.parent
        return tuple(reversed(steps))


def _compose(parent: SearchState, step: SearchState) -> SearchState:
    net = {edit.package: edit for edit in parent.edits}
    for edit in step.edits:
        previous = net.get(edit.package)
        if previous is not None:
            if previous.to_constraint != edit.from_constraint:
                raise ValueError("Edit does not match its parent constraint")
            if previous.from_constraint == edit.to_constraint:
                del net[edit.package]
                continue
            edit = replace(edit, from_constraint=previous.from_constraint)
        net[edit.package] = edit
    return SearchState(tuple(net.values()))


class Termination(StrEnum):
    VERIFIED = "verified"
    EXHAUSTED = "exhausted"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"
    RESOURCE_LIMIT = "resource_limit"
    NO_REPAIR = "no_repair"
    PARTIAL = "partial"
    UNSUPPORTED = "unsupported"
    INFRASTRUCTURE_UNAVAILABLE = "infrastructure_unavailable"
    REJECTED_BY_ORACLE = "rejected_by_oracle"
    # Two clean runs passed, but no oracle confirms the behaviour.
    LIMITED_VALIDATION = "limited_validation"
    # One clean run passed and no second check was left.
    PASSED_ONCE = "passed_once"


@dataclass(frozen=True)
class SearchResult:
    status: Termination
    meter: InitVar[Meter]
    winner: SearchNode | None = None
    expanded: int = 0
    rejected: int = 0
    duplicates: int = 0
    validated: int = 0
    reason: str = ""
    elapsed_seconds: float = field(init=False)

    def __post_init__(self, meter: Meter) -> None:
        if not isinstance(self.status, Termination):
            raise TypeError("Expected a search termination status")
        if self.status is Termination.VERIFIED:
            if not isinstance(self.winner, SearchNode):
                raise ValueError("A verified result requires a winning node")
            if self.winner.parent is None:
                raise ValueError("A verified result cannot have the root as its winner")
        elif self.winner is not None:
            raise ValueError("Only a verified result can have a winning node")
        for count in (self.expanded, self.rejected, self.duplicates, self.validated):
            if type(count) is not int or count < 0:
                raise ValueError("Search counts must be nonnegative integers")
        if self.status is Termination.VERIFIED and self.validated == 0:
            raise ValueError("A verified result requires at least one validation")
        object.__setattr__(self, "reason", bounded_detail(self.reason))
        object.__setattr__(self, "elapsed_seconds", meter.elapsed_seconds)


CandidateSource = Literal["rule", "ai"]


class WheelStatus(StrEnum):
    """How the target would install a proposed version."""

    WHEEL = "wheel"
    SOURCE = "source"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Candidate:
    state: SearchState
    source: CandidateSource
    source_rule: str
    # One status for each edit of the state, in the same order.
    wheels: tuple[WheelStatus, ...] = ()

    def __post_init__(self) -> None:
        if self.source not in ("rule", "ai"):
            raise ValueError("Expected rule or ai candidate provenance")
        validate_rule_id(self.source_rule)
        if not self.state.edits:
            raise ValueError("A candidate requires an edit")
        if self.wheels == ():
            unknown = (WheelStatus.UNKNOWN,) * len(self.state.edits)
            object.__setattr__(self, "wheels", unknown)
        if (
            # A list could change after the candidate was scored.
            type(self.wheels) is not tuple
            or len(self.wheels) != len(self.state.edits)
            or not all(isinstance(status, WheelStatus) for status in self.wheels)
        ):
            raise ValueError("Expected one wheel status for each edit")


def merge_candidates(
    proposals: Iterable[Candidate], *, limit: int
) -> tuple[tuple[Candidate, ...], int]:
    """Keep the first proposal for each key and return keys in canonical order."""
    require_positive_count(limit)
    if isinstance(proposals, (set, frozenset, MappingView)):
        raise TypeError("Candidate proposals require an ordered iterable")
    first: dict[StateKey, Candidate] = {}
    count = 0
    for count, proposal in enumerate(proposals, 1):
        if count > limit:
            raise CapacityExceeded("Candidate merge limit reached")
        first.setdefault(proposal.state.key, proposal)
    return tuple(first[key] for key in sorted(first)), count - len(first)
