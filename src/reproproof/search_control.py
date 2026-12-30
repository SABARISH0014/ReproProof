"""Bounded accounting and deterministic state scheduling."""

import heapq
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from reproproof.search_state import SearchState, StateKey


def require_positive_count(value: int) -> None:
    if type(value) is not int or value <= 0:
        raise ValueError("Expected a positive integer limit")


def _finite_real(value: float) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def require_duration(value: float) -> None:
    if not _finite_real(value) or value < 0:
        raise ValueError("Expected a nonnegative finite number of seconds")


class CapacityExceeded(ValueError):
    pass


class EmptyQueue(IndexError):
    """The queue has no candidate to pop."""


class Visited:
    def __init__(self, limit: int) -> None:
        require_positive_count(limit)
        self._limit = limit
        self._keys: set[StateKey] = set()

    def __contains__(self, key: StateKey) -> bool:
        return key in self._keys

    def add(self, key: StateKey) -> bool:
        if key in self:
            return False
        if len(self._keys) >= self._limit:
            raise CapacityExceeded("Visited-state limit reached")
        self._keys.add(key)
        return True


class Exhaustion(StrEnum):
    GENERATED = "max_generated"
    EXECUTED = "max_executed"
    DEPTH = "max_depth"
    TIME = "wall_clock"


class BudgetExceeded(ValueError):
    # The package index had already failed for a package when the limit was reached.
    index_failed = False

    def __init__(self, reason: Exhaustion) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True)
class Budget:
    max_generated: int
    max_executed: int
    max_depth: int
    wall_seconds: float

    def __post_init__(self) -> None:
        for value in (self.max_generated, self.max_executed, self.max_depth):
            require_positive_count(value)
        if not _finite_real(self.wall_seconds) or self.wall_seconds <= 0:
            raise ValueError("Expected a positive finite wall-clock limit")


class Meter:
    """Charge every generation attempt before requesting work, even for duplicates."""

    def __init__(
        self,
        budget: Budget,
        now: Callable[[], float] = time.monotonic,
        *,
        started: float | None = None,
    ) -> None:
        self._budget = budget
        self._now = now
        # A caller can count work done before the meter existed.
        self._started = now() if started is None else started
        self._last_reading = self._started
        self._time_exhausted = not _finite_real(self._started)
        self._generated = 0
        self._executed = 0
        self._elapsed = 0.0

    @property
    def generated(self) -> int:
        return self._generated

    @property
    def executed(self) -> int:
        return self._executed

    @property
    def elapsed_seconds(self) -> float:
        self._read_clock()
        return self._elapsed

    def begin(self, needed: float = 0) -> float:
        """Return the elapsed time, or refuse work that needs more than is left.

        The clock is read once, so the check and the returned time agree.
        """
        require_duration(needed)
        self._read_clock()
        if self._time_exhausted or self._budget.wall_seconds - self._elapsed < needed:
            raise BudgetExceeded(Exhaustion.TIME)
        return self._elapsed

    def _read_clock(self) -> None:
        if self._time_exhausted:
            return
        now = self._now()
        if not _finite_real(now) or now < self._last_reading:
            self._time_exhausted = True
            return
        try:
            elapsed = float(now - self._started)
        except OverflowError:
            self._time_exhausted = True
            return
        if not math.isfinite(elapsed):
            self._time_exhausted = True
            return
        self._elapsed = elapsed
        self._last_reading = now
        self._time_exhausted = elapsed >= self._budget.wall_seconds

    def exhausted(self, depth: int = 0) -> Exhaustion | None:
        if type(depth) is not int or depth < 0:
            raise ValueError("Expected a nonnegative integer depth")
        self._read_clock()
        if self._time_exhausted:
            return Exhaustion.TIME
        if depth > self._budget.max_depth:
            return Exhaustion.DEPTH
        if self._generated >= self._budget.max_generated:
            return Exhaustion.GENERATED
        if self._executed >= self._budget.max_executed:
            return Exhaustion.EXECUTED
        return None

    def generate(self, depth: int) -> None:
        if (reason := self.exhausted(depth)) is not None:
            raise BudgetExceeded(reason)
        self._generated += 1

    def execute(self, depth: int) -> None:
        reason = self.exhausted(depth)
        # The final generation attempt may still be executed.
        if (
            reason is Exhaustion.GENERATED
            and self._executed >= self._budget.max_executed
        ):
            reason = Exhaustion.EXECUTED
        if reason is not None and reason is not Exhaustion.GENERATED:
            raise BudgetExceeded(reason)
        self._executed += 1


class PriorityQueue:
    """Lowest score first, with canonical keys breaking ties across input orders."""

    def __init__(
        self, limit: int, visited: Visited, score: Callable[[SearchState], float]
    ) -> None:
        require_positive_count(limit)
        self._limit = limit
        self._visited = visited
        self._score = score
        self._heap: list[tuple[float, StateKey, SearchState]] = []

    def push(self, state: SearchState) -> bool:
        if state.key in self._visited:
            return False
        if len(self._heap) >= self._limit:
            raise CapacityExceeded("Priority-queue limit reached")
        score = self._score(state)
        if not _finite_real(score):
            raise ValueError("Candidate score must be finite")
        self._visited.add(state.key)
        heapq.heappush(self._heap, (score, state.key, state))
        return True

    def rescore(self) -> None:
        """Score every waiting state again, after what the scores use changed."""
        heap = [(self._score(state), key, state) for _, key, state in self._heap]
        if not all(_finite_real(score) for score, _, _ in heap):
            raise ValueError("Candidate score must be finite")
        heapq.heapify(heap)
        self._heap = heap

    def pop(self) -> SearchState:
        """Remove the next candidate, or raise EmptyQueue."""
        if not self._heap:
            raise EmptyQueue("Priority queue is empty")
        return heapq.heappop(self._heap)[2]

    def remove(self, key: StateKey) -> None:
        """Take one waiting state out, wherever it stands."""
        heap = [item for item in self._heap if item[1] != key]
        if len(heap) == len(self._heap):
            raise EmptyQueue("This state is not waiting")
        heapq.heapify(heap)
        self._heap = heap

    def __len__(self) -> int:
        return len(self._heap)
