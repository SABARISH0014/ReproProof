"""Exact candidate costs and a lowest-cost-first candidate queue.

A cost only orders candidates. It never rejects one or calls one compatible.
"""

import math
from dataclasses import astuple, dataclass
from fractions import Fraction

from reproproof.python_candidates import _version
from reproproof.search_candidates import PIN, CandidateBatch
from reproproof.search_control import CapacityExceeded, PriorityQueue, Visited
from reproproof.search_state import ConstraintEdit, SearchState, StateKey
from reproproof.search_structures import Candidate, CandidateSource, WheelStatus
from reproproof.search_trace import Action, Reason, SearchTrace

# A distance has ten version parts of at most 27 bits, each using twice its bits.
DISTANCE_SCALE = 2**540
# Keeps recorded costs far below Python's limit for converting integers to text.
MAX_WEIGHT_TERM = 1_000_000


@dataclass(frozen=True)
class Weights:
    """Provisional until the pilot evaluation. Exact values only, no floats."""

    edits: Fraction = Fraction(1)
    install: Fraction = Fraction(3, 5)
    distance: Fraction = Fraction(2, 5)
    risk: Fraction = Fraction(1, 10)

    def __post_init__(self) -> None:
        for value in astuple(self):
            if (
                type(value) is not Fraction
                or value < 0
                or max(value.numerator, value.denominator) > MAX_WEIGHT_TERM
            ):
                raise ValueError("Expected small nonnegative Fraction weights")

    @property
    def scale(self) -> int:
        """Return a factor that makes every cost with these weights whole."""
        return DISTANCE_SCALE * math.lcm(*(item.denominator for item in astuple(self)))


DEFAULT_WEIGHTS = Weights()


@dataclass(frozen=True)
class Score:
    """The four parts, each added up over the edits, and the weights used."""

    edits: int
    # Edits that need, or may need, a source build.
    install: int
    distance: Fraction
    # Edits that go to an older version.
    risk: int
    weights: Weights

    @property
    def cost(self) -> Fraction:
        return (
            self.weights.edits * self.edits
            + self.weights.install * self.install
            + self.weights.distance * self.distance
            + self.weights.risk * self.risk
        )

    def record(self) -> dict[str, object]:
        """Return exact JSON-ready values. Fractions are written as text."""
        return {
            "cost": str(self.cost),
            "edits": self.edits,
            "install": self.install,
            "distance": str(self.distance),
            "risk": self.risk,
            "weights": {
                "edits": str(self.weights.edits),
                "install": str(self.weights.install),
                "distance": str(self.weights.distance),
                "risk": str(self.weights.risk),
            },
        }


def _pinned(constraint: str) -> tuple[int, ...]:
    match = PIN.fullmatch(constraint)
    version = _version(match[1]) if match else None
    if version is None:
        raise ValueError("Only changes between plain stable pins can be scored")
    return version


def _distance(old: tuple[int, ...], new: tuple[int, ...]) -> Fraction:
    """Map a version change to [0, 1), keeping the selector's nearness order.

    The first differing part decides: an epoch change gives at least 1/2, a
    major change 1/4 to 1/2, a minor change 1/8 to 1/4, a patch 1/16 to 1/8.
    """
    result = Fraction(0)
    for before, after in reversed(list(zip(old, new, strict=True))):
        change = abs(before - after)
        if change == 0:
            result /= 2
            continue
        # Larger changes share ever smaller intervals below 1, so that every
        # value is an exact binary fraction.
        bits = change.bit_length()
        slot = change - 2 ** (bits - 1) + result
        result = 1 - Fraction(1, 2**bits) + slot / 4**bits
    return result


def score_edits(
    edits: tuple[ConstraintEdit, ...],
    wheels: tuple[WheelStatus, ...],
    weights: Weights = DEFAULT_WEIGHTS,
) -> Score:
    """Add up each part over the edits. An unknown wheel counts as a build."""
    changes = [
        (_pinned(edit.from_constraint), _pinned(edit.to_constraint)) for edit in edits
    ]
    if len(wheels) != len(changes):
        raise ValueError("Expected one wheel status for each edit")
    return Score(
        edits=len(changes),
        install=sum(status is not WheelStatus.WHEEL for status in wheels),
        distance=sum((_distance(old, new) for old, new in changes), Fraction(0)),
        risk=sum(new < old for old, new in changes),
        weights=weights,
    )


@dataclass(frozen=True, order=True)
class Origin:
    source: CandidateSource
    source_rule: str


@dataclass(frozen=True)
class QueuedCandidate:
    state: SearchState
    # Every distinct origin that proposed this state. Never part of the cost.
    origins: tuple[Origin, ...]
    # One status for each edit of the state, in the same order.
    wheels: tuple[WheelStatus, ...]
    score: Score


def _merged(first: WheelStatus, second: WheelStatus) -> WheelStatus:
    """Prefer knowledge to "unknown", and the dearer status in a conflict."""
    order = (WheelStatus.UNKNOWN, WheelStatus.WHEEL, WheelStatus.SOURCE)
    return max(first, second, key=order.index)


class CandidateQueue:
    """Return the cheapest candidate first.

    Equal costs are ordered by the state key: package names, then the new
    constraints, compared as text. Neither depends on the order of arrival.

    The queue owns its list of visited states. SearchNode refuses a state that
    is already in the list it is given, so the search needs a separate one.
    """

    def __init__(
        self,
        limit: int,
        *,
        weights: Weights = DEFAULT_WEIGHTS,
        trace: SearchTrace | None = None,
    ) -> None:
        # The limit covers every state ever queued, so the queue cannot refill.
        self._limit = limit
        self._weights = weights
        self._trace = trace
        self._scale = weights.scale
        self._seen: set[StateKey] = set()
        self._waiting: dict[StateKey, QueuedCandidate] = {}
        self._queue = PriorityQueue(limit, Visited(limit), self._whole_cost)
        self._duplicates = 0

    def _whole_cost(self, state: SearchState) -> int:
        scaled = self._waiting[state.key].score.cost * self._scale
        if scaled.denominator != 1:
            raise ValueError("Candidate cost is not exact")
        return scaled.numerator

    @property
    def duplicates(self) -> int:
        return self._duplicates

    def __len__(self) -> int:
        return len(self._waiting)

    def _join(self, known: QueuedCandidate | None, new: Candidate) -> QueuedCandidate:
        origins = {Origin(new.source, new.source_rule)}
        wheels = new.wheels
        if known is not None:
            origins.update(known.origins)
            wheels = tuple(map(_merged, known.wheels, wheels))
        state = new.state
        if known is not None:
            pins, other = (
                [edit.from_constraint for edit in item.edits]
                for item in (known.state, state)
            )
            if pins != other:
                # The key leaves out the old pins, but the cost depends on them.
                raise ValueError("Duplicate candidates disagree on the current pin")
            # The edits can still name different rules. Keep the first by name.
            state = min(
                known.state,
                state,
                key=lambda item: [edit.source_rule for edit in item.edits],
            )
        return QueuedCandidate(
            state,
            tuple(sorted(origins)),
            wheels,
            score_edits(state.edits, wheels, self._weights),
        )

    def add(self, batch: CandidateBatch) -> int:
        """Queue a batch and return how many states are new.

        A duplicate adds its origin and wheel status to the waiting candidate.
        One that was already popped is only counted. An error is raised, and the
        queue is unchanged, if the batch does not fit, cannot be scored, or
        disagrees with a waiting candidate about the current pin.
        """
        changed: dict[StateKey, QueuedCandidate] = {}
        added: list[SearchState] = []
        duplicates = 0
        for candidate in batch.for_execution():
            key = candidate.state.key
            known = changed.get(key, self._waiting.get(key))
            if known is None and key not in self._seen:
                added.append(candidate.state)
            else:
                duplicates += 1
                if known is None:
                    continue
            changed[key] = self._join(known, candidate)
        if len(self._seen) + len(added) > self._limit:
            raise CapacityExceeded("Candidate queue limit reached")
        if duplicates and self._trace is not None:
            self._trace.append(
                Action.SKIPPED, Reason.DUPLICATE, f"{duplicates} duplicate candidates"
            )
        self._duplicates += duplicates
        self._waiting.update(changed)
        if duplicates:
            # A duplicate can settle a wheel status and so change a cost.
            self._queue.rescore()
        for state in added:
            self._seen.add(state.key)
            self._queue.push(state)
        return len(added)

    def pop(self, *, first: CandidateSource | None = None) -> QueuedCandidate:
        """Remove the cheapest candidate, or raise EmptyQueue.

        With `first`, candidates of that origin come before all others.
        """
        if first is not None:
            preferred = self.cheapest(first)
            if preferred is not None:
                return self.take(preferred.state.key)
        return self._waiting.pop(self._queue.pop().key)

    def take(self, key: StateKey) -> QueuedCandidate:
        """Remove this waiting candidate, whatever it costs."""
        self._queue.remove(key)
        return self._waiting.pop(key)

    def cheapest(
        self, source: CandidateSource, *, edits: int = 1
    ) -> QueuedCandidate | None:
        """Return the cheapest waiting candidate of this origin, and leave it there.

        `edits` is the smallest number of edits that counts.
        """
        return next(
            (
                item
                for item in self.ordered()
                if len(item.state.edits) >= edits
                and any(origin.source == source for origin in item.origins)
            ),
            None,
        )

    def __contains__(self, key: StateKey) -> bool:
        """Tell whether this state is waiting."""
        return key in self._waiting

    def ordered(self) -> tuple[QueuedCandidate, ...]:
        """List the waiting candidates in the order pop would return them."""
        return tuple(
            sorted(
                self._waiting.values(),
                key=lambda item: (item.score.cost, item.state.key),
            )
        )

    def first_positions(self) -> dict[str, int]:
        """Return the position, from 1, at which each package first appears."""
        positions: dict[str, int] = {}
        for position, item in enumerate(self.ordered(), 1):
            for edit in item.state.edits:
                positions.setdefault(edit.package, position)
        return positions
