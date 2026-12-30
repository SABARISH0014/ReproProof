import hashlib
import json
import math
import random
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, replace
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from test_repair import FAILED, IMAGE, MANIFEST, OBSERVATION, PINS, TARGET, FakeDocker
from test_repair import FakeIndex as RepairIndex
from test_search_candidates import FakeIndex, release, source

from reproproof import search_loop
from reproproof.classifier import MAX_LOG_BYTES, classify, sanitized_log
from reproproof.contracts import JobState, RepairCandidate
from reproproof.environment import CommandResult, probe_target
from reproproof.execution import STEP_OUTPUT_LIMIT
from reproproof.failure_targets import FailureEvidence, RequestedRequirement
from reproproof.python_index import IndexErrorResponse, Release
from reproproof.repair import Attempt, RepairReport, SuppliedValidation, repair_project
from reproproof.search_candidates import CandidateBatch, generate_candidates
from reproproof.search_control import Budget, BudgetExceeded, Meter
from reproproof.search_loop import (
    DEFAULT_LIMITS,
    LogEvidence,
    RunKind,
    RunResult,
    RunStatus,
    SearchLimits,
    SearchOutcome,
    index_unreachable,
    read_log,
    search_repair,
)
from reproproof.search_score import CandidateQueue
from reproproof.search_state import ConstraintEdit, SearchState
from reproproof.search_structures import Candidate, Termination, WheelStatus

ALLOWED = (MANIFEST,)
NORMAL, EXTRA, CHECK = RunKind.NORMAL, RunKind.EXTRA, RunKind.CHECK
PASSED = RunResult(RunStatus.PASSED, "oracle")
TESTS_FAILED = RunResult(RunStatus.FAILED, "test")
REJECTED = RunResult(RunStatus.REJECTED_BY_ORACLE, "oracle")
INTERRUPTED = RunResult(RunStatus.INTERRUPTED)
UNAVAILABLE = RunResult(RunStatus.UNAVAILABLE)
RECORDED = Path("tests/fixtures/classifier/real-wheel-only-1.log")
EIGHT = tuple(f"demo-{letter}" for letter in "abcdefgh")
NEAR = ("2.0.1", "2.0.2", "2.0.3")

Pins = dict[str, str]
Packages = dict[str, tuple[Release, ...] | Exception]


def pip_log(name: str, version: str = "2.0") -> bytes:
    """Return a SYNTHETIC pip failure for a requirement without a usable file."""
    return FAILED.stderr.replace(b"sample-widget==2.0", f"{name}=={version}".encode())


def failed(name: str, version: str = "2.0") -> RunResult:
    log = pip_log(name, version)
    return RunResult(
        RunStatus.FAILED, "install", read_log(classify(log, "python"), log)
    )


def blamed(*names: str) -> LogEvidence:
    log = failed(names[0]).log
    assert log is not None
    requirements = tuple(RequestedRequirement(name, "==2.0") for name in names)
    return replace(
        log,
        failure=FailureEvidence(
            "version", requirements, "high", "exact", fully_named=True
        ),
    )


def pins_of(candidate: RepairCandidate) -> Pins:
    text = candidate.edits[0].replacement
    assert text is not None
    pairs = (line.split("==") for line in text.splitlines() if "==" in line)
    return {name: version for name, version in pairs if version != "2.0"}


class World:
    """A project whose install result depends only on its pins."""

    def __init__(
        self,
        names: Iterable[str],
        result: Callable[[Pins], RunResult],
        *,
        cost: float = 1,
        packages: Packages | None = None,
    ) -> None:
        self.names = tuple(names)
        self.result = result
        self.cost = cost
        near = tuple(map(release, NEAR))
        self.index = FakeIndex(dict.fromkeys(self.names, near) | (packages or {}))
        self.ran: list[Pins] = []
        self.labels: list[str] = []

    @property
    def manifest(self) -> str:
        return "".join(f"{name}==2.0\n" for name in self.names)

    def run(self, candidate: RepairCandidate, label: str) -> RunResult:
        self.index.clock += self.cost
        self.ran.append(pins_of(candidate))
        self.labels.append(label)
        return self.result(self.ran[-1])

    def propose(
        self, targets: Any, graph: Any, category: Any, **options: Any
    ) -> CandidateBatch:
        return generate_candidates(
            targets,
            graph,
            self.index,
            TARGET,
            category=category,
            **{"profile": PROFILE, "now": self.index.now, **options},
        )

    def search(
        self, *first: str, baseline: LogEvidence | None = None, **options: Any
    ) -> SearchOutcome:
        settings: dict[str, Any] = {
            "target": TARGET,
            "profile": PROFILE,
            "allowed_edits": ALLOWED,
            "run": self.run,
            "propose": self.propose,
            "has_oracle": True,
            "now": self.index.now,
            **options,
        }
        manifest = settings.pop("manifest", self.manifest)
        return search_repair(manifest, baseline or blamed(*first), **settings)


PROFILE = probe_target(FakeDocker(observation=OBSERVATION), IMAGE, TARGET)


def used(outcome: SearchOutcome) -> tuple[int, int, int]:
    return outcome.used(NORMAL), outcome.used(EXTRA), outcome.used(CHECK)


def script(*results: RunResult) -> Callable[[Pins], RunResult]:
    waiting = iter(results)
    return lambda pins: next(waiting)


@pytest.mark.parametrize("position", [0, 1, 2])
def test_a_repair_needs_two_clean_runs_and_the_oracle(position: int) -> None:
    fixed = {"demo-a": NEAR[position]}
    world = World(
        ["demo-a", "demo-b"],
        lambda pins: PASSED if pins == fixed else failed("demo-a", pins["demo-a"]),
    )
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.VERIFIED
    assert outcome.result.reason.startswith("Two clean runs and the oracle passed")
    assert used(outcome) == (position + 1, 0, 1)
    assert world.ran == [{"demo-a": pin} for pin in NEAR[: position + 1]] + [fixed]
    assert world.labels[-1] == f"search-{position + 1}-check"
    assert outcome.result.winner is outcome.candidate is not None
    assert outcome.result.validated == 1
    assert outcome.patch is not None
    assert outcome.patch.updated_text == f"demo-a=={NEAR[position]}\ndemo-b==2.0\n"
    assert f"+demo-a=={NEAR[position]}\n" in outcome.patch.diff
    assert (outcome.passed_once, outcome.unstable) == (None, ())


def test_a_second_package_is_edited_after_a_new_failure() -> None:
    def result(pins: Pins) -> RunResult:
        return PASSED if pins.get("demo-b") == "2.0.1" else failed("demo-b")

    world = World(["demo-a", "demo-b"], result)
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.VERIFIED
    # Every cheaper one-edit candidate runs first.
    assert world.ran[3:] == [{"demo-a": "2.0.1", "demo-b": "2.0.1"}] * 2
    assert used(outcome) == (4, 0, 1)
    assert outcome.candidate is not None and outcome.candidate.depth == 2
    assert len(outcome.candidate.edit_path()) == 2
    assert outcome.patch is not None
    assert outcome.patch.updated_text == "demo-a==2.0.1\ndemo-b==2.0.1\n"


@pytest.mark.parametrize("position", [1, 2])
def test_extra_runs_reach_two_edits_with_eight_blamed_packages(position: int) -> None:
    fix = {"demo-a": "2.0.1", "other-kit": NEAR[0]}
    if position == 2:
        # The next cheapest: the same version of the next blamed package.
        fix = {"demo-b": "2.0.1", "other-kit": NEAR[0]}

    def result(pins: Pins) -> RunResult:
        if pins == fix:
            return PASSED
        return failed("other-kit", pins.get("other-kit", "2.0"))

    world = World([*EIGHT, "other-kit"], result)
    outcome = world.search(*EIGHT)
    assert outcome.result.status is Termination.VERIFIED
    # The repair on the last extra run still gets its second check.
    assert used(outcome) == (8, position, 1)
    assert [len(pins) for pins in world.ran] == [1] * 8 + [2] * (position + 1)
    assert world.ran[-1] == fix
    # 8 packages with 3 versions each: 18 fit, and 6 are left for follow-ups.
    assert outcome.generated == 24
    kinds = [run.kind for run in outcome.runs]
    assert kinds == [NORMAL] * 8 + [EXTRA] * position + [CHECK]


def test_the_first_batch_leaves_room_for_follow_ups() -> None:
    world = World(EIGHT, lambda pins: TESTS_FAILED)
    outcome = world.search(*EIGHT)
    assert outcome.generated == 18
    # Eight packages with three versions each, but the shared list ends at 18.
    left_out = "1 versions had no place in the shared list"
    assert outcome.trace.to_json().count(left_out) == 6
    # One-edit candidates are left, but never use the extra runs.
    assert outcome.result.status is Termination.RESOURCE_LIMIT
    assert used(outcome) == (8, 0, 0)
    assert "8 of 8 normal, 0 of 2 extra, 0 of 2 second" in outcome.result.reason


def test_the_generation_limit_covers_the_whole_search() -> None:
    names = [*EIGHT, "kit-a", "kit-b", "kit-c"]

    def result(pins: Pins) -> RunResult:
        # Every first edit reveals another package.
        return failed({"demo-a": "kit-a", "demo-b": "kit-b"}.get(min(pins), "kit-c"))

    world = World(names, result)
    outcome = world.search(*EIGHT)
    assert outcome.generated == 24
    assert outcome.result.status is Termination.RESOURCE_LIMIT
    assert used(outcome) == (8, 2, 0)
    assert outcome.result.reason.startswith("Candidates were left out by a limit")
    # Only the two cheapest multi-package candidates are tried.
    assert [set(pins) for pins in world.ran[8:]] == [
        {"demo-a", "kit-a"},
        {"demo-b", "kit-b"},
    ]


def test_every_candidate_was_tried() -> None:
    world = World(["demo-a"], lambda pins: failed("demo-a", pins["demo-a"]))
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.EXHAUSTED
    assert used(outcome) == (3, 0, 0)
    assert outcome.candidate is outcome.patch is None


def test_the_run_limit_is_exact() -> None:
    limits = replace(DEFAULT_LIMITS, runs=3)
    world = World(["demo-a"], script(TESTS_FAILED, TESTS_FAILED, PASSED, PASSED))
    assert world.search("demo-a", limits=limits).result.status is Termination.VERIFIED
    world = World(["demo-a"], script(TESTS_FAILED, TESTS_FAILED, TESTS_FAILED))
    # Nothing was left out, so this is not a limit.
    assert world.search("demo-a", limits=limits).result.status is Termination.EXHAUSTED
    world = World(["demo-a"], script(TESTS_FAILED, TESTS_FAILED))
    outcome = world.search("demo-a", limits=replace(limits, runs=2))
    assert outcome.result.status is Termination.RESOURCE_LIMIT


def test_a_candidate_cut_by_the_generation_limit_is_not_exhaustion() -> None:
    limits = replace(DEFAULT_LIMITS, generated=3, follow_up_reserve=1)
    world = World(["demo-a"], script(TESTS_FAILED, TESTS_FAILED))
    outcome = world.search("demo-a", limits=limits)
    assert outcome.generated == 2 and used(outcome) == (2, 0, 0)
    assert outcome.result.status is Termination.RESOURCE_LIMIT


def test_a_follow_up_failure_may_also_name_the_edited_package() -> None:
    log = blamed("demo-b")
    names = (("demo-a", "==2.0.1"), ("demo-b", "==2.0"))
    requirements = tuple(RequestedRequirement(*name) for name in names)
    both = replace(log, failure=replace(log.failure, requirements=requirements))

    def result(pins: Pins) -> RunResult:
        if len(pins) > 1:
            return PASSED
        if pins == {"demo-a": "2.0.1"}:
            return RunResult(RunStatus.FAILED, "install", both)
        return TESTS_FAILED

    world = World(["demo-a", "demo-b"], result)
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.VERIFIED
    assert world.ran[-1] == {"demo-a": "2.0.1", "demo-b": "2.0.1"}


def test_an_oracle_rejection_ends_the_search() -> None:
    world = World(["demo-a"], script(REJECTED))
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.REJECTED_BY_ORACLE
    assert used(outcome) == (1, 0, 0)
    assert outcome.result.winner is None and outcome.patch is None
    assert outcome.candidate is not None and outcome.unstable == ()


def test_an_oracle_rejection_in_the_second_check_also_ends_the_search() -> None:
    world = World(["demo-a"], script(PASSED, REJECTED))
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.REJECTED_BY_ORACLE
    assert used(outcome) == (1, 0, 1)
    assert outcome.unstable == (outcome.candidate,)
    assert outcome.passed_once is None


def test_a_failure_of_the_visible_tests_tries_the_next_candidate() -> None:
    world = World(["demo-a"], script(TESTS_FAILED, PASSED, PASSED))
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.VERIFIED
    assert world.ran[-1] == {"demo-a": "2.0.2"}


@pytest.mark.parametrize("second", [TESTS_FAILED, failed("demo-a", "2.0.1")])
def test_an_unstable_candidate_is_never_verified(second: RunResult) -> None:
    world = World(["demo-a"], script(PASSED, second, PASSED, PASSED))
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.VERIFIED
    (unstable,) = outcome.unstable
    assert unstable.state.edits[0].to_constraint == "==2.0.1"
    assert outcome.candidate is not None
    assert outcome.candidate.state.edits[0].to_constraint == "==2.0.2"
    # The later check is paid from its own limit.
    assert used(outcome) == (2, 0, 2)
    assert outcome.passed_once is None


def test_a_candidate_without_a_second_check_is_not_verified() -> None:
    world = World(
        ["demo-a"], script(PASSED, TESTS_FAILED, PASSED, TESTS_FAILED, PASSED)
    )
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.PASSED_ONCE
    assert "Passed once, not verified" in outcome.result.reason
    assert used(outcome) == (3, 0, 2)
    assert outcome.result.winner is None and outcome.patch is None
    assert outcome.passed_once is outcome.candidate is not None
    assert len(outcome.unstable) == 2


def test_only_unstable_candidates_leave_nothing() -> None:
    limits = replace(DEFAULT_LIMITS, checks=3)
    world = World(["demo-a"], script(*(PASSED, TESTS_FAILED) * 3))
    outcome = world.search("demo-a", limits=limits)
    assert outcome.result.status is Termination.EXHAUSTED
    assert len(outcome.unstable) == 3 and outcome.candidate is None


@pytest.mark.parametrize(
    ("seconds", "status", "expected"),
    [
        # A run that ends exactly at the limit is too late.
        (8, Termination.TIMEOUT, (8, 0, 0)),
        (9, Termination.TIMEOUT, (8, 1, 0)),
        (10, Termination.TIMEOUT, (8, 1, 1)),
        (10.5, Termination.VERIFIED, (8, 1, 1)),
    ],
)
def test_time_can_end_before_the_extra_runs_or_the_second_check(
    seconds: float, status: Termination, expected: tuple[int, int, int]
) -> None:
    def result(pins: Pins) -> RunResult:
        if world.index.clock >= seconds:
            return RunResult(RunStatus.OUT_OF_TIME)
        return PASSED if len(pins) > 1 else failed("other-kit")

    world = World([*EIGHT, "other-kit"], result)
    limits = replace(DEFAULT_LIMITS, wall_seconds=seconds)
    outcome = world.search(*EIGHT, limits=limits)
    assert outcome.result.status is status
    assert used(outcome) == expected
    assert (
        f"{expected[0]} of 8 normal, {expected[1]} of 2 extra, "
        f"{expected[2]} of 2 second checks" in outcome.result.reason
    )
    if seconds == 10:
        assert outcome.result.reason.startswith("The time limit was reached")
        assert "passed once, not verified" in outcome.result.reason
        assert outcome.passed_once is outcome.candidate is not None
        assert outcome.patch is None


def test_no_time_for_a_whole_run_is_a_time_limit_and_uses_no_run() -> None:
    world = World(["demo-a"], script(PASSED))
    # Exactly enough is left for the first run, and too little for the second.
    limits = replace(DEFAULT_LIMITS, wall_seconds=10)
    outcome = world.search("demo-a", limits=limits, run_seconds=10)
    assert outcome.result.status is Termination.TIMEOUT
    assert used(outcome) == (1, 0, 0) and world.labels == ["search-1"]
    assert "passed once, not verified" in outcome.result.reason


def test_the_baseline_uses_time_but_no_run() -> None:
    world = World(["demo-a"], script(TESTS_FAILED, TESTS_FAILED, TESTS_FAILED))
    world.index.clock = 598
    outcome = world.search("demo-a", started=0)
    assert outcome.result.status is Termination.TIMEOUT
    assert used(outcome) == (2, 0, 0)
    world = World(["demo-a"], script(PASSED, PASSED))
    world.index.clock = 598
    assert world.search("demo-a").result.status is Termination.VERIFIED


def test_run_times_are_recorded() -> None:
    world = World(["demo-a"], script(PASSED, PASSED), cost=2.5)
    outcome = world.search("demo-a")
    assert [run.seconds for run in outcome.runs] == [2.5, 2.5]


@pytest.mark.parametrize(
    "results", [(UNAVAILABLE,), (PASSED, UNAVAILABLE), (PASSED, INTERRUPTED)]
)
def test_an_unavailable_environment_ends_the_search(
    results: tuple[RunResult, ...],
) -> None:
    world = World(["demo-a"], script(*results))
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert len(world.ran) == len(results)
    passed = results[0] is PASSED
    assert (outcome.passed_once is not None) is passed
    assert ("passed once, not verified" in outcome.result.reason) is passed


def test_interrupted_runs_are_not_failures() -> None:
    outcome = World(["demo-a"], lambda pins: INTERRUPTED).search("demo-a")
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert used(outcome) == (3, 0, 0)
    world = World(["demo-a"], script(INTERRUPTED, TESTS_FAILED, INTERRUPTED))
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.EXHAUSTED
    assert "2 without a result" in outcome.result.reason
    world = World(["demo-a"], script(INTERRUPTED, PASSED, PASSED))
    assert world.search("demo-a").result.status is Termination.VERIFIED


def test_an_index_failure_is_unavailable() -> None:
    error = IndexErrorResponse("no answer")
    world = World(["demo-a"], script(), packages={"demo-a": error})
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert not world.ran
    # A follow-up that fails leaves the other candidates in the queue.
    results = (failed("demo-b"), PASSED, PASSED)
    names = ["demo-a", "demo-b"]
    world = World(names, script(*results), packages={"demo-b": error})
    assert world.search("demo-a").result.status is Termination.VERIFIED
    world = World(names, lambda pins: failed("demo-b"), packages={"demo-b": error})
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert used(outcome) == (3, 0, 0)


@pytest.mark.parametrize("blamed_first", ["demo-a", "demo-b"])
@pytest.mark.parametrize(
    ("used_time", "status"),
    [
        (594, Termination.TIMEOUT),
        (500, Termination.INFRASTRUCTURE_UNAVAILABLE),
    ],
)
def test_an_index_request_cut_short_by_the_limit_is_a_time_out(
    blamed_first: str, used_time: float, status: Termination
) -> None:
    packages: Packages = {
        "demo-a": (release("2.1"),),
        "demo-b": IndexErrorResponse("timed out"),
    }
    names = ["demo-a", "demo-b"]
    world = World(names, lambda pins: failed("demo-b"), packages=packages)
    world.index.clock = used_time

    def propose(targets: Any, *args: Any, timeout: float, **options: Any) -> Any:
        if targets.rows[0].name == "demo-b":
            world.index.clock += min(15, timeout)
        return world.propose(targets, *args, timeout=max(timeout, 1), **options)

    outcome = world.search(blamed_first, propose=propose, started=0)
    assert outcome.result.status is status
    assert len(world.ran) == (blamed_first == "demo-a")


def test_a_late_pass_without_a_second_check_is_a_time_out() -> None:
    limits = replace(DEFAULT_LIMITS, checks=1, wall_seconds=3)
    world = World(["demo-a"], script(PASSED, TESTS_FAILED, PASSED))
    outcome = world.search("demo-a", limits=limits)
    assert outcome.result.status is Termination.TIMEOUT
    assert "passed once, not verified" in outcome.result.reason
    # The saved record names the candidate, not only the reason.
    assert outcome.record()["passed_once"] == ["demo-a==2.0.2"]
    assert outcome.record()["unstable"] == [["demo-a==2.0.1"]]


@pytest.mark.parametrize("has_oracle", [True, False])
@pytest.mark.parametrize("readings", range(1, 8))
def test_the_saved_time_and_ending_agree(has_oracle: bool, readings: int) -> None:
    """Move the clock to the limit after each reading that follows the last run."""
    world = World(["demo-a"], script(PASSED, PASSED))
    left = [readings]

    def now() -> float:
        if len(world.ran) < 2:
            return 0.0
        left[0] -= 1
        return 599.999 if left[0] >= 0 else 600.0

    outcome = world.search("demo-a", now=now, has_oracle=has_oracle)
    late = outcome.result.elapsed_seconds >= 600
    assert (outcome.result.status is Termination.TIMEOUT) is late
    assert (outcome.patch is None) is (outcome.result.validated == 0) is late
    assert (outcome.passed_once is not None) is late
    if late:
        assert outcome.result.winner is None
        assert "passed once, not verified" in outcome.result.reason
    else:
        assert left[0] >= 0 or outcome.result.elapsed_seconds < 600


@pytest.mark.parametrize(
    ("results", "checks"),
    [((PASSED, INTERRUPTED), 1), ((PASSED, UNAVAILABLE), 1), ((UNAVAILABLE,), 0)],
)
def test_a_lost_environment_at_the_limit_is_a_time_out(
    results: tuple[RunResult, ...], checks: int
) -> None:
    world = World(["demo-a"], script(*results), cost=5)
    limits = replace(DEFAULT_LIMITS, wall_seconds=5 * len(results))
    outcome = world.search("demo-a", limits=limits)
    assert outcome.result.status is Termination.TIMEOUT
    assert used(outcome) == (1, 0, checks)
    assert (outcome.passed_once is not None) is bool(checks)


def test_nothing_starts_at_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[float] = []
    limits = replace(DEFAULT_LIMITS, wall_seconds=10)

    def propose(*args: Any, timeout: float, **options: Any) -> CandidateBatch:
        calls.append(timeout)
        return world.propose(*args, timeout=timeout, **options)

    # The time is already used up when the search starts.
    world = World(["demo-a"], script())
    world.index.clock = 10
    built: list[str] = []
    real_graph = search_loop.build_graph

    def build(text: str, *args: Any, **options: Any) -> Any:
        built.append(text)
        world.index.clock = 10
        return real_graph(text, *args, **options)

    monkeypatch.setattr(search_loop, "build_graph", build)
    outcome = world.search("demo-a", propose=propose, limits=limits, started=0)
    assert outcome.result.status is Termination.TIMEOUT
    assert not calls and not built
    # It is used up while the graph is built.
    world = World(["demo-a"], script())
    outcome = world.search("demo-a", propose=propose, limits=limits)
    assert outcome.result.status is Termination.TIMEOUT
    assert built and not calls and outcome.result.expanded == 0


# At the limit, and just too late for a whole run of ten seconds.
@pytest.mark.parametrize("clock", [600, 590.5])
def test_an_extra_run_does_not_start_late(
    monkeypatch: pytest.MonkeyPatch, clock: float
) -> None:
    world = World([*EIGHT, "other-kit"], lambda pins: failed("other-kit"))
    real = SearchState.to_candidate

    def slow(self: SearchState, baseline: str, *, candidate_id: str) -> Any:
        if candidate_id == "search-9":
            world.index.clock = clock
        return real(self, baseline, candidate_id=candidate_id)

    monkeypatch.setattr(SearchState, "to_candidate", slow)
    outcome = world.search(*EIGHT, run_seconds=10)
    assert outcome.result.status is Termination.TIMEOUT
    assert used(outcome) == (8, 0, 0) and len(world.ran) == 8


def test_one_clock_reading_decides_each_start() -> None:
    """Let the clock move at every reading, as a real one does."""
    world = World(["demo-a"], script(TESTS_FAILED, PASSED, PASSED), cost=10)
    readings: list[float] = []

    def now() -> float:
        world.index.clock += 1
        readings.append(world.index.clock)
        return readings[-1]

    def propose(*args: Any, timeout: float, **options: Any) -> CandidateBatch:
        assert timeout == 600 - (readings[-1] - readings[0])
        return world.propose(*args, timeout=timeout, **options)

    def run(candidate: RepairCandidate, label: str) -> RunResult:
        assert 600 - (readings[-1] - readings[0]) >= 100
        return world.run(candidate, label)

    outcome = world.search("demo-a", now=now, propose=propose, run=run, run_seconds=100)
    assert outcome.result.status is Termination.VERIFIED
    # Ten seconds for the run, and one for the reading that ends it.
    assert [run.seconds for run in outcome.runs] == [11, 11, 11]


def test_beginning_work_reads_the_clock_once() -> None:
    readings = iter([0.0, 9.0, 10.0])
    meter = Meter(Budget(1, 1, 1, 10), lambda: next(readings))
    assert meter.begin(1) == 9
    with pytest.raises(BudgetExceeded):
        meter.begin()


@pytest.mark.parametrize("seconds", [math.nan, math.inf, -2, -0.5, None, "1", True])
def test_an_unusable_run_length_is_refused(seconds: Any) -> None:
    world = World(["demo-a"], script())
    with pytest.raises(ValueError, match="number of seconds"):
        world.search("demo-a", run_seconds=seconds)
    assert not world.index.calls
    with pytest.raises(ValueError, match="number of seconds"):
        Meter(Budget(1, 1, 1, 10)).begin(seconds)
    assert not world.ran


def random_search(seed: int) -> None:
    """Check the rules that hold for every search, whatever happens in it."""
    pick = random.Random(seed)
    names = [f"kit-{letter}" for letter in "abcdefghijkl"[: pick.randint(1, 12)]]
    packages: Packages = {
        name: IndexErrorResponse("no answer")
        if pick.random() < 0.05
        else tuple(map(release, NEAR[: pick.choice([0, 1, 2, 3, 3, 3])]))
        for name in names
    }
    step = pick.choice(["oracle", "oracle", "oracle", "test"])
    # Endings that stop everything are rare, so that searches go on for longer.
    weights = [pick.random() * share for share in (0.3, 1, 0.5, 0.2, 0.03, 0.03)]
    clock = [0.0]
    started: list[float] = []
    limit = pick.choice([5.0, 30.0, 600.0, 600.0])
    needed = pick.choice([0, 1, 4])

    def now() -> float:
        clock[0] += pick.choice([0, 0, 0.01, 0.5])
        return clock[0]

    def result(pins: Pins) -> RunResult:
        clock[0] += pick.choice([0.1, 1, 3])
        kind = pick.choices(range(6), weights)[0]
        if kind == 0:
            return RunResult(RunStatus.PASSED, step)
        if kind == 1:
            return failed(pick.choice(names), pick.choice(["2.0", "2.0.1"]))
        return [TESTS_FAILED, INTERRUPTED, REJECTED, UNAVAILABLE][kind - 2]

    world = World(names, result, packages=packages)

    def run(candidate: RepairCandidate, label: str) -> RunResult:
        started.append(clock[0])
        return world.run(candidate, label)

    has_oracle = pick.random() < 0.8
    first = pick.sample(names, pick.randint(1, min(9, len(names))))
    outcome = world.search(
        *first,
        run=run,
        now=now,
        started=0,
        has_oracle=has_oracle,
        run_seconds=needed,
        limits=replace(DEFAULT_LIMITS, wall_seconds=limit),
    )
    status, runs = outcome.result.status, outcome.runs
    firsts = [item for item in runs if item.kind is not CHECK]
    # Limits. Extra runs come last and edit two or more packages.
    assert outcome.generated <= 24 and len(runs) == len(world.ran)
    assert outcome.used(NORMAL) <= 8 and outcome.used(EXTRA) <= 2
    assert outcome.used(CHECK) <= 2
    assert [item.kind for item in firsts] == (
        [NORMAL] * outcome.used(NORMAL) + [EXTRA] * outcome.used(EXTRA)
    )
    if outcome.used(EXTRA):
        assert outcome.used(NORMAL) == 8
    assert all(len(item.edits) > 1 for item in firsts if item.kind is EXTRA)
    assert all(1 <= len(item.edits) <= 3 for item in runs)
    # No candidate has two first runs, and a check repeats the run before it.
    assert len({item.edits for item in firsts}) == len(firsts)
    for before, item in pairwise(runs):
        if item.kind is CHECK:
            assert before.status is RunStatus.PASSED and before.edits == item.edits
    # Nothing starts too late, and nothing but an oracle rejection ends late.
    assert all(limit - moment >= needed for moment in started)
    late = outcome.result.elapsed_seconds >= limit
    if late:
        # An index that gave no answer is told, also if the time ended the search.
        no_answer = any(isinstance(found, Exception) for found in packages.values())
        assert status in (Termination.TIMEOUT, Termination.REJECTED_BY_ORACLE) or (
            no_answer and status is Termination.INFRASTRUCTURE_UNAVAILABLE
        )
    # Two clean runs, and for a verified repair the oracle in both.
    twice = status in (Termination.VERIFIED, Termination.LIMITED_VALIDATION)
    assert (outcome.patch is not None) is twice is (outcome.result.validated == 1)
    if twice:
        assert not late and outcome.candidate is not None
        assert [item.status for item in runs[-2:]] == [RunStatus.PASSED] * 2
        assert runs[-1].kind is CHECK
        assert outcome.candidate.state.edits == runs[-1].edits
        assert outcome.passed_once is None
        assert (status is Termination.VERIFIED) is (has_oracle and step == "oracle")
        assert outcome.patch is not None
        text = outcome.patch.updated_text
        assert world.ran[-1] == world.ran[-2]
        assert all(f"{name}=={pin}\n" in text for name, pin in world.ran[-1].items())
    assert (outcome.result.winner is not None) is (status is Termination.VERIFIED)
    assert outcome.candidate not in outcome.unstable or (
        status is Termination.REJECTED_BY_ORACLE
    )
    if outcome.passed_once is not None:
        assert "assed once, not verified" in outcome.result.reason
    check_record(outcome)


def check_record(outcome: SearchOutcome) -> None:
    """The saved record must say the same as the outcome."""

    def pins(node: Any) -> list[str] | None:
        if node is None:
            return None
        return [edit.package + edit.to_constraint for edit in node.state.edits]

    saved = json.loads(json.dumps(outcome.record(), allow_nan=False))
    runs = saved.pop("runs")
    assert saved == {
        "status": outcome.result.status.value,
        "reason": outcome.result.reason,
        "elapsed_seconds": outcome.result.elapsed_seconds,
        "limits": asdict(outcome.limits),
        "generated": outcome.generated,
        "used": {
            "normal": outcome.used(NORMAL),
            "extra": outcome.used(EXTRA),
            "second check": outcome.used(CHECK),
        },
        "candidate": pins(outcome.candidate),
        "unstable": [pins(node) for node in outcome.unstable],
        "passed_once": pins(outcome.passed_once),
        "diff": outcome.patch.diff if outcome.patch else None,
        "unknown": list(outcome.unknown),
    }
    assert len(runs) == len(outcome.runs)
    for value, item in zip(runs, outcome.runs, strict=True):
        log = item.log.record() if item.log is not None else None
        assert value == {
            "label": item.label,
            "kind": item.kind.value,
            "edits": [edit.package + edit.to_constraint for edit in item.edits],
            "status": item.status.value,
            "step": item.step,
            "seconds": item.seconds,
            "log": log,
        }


@pytest.mark.parametrize("block", range(6))
def test_every_search_keeps_the_rules(block: int) -> None:
    for seed in range(block * 100, block * 100 + 100):
        try:
            random_search(seed)
        except BaseException as error:
            error.add_note(f"seed {seed}")
            raise


@pytest.mark.parametrize("runs", [0, 1])
def test_no_run_starts_after_a_slow_preparation(
    monkeypatch: pytest.MonkeyPatch, runs: int
) -> None:
    world = World(["demo-a"], script(PASSED))
    real = SearchState.to_candidate

    def slow(self: SearchState, baseline: str, *, candidate_id: str) -> Any:
        if candidate_id == ("search-1", "search-1-check")[runs]:
            world.index.clock = 600
        return real(self, baseline, candidate_id=candidate_id)

    monkeypatch.setattr(SearchState, "to_candidate", slow)
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.TIMEOUT
    assert used(outcome) == (runs, 0, 0) and len(world.ran) == runs
    assert (outcome.passed_once is not None) is bool(runs)


def test_the_saved_time_is_not_rounded_up_to_the_limit() -> None:
    world = World(["demo-a"], script(PASSED, PASSED), cost=299.9999999)
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.VERIFIED
    value = json.loads(json.dumps(outcome.record()))
    assert value["elapsed_seconds"] == outcome.result.elapsed_seconds < 600
    assert value["runs"][0]["seconds"] < 300


def test_a_late_oracle_rejection_or_cancellation_keeps_its_ending() -> None:
    limits = replace(DEFAULT_LIMITS, wall_seconds=1)
    outcome = World(["demo-a"], script(REJECTED)).search("demo-a", limits=limits)
    assert outcome.result.status is Termination.REJECTED_BY_ORACLE
    world = World(["demo-a"], script())

    def cancelled() -> bool:
        world.index.clock = 600
        return True

    outcome = world.search("demo-a", cancelled=cancelled)
    assert outcome.result.status is Termination.CANCELLED
    assert outcome.result.elapsed_seconds == 600


def test_a_limit_does_not_hide_an_index_failure() -> None:
    world = World(
        [*EIGHT, "other-kit"],
        lambda pins: failed("other-kit"),
        packages={"other-kit": IndexErrorResponse("no answer")},
    )
    outcome = world.search(*EIGHT)
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert used(outcome)[0] == 8
    assert "The package index also failed" in outcome.result.reason
    assert (
        "index"
        not in World(EIGHT, lambda pins: TESTS_FAILED).search(*EIGHT).result.reason
    )


def test_a_slow_index_ends_with_the_time_limit() -> None:
    world = World(["demo-a"], script())
    world.index.cost = 600
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.TIMEOUT and not world.ran


def test_a_project_without_an_oracle_gets_limited_validation() -> None:
    world = World(["demo-a"], script(PASSED, PASSED))
    outcome = world.search("demo-a", has_oracle=False)
    assert outcome.result.status is Termination.LIMITED_VALIDATION
    assert outcome.result.winner is None
    assert outcome.candidate is not None and outcome.patch is not None
    assert "no oracle confirmed" in outcome.result.reason


@pytest.mark.parametrize("steps", [("install", "install"), ("oracle", "test")])
def test_runs_that_did_not_reach_the_oracle_are_not_verified(
    steps: tuple[str, str],
) -> None:
    for order in (steps, steps[::-1]):
        results = [RunResult(RunStatus.PASSED, step) for step in order]
        outcome = World(["demo-a"], script(*results)).search("demo-a")
        assert outcome.result.status is Termination.LIMITED_VALIDATION
        assert outcome.result.winner is None


def test_time_used_while_recording_the_patch_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(["demo-a"], script(PASSED, PASSED))
    real = search_loop.record_patch

    def slow(*args: Any, **options: Any) -> Any:
        if world.ran:
            world.index.clock += 600
        return real(*args, **options)

    monkeypatch.setattr(search_loop, "record_patch", slow)
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.TIMEOUT
    assert outcome.patch is None and outcome.passed_once is not None
    assert used(outcome) == (1, 0, 1)


@pytest.mark.parametrize("last", [TESTS_FAILED, INTERRUPTED])
def test_a_last_run_that_ends_at_the_limit_is_a_time_out(last: RunResult) -> None:
    world = World(["demo-a"], script(TESTS_FAILED, TESTS_FAILED, last))
    limits = replace(DEFAULT_LIMITS, wall_seconds=3)
    outcome = world.search("demo-a", limits=limits)
    assert outcome.result.status is Termination.TIMEOUT
    assert used(outcome) == (3, 0, 0)
    # A second check that fails late leaves an unstable candidate.
    one: Packages = {"demo-a": (release("2.1"),)}
    world = World(["demo-a"], script(PASSED, TESTS_FAILED), packages=one)
    outcome = world.search("demo-a", limits=replace(limits, wall_seconds=2))
    assert outcome.result.status is Termination.TIMEOUT
    assert len(outcome.unstable) == 1 and outcome.passed_once is None


# One version fills the limit exactly. Three are cut to the last place.
@pytest.mark.parametrize("versions", [1, 3])
def test_the_index_is_not_asked_when_no_candidate_is_left(versions: int) -> None:
    limits = replace(DEFAULT_LIMITS, generated=4, follow_up_reserve=1)
    world = World(
        ["demo-a", "demo-b", "demo-c"],
        script(failed("demo-b"), failed("demo-c"), TESTS_FAILED, TESTS_FAILED),
        packages={
            "demo-b": tuple(map(release, NEAR[:versions])),
            "demo-c": IndexErrorResponse("no answer"),
        },
    )
    outcome = world.search("demo-a", limits=limits)
    assert outcome.result.status is Termination.RESOURCE_LIMIT
    assert outcome.generated == 4 and used(outcome) == (4, 0, 0)
    assert "demo-c" not in str(world.index.calls)


@pytest.mark.parametrize(
    "batch",
    [
        None,
        CandidateBatch((), ("target_files",)),  # type: ignore[arg-type]
        CandidateBatch((), ["target_files"]),  # type: ignore[arg-type]
        CandidateBatch(("demo-a==2.1",), ()),  # type: ignore[arg-type]
        CandidateBatch([], ()),  # type: ignore[arg-type]
    ],
)
def test_a_malformed_batch_is_refused(batch: Any) -> None:
    world = World(["demo-a"], script())
    outcome = world.search("demo-a", propose=lambda *args, **options: batch)
    assert outcome.result.status is Termination.UNSUPPORTED
    assert "malformed batch" in outcome.result.reason and not world.ran


def test_a_manifest_that_is_not_valid_text_is_refused() -> None:
    world = World(["demo-a"], script())
    outcome = world.search("demo-a", manifest="demo-a==2.0\n# \ud800\n")
    assert outcome.result.status is Termination.UNSUPPORTED
    assert "not valid text" in outcome.result.reason and not world.ran


def test_a_cancelled_search_stops_before_the_next_run() -> None:
    world = World(["demo-a"], script(TESTS_FAILED, TESTS_FAILED))
    outcome = world.search("demo-a", cancelled=lambda: len(world.ran) == 2)
    assert outcome.result.status is Termination.CANCELLED
    assert used(outcome) == (2, 0, 0)


@pytest.mark.parametrize("cpu", [None, "amd64"])
def test_nothing_runs_for_an_unverified_target(cpu: str | None) -> None:
    world = World(["demo-a"], script())
    target = TARGET.model_copy(update={"cpu": cpu}) if cpu else TARGET
    outcome = world.search("demo-a", profile=PROFILE if cpu else None, target=target)
    assert outcome.result.status is Termination.UNSUPPORTED
    assert not world.ran and not world.index.calls


def test_a_batch_for_an_unverified_target_is_refused() -> None:
    world = World(["demo-a"], script())

    def propose(*args: Any, **options: Any) -> CandidateBatch:
        return world.propose(*args, profile=None, **options)

    outcome = world.search("demo-a", propose=propose)
    assert outcome.result.status is Termination.UNSUPPORTED
    assert not world.ran and outcome.generated == 0


@pytest.mark.parametrize(
    ("manifest", "options"),
    [
        ("demo-a[fast]==2.0\n", {}),
        ('demo-a==2.0; python_version >= "3"\n', {}),
        ("demo-a==2.0  # pinned\n", {}),
        ("demo-a>=2.0\n", {}),
        ("demo-a==2.0\ndemo-a==2.0\n", {}),
        ("other-kit==2.0\n", {}),
        ("demo-a==2.0\r\ndemo-b==2.0\n", {}),
        ("demo-a==2.0\n--extra-index-url https://example.invalid/simple\n", {}),
        ("demo-a==2.0\n", {"allowed_edits": ()}),
        ("demo-a==2.0\n", {"allowed_edits": ("pyproject.toml",)}),
        ("", {}),
    ],
)
def test_lines_that_cannot_be_edited_are_unsupported(
    manifest: str, options: dict[str, Any]
) -> None:
    world = World(["demo-a"], script())
    outcome = world.search("demo-a", manifest=manifest, **options)
    assert outcome.result.status is Termination.UNSUPPORTED, outcome.result.reason
    if "allowed_edits" in options:
        assert outcome.result.reason.startswith("The requirements file cannot")
    assert not world.ran and not world.index.calls


def test_nothing_to_propose() -> None:
    packages: Packages = {"demo-a": (source("2.1"),)}
    world = World(["demo-a"], script(), packages=packages)
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.NO_REPAIR
    assert outcome.result.reason.startswith("No installable candidate")


def test_too_many_blamed_packages_end_with_a_resource_limit() -> None:
    names = [*EIGHT, "demo-i"]
    outcome = World(names, script()).search(*names)
    assert outcome.result.status is Termination.RESOURCE_LIMIT
    assert "package limit" in outcome.result.reason


def test_a_path_edits_at_most_three_packages_and_each_once() -> None:
    chain = ("demo-a", "demo-b", "demo-c", "demo-d")
    one: Packages = {name: (release("2.1"),) for name in chain}
    world = World(chain, lambda pins: failed(chain[len(pins)]), packages=one)
    outcome = world.search("demo-a")
    assert [len(pins) for pins in world.ran] == [1, 2, 3]
    # A fourth edit was needed, so not everything was tried.
    assert outcome.result.status is Termination.RESOURCE_LIMIT
    # A failure of an edited package proposes nothing new.
    world = World(chain, lambda pins: failed("demo-a", pins["demo-a"]), packages=one)
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.EXHAUSTED
    assert world.ran == [{"demo-a": "2.1"}] and outcome.result.expanded == 1


def test_the_same_input_gives_the_same_search() -> None:
    def outcome(names: Sequence[str]) -> dict[str, object]:
        world = World([*names, "other-kit"], lambda pins: failed("other-kit"))
        return world.search(*names).record()

    first = outcome(EIGHT)
    assert first == outcome(EIGHT) == outcome(EIGHT[::-1])


def suggest(*proposals: Pins, by: Any = "ai") -> Callable[..., CandidateBatch]:
    """Stand in for a strategy that proposes these constraints."""
    candidates = tuple(
        Candidate(
            SearchState(
                tuple(
                    ConstraintEdit(name, "==2.0", constraint, "suggest")
                    for name, constraint in pins.items()
                )
            ),
            by,
            "suggest",
            (WheelStatus.WHEEL,) * len(pins),
        )
        for pins in proposals
    )
    return lambda *args, **options: CandidateBatch(candidates, ())


@pytest.mark.parametrize("strategy", ["rule", "ai"])
def test_limits_and_the_oracle_rule_do_not_depend_on_the_strategy(
    strategy: str,
) -> None:
    many = [{"demo-a": f"==2.0.{number}"} for number in range(1, 31)]
    pairs = [{"demo-a": f"==3.{n}", "demo-b": "==3.0"} for n in range(3)]
    propose = suggest(*pairs, *many, by=strategy)
    world = World(["demo-a", "demo-b"], lambda pins: TESTS_FAILED)
    outcome = world.search("demo-a", propose=propose)
    assert outcome.generated == 18
    assert used(outcome) == (8, 2, 0)
    assert [len(pins) for pins in world.ran] == [1] * 8 + [2] * 2
    world = World(["demo-a", "demo-b"], script(REJECTED))
    outcome = world.search("demo-a", propose=propose)
    assert outcome.result.status is Termination.REJECTED_BY_ORACLE


def test_unsafe_proposals_are_rejected_before_any_run() -> None:
    names = ["demo-a", "demo-b", "demo-c", "demo-d"]
    for proposal in (
        {"stranger": "==1.0"},
        {"demo-a": ">=2.1"},
        {"demo-a": "==2.1rc1"},
        {"locked": "==2.1"},
        {"demo-a": "==2.0.0"},
        dict.fromkeys(names, "==2.1"),
    ):
        world = World(names, script())
        manifest = world.manifest + "locked==2.0  # keep\n"
        outcome = world.search("demo-a", propose=suggest(proposal), manifest=manifest)
        assert not world.ran and outcome.result.rejected == 1
        # Too many edits are a limit. The others are not repairs at all.
        many = len(proposal) > 3
        assert outcome.result.status is (
            Termination.RESOURCE_LIMIT if many else Termination.NO_REPAIR
        )

    state = SearchState((ConstraintEdit("demo-a", "==1.0", "==2.1", "suggest"),))
    stale = CandidateBatch((Candidate(state, "ai", "suggest"),), ())
    world = World(names, script())
    outcome = world.search("demo-a", propose=lambda *args, **options: stale)
    assert not world.ran and outcome.result.rejected == 1
    assert outcome.result.status is Termination.NO_REPAIR


@pytest.mark.parametrize("pin", ["==2.0rc1", "==2.0+cpu", "==v2.0", ">=2.0", "==2.*"])
def test_a_row_without_a_plain_stable_pin_is_never_edited(pin: str) -> None:
    world = World(["demo-a", "demo-b"], script())
    state = SearchState((ConstraintEdit("demo-b", pin, "==2.1", "suggest"),))
    batch = CandidateBatch((Candidate(state, "ai", "suggest"),), ())
    outcome = world.search(
        "demo-a",
        manifest=f"demo-a==2.0\ndemo-b{pin}\n",
        propose=lambda *args, **options: batch,
    )
    assert outcome.result.status is Termination.NO_REPAIR
    assert not world.ran and outcome.result.rejected == 1


def test_an_edited_package_is_not_edited_again_by_any_strategy() -> None:
    first = suggest({"demo-a": "==2.1"})
    state = SearchState((ConstraintEdit("demo-a", "==2.1", "==2.2", "suggest"),))
    again = CandidateBatch((Candidate(state, "ai", "suggest"),), ())
    batches = iter((first(), again))
    world = World(["demo-a", "demo-b"], script(failed("demo-b")))
    outcome = world.search("demo-a", propose=lambda *args, **options: next(batches))
    assert outcome.result.status is Termination.EXHAUSTED
    assert outcome.result.rejected == 1 and len(world.ran) == 1


@pytest.mark.parametrize(
    ("spare", "status"),
    [
        (-1, Termination.UNSUPPORTED),
        # The new pin is two characters longer.
        (1, Termination.RESOURCE_LIMIT),
        (2, Termination.VERIFIED),
    ],
)
def test_a_large_manifest_has_an_ending(spare: int, status: Termination) -> None:
    world = World(["demo-a"], script(PASSED, PASSED))
    start = "demo-a==2.0\n"
    line = "# " + "x" * 97 + "\n"
    rest = search_loop.REPLACEMENT_LIMIT - len(start) - spare
    manifest = start + line * (rest // 100) + "\n" * (rest % 100)
    outcome = world.search("demo-a", manifest=manifest)
    assert outcome.result.status is status, outcome.result.reason
    assert bool(world.ran) is (status is Termination.VERIFIED)


def test_a_follow_up_naming_too_many_packages_does_not_end_the_search() -> None:
    nine = [f"kit-{letter}" for letter in "abcdefghi"]
    crowded = RunResult(RunStatus.FAILED, "install", blamed(*nine))
    world = World(["demo-a", *nine], script(crowded, PASSED, PASSED))
    assert world.search("demo-a").result.status is Termination.VERIFIED
    world = World(["demo-a", *nine], lambda pins: crowded)
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.RESOURCE_LIMIT
    assert used(outcome) == (3, 0, 0)


@pytest.mark.parametrize("jump", [600.0, float("nan")])
def test_a_second_check_that_ends_too_late_does_not_count(jump: float) -> None:
    def result(pins: Pins) -> RunResult:
        if len(world.ran) == 2:
            world.index.clock += jump
        return PASSED

    world = World(["demo-a"], result)
    outcome = world.search("demo-a")
    assert outcome.result.status is Termination.TIMEOUT
    assert outcome.result.winner is None and outcome.patch is None
    assert outcome.passed_once is not None and used(outcome) == (1, 0, 1)
    assert "passed once, not verified" in outcome.result.reason


def test_wheel_statuses_follow_each_package(monkeypatch: pytest.MonkeyPatch) -> None:
    queued: list[Candidate] = []

    class Queue(CandidateQueue):
        def add(self, batch: CandidateBatch) -> int:
            queued.extend(batch.candidates)
            return super().add(batch)

    monkeypatch.setattr(search_loop, "CandidateQueue", Queue)
    packages: Packages = {"demo-a": (release("2.1"),), "demo-b": (source("2.1"),)}
    # In the second case the new package sorts before the parent's.
    for first, second in (("demo-a", "demo-b"), ("demo-b", "demo-a")):
        queued.clear()
        world = World(
            ["demo-a", "demo-b"],
            script(failed(second), PASSED, PASSED),
            packages=packages,
        )

        def propose(*args: Any, world: World = world, **options: Any) -> CandidateBatch:
            return world.propose(*args, wheel_only=False, **options)

        outcome = world.search(first, propose=propose)
        assert outcome.result.status is Termination.VERIFIED
        assert queued[-1].wheels == (WheelStatus.WHEEL, WheelStatus.SOURCE)


def test_a_log_is_read_whole_and_only_the_result_is_kept() -> None:
    log = RECORDED.read_bytes()
    failure = classify(log, "python")
    evidence = read_log(failure, log)
    assert evidence.failure.fully_named and len(evidence.failure.requirements) == 1
    assert evidence.sha256 == hashlib.sha256(log).hexdigest()
    assert (evidence.captured_bytes, evidence.capped) == (len(log), False)
    # The excerpt that attempts keep is too short to name the package.
    excerpt = sanitized_log(log)
    assert not read_log(failure, excerpt.encode()).failure.requirements
    record = json.dumps(evidence.record())
    assert evidence.sha256 in record and "from versions" not in record


def test_a_capped_log_is_recorded_and_not_trusted_to_be_complete() -> None:
    log = pip_log("demo-a")
    failure = classify(log, "python")
    whole = read_log(failure, log.rjust(MAX_LOG_BYTES, b"\n"))
    assert not whole.capped and whole.failure.fully_named
    for text, capped in ((log.rjust(MAX_LOG_BYTES + 1, b"\n"), False), (log, True)):
        evidence = read_log(failure, text, capped=capped)
        assert evidence.capped and evidence.record()["log_capped"] is True
        world = World(["demo-a"], script())
        outcome = world.search(baseline=evidence)
        assert outcome.result.status is Termination.UNSUPPORTED
        assert "the log was cut" in outcome.result.reason and not world.ran


def test_secrets_in_a_log_or_manifest_are_not_kept() -> None:
    # Assembled here so that no key-shaped text is stored in the repository.
    secret = "ghp_" + "a1B2" * 9
    log = pip_log("demo-a") + f"\npassword={secret}\nERROR: {secret}==2.0".encode()
    evidence = read_log(classify(log, "python"), log)
    world = World(["demo-a"], script())
    outcome = world.search(baseline=evidence)
    assert secret not in json.dumps(outcome.record()) + outcome.trace.to_json()
    outcome = world.search("demo-a", manifest=f"demo-a==2.0\n# {secret}\n")
    assert outcome.result.status is Termination.UNSUPPORTED
    assert secret not in json.dumps(outcome.record())


def retry(total: int, name: str = "demo-a") -> bytes:
    # The shape pip 25.0.1 printed for a closed local port.
    return (
        f"WARNING: Retrying (Retry(total={total}, connect=None, read=None, "
        "redirect=None, status=None)) after connection broken by "
        f"'ConnectTimeoutError()': /simple/{name}/\n"
    ).encode()


def test_an_unreachable_index_is_told_apart_from_a_missing_version() -> None:
    none = pip_log("demo-a").replace(b"2.1, 2.2", b"none")
    assert index_unreachable(retry(1) + retry(0) + none)
    # The last retry succeeded, so versions are listed.
    assert not index_unreachable(retry(0) + pip_log("demo-a"))
    assert not index_unreachable(retry(4) + none)
    assert not index_unreachable(none)
    assert index_unreachable(b"ERROR: HTTP error 503 while getting https://a.invalid")
    lost = b"HTTPSConnectionPool(host='a.invalid'): Max retries exceeded with url: /b"
    assert index_unreachable(
        b"ERROR: Could not install packages due to an OSError: " + lost
    )
    # A build script can print anything, but not as one of pip's own lines.
    assert not index_unreachable(lost)
    for text in (retry(0), none):
        inner = b"".join(b"      " + line for line in text.splitlines(True))
        other = none if text is not none else retry(0)
        assert not index_unreachable(other + b"\n" + inner)
    assert not index_unreachable(b"      ERROR: HTTP error 503 while getting https://a")
    assert not index_unreachable(b"ERROR: HTTP error 404 while getting https://a")


def test_an_index_failure_must_name_the_missing_package() -> None:
    def missing(name: str) -> bytes:
        return pip_log(name).replace(b"2.1, 2.2", b"none")

    # The retry for demo-a succeeded, and demo-b really has no such version.
    log = retry(0) + b"Collecting demo-a==2.0\n" + missing("demo-b")
    assert not index_unreachable(log)
    assert index_unreachable(retry(0, "demo-b") + log)
    assert index_unreachable(retry(0, "demo-kit") + missing("Demo_Kit"))
    assert index_unreachable((retry(0) + missing("demo-a")).replace(b"\n", b"\r\n"))
    # pip 25.0.1 words a certificate error like this, on standard output.
    certificate = (
        b"Could not fetch URL https://a.invalid:8443/simple/demo-a/: There was a "
        b"problem confirming the ssl certificate: bad certificate - skipping\n"
    )
    assert index_unreachable(missing("demo-a"), certificate)
    assert index_unreachable(certificate + missing("demo-a"))
    assert not index_unreachable(missing("demo-b"), certificate)
    for end in (b"?page=1/2", b"#top", b"?a=1#b"):
        paged = certificate.replace(b"demo-a/:", b"demo-a/" + end + b":")
        assert index_unreachable(missing("demo-a"), paged)
    assert not index_unreachable(b"", certificate + missing("demo-a"))
    # Only standard error can hold pip's errors.
    for text in (b"ERROR: HTTP error 503 while getting https://a", retry(0)):
        assert not index_unreachable(missing("demo-a"), text)


def test_limits_have_the_agreed_values() -> None:
    assert SearchLimits() == DEFAULT_LIMITS == SearchLimits(24, 6, 8, 2, 2, 3, 600)
    names = ("generated", "follow_up_reserve", "runs", "extra_runs", "checks", "edits")
    for name in names:
        for value in (0, -1, True, 1.5):
            changed: dict[str, Any] = {name: value}
            with pytest.raises(ValueError):
                replace(DEFAULT_LIMITS, **changed)
    largest = search_loop.LARGEST_COUNT
    assert replace(DEFAULT_LIMITS, runs=largest).runs == largest
    for count in (largest + 1, 10**4300):
        with pytest.raises(ValueError, match="too large"):
            replace(DEFAULT_LIMITS, runs=count)
    unusable: tuple[Any, ...] = (0, -1, True, "600", 10**400, math.inf, math.nan)
    for seconds in unusable:
        with pytest.raises(ValueError, match="wall-clock"):
            replace(DEFAULT_LIMITS, wall_seconds=seconds)
    with pytest.raises(ValueError, match="first batch"):
        replace(DEFAULT_LIMITS, generated=6)


def test_an_outcome_can_be_saved() -> None:
    world = World(["demo-a", "demo-b"], script(failed("demo-b"), PASSED, PASSED))
    outcome = world.search("demo-a")
    value = json.loads(json.dumps(outcome.record()))
    assert value["status"] == "verified"
    assert value["limits"] == {
        "generated": 24,
        "follow_up_reserve": 6,
        "runs": 8,
        "extra_runs": 2,
        "checks": 2,
        "edits": 3,
        "wall_seconds": 600,
    }
    assert value["used"] == {"normal": 2, "extra": 0, "second check": 1}
    assert value["runs"][0]["log"]["packages"] == [
        {"name": "demo-b", "specifier": "==2.0"}
    ]
    assert value["runs"][0]["edits"] == ["demo-a==2.0.1"]
    assert value["candidate"] == ["demo-a==2.0.2"]
    assert value["diff"].startswith("--- a/requirements.txt")
    assert "candidate_dependencies" in value["unknown"]


# The internal option of repair_project

NO_INDEX = retry(0, "sample-widget") + FAILED.stderr.replace(b"2.1, 2.2", b"none")

ORACLE = SuppliedValidation(
    (("python", "{oracle}/check.py"),), files=(("check.py", b"raise SystemExit(0)\n"),)
)


def repair(
    tmp_path: Path,
    docker: FakeDocker,
    manifest: bytes = b"sample-widget==2.0\n",
    **options: Any,
) -> tuple[RepairReport, Path]:
    project = tmp_path / "source"
    project.mkdir(parents=True, exist_ok=True)
    (project / MANIFEST).write_bytes(manifest)
    output = tmp_path / "output"
    settings: dict[str, Any] = {
        "executor": docker,
        "index": RepairIndex(),
        "supplied_validation": ORACLE,
        "search": DEFAULT_LIMITS,
        **options,
    }
    report = repair_project(project, TARGET, IMAGE, ALLOWED, output, **settings)
    assert (project / MANIFEST).read_bytes() == manifest
    if isinstance(docker, TimedDocker):
        # With no time left nothing is killed, but no container outlives the limit.
        assert all(
            docker.ends[name] <= docker.clock + 1e-6 for name in docker.containers
        )
    else:
        assert not docker.containers
    assert all(not path.exists() for path in docker.workspaces)
    return report, output


def test_repair_uses_the_search_only_when_asked(tmp_path: Path) -> None:
    docker = FakeDocker("2.2", oracle_results=[CommandResult(0)] * 2)
    report, output = repair(tmp_path / "new", docker)
    assert report.outcome == "repaired" and report.result.verified
    assert report.search is not None
    assert report.search.result.status is Termination.VERIFIED
    assert docker.installs == ["2.0", "2.1", "2.2", "2.2"]
    assert len(set(docker.workspaces)) == 4
    published = (output / "project" / MANIFEST).read_bytes()
    assert published == b"sample-widget==2.2\n"
    docker = FakeDocker("2.2", oracle_results=[CommandResult(0)] * 2)
    plain, _ = repair(tmp_path / "old", docker, search=None)
    assert plain.outcome == "repaired" and plain.search is None
    assert plain.attempts[1].label == "pin-1"


def test_repair_saves_the_job_time_limit(tmp_path: Path) -> None:
    docker = FakeDocker("2.1", oracle_results=[CommandResult(0)] * 2)
    report, _ = repair(tmp_path, docker, wall_seconds=300)
    assert report.search is not None
    assert report.search.limits == replace(DEFAULT_LIMITS, wall_seconds=300)


def test_repair_counts_the_baseline_time(tmp_path: Path) -> None:
    clock = [0.0]

    class SlowDocker(FakeDocker):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            if "pip" in argv:
                clock[0] += 50
            return super().__call__(argv, timeout=timeout, output_limit=output_limit)

    docker = SlowDocker("2.9")
    report, output = repair(
        tmp_path, docker, clock=lambda: clock[0], wall_seconds=150, step_timeout=60
    )
    assert report.search is not None
    assert report.search.result.status is Termination.TIMEOUT
    # The baseline used 50 seconds, so one run fits and a second does not.
    assert used(report.search) == (1, 0, 0)
    assert report.search.result.elapsed_seconds == 100
    assert report.outcome == "not_repaired" and not output.exists()


def test_repair_does_not_count_a_run_that_no_longer_fits(tmp_path: Path) -> None:
    clock = [0.0]

    class SlowIndex(RepairIndex):
        def releases(self, package: str, *, timeout: float = 15) -> tuple[Release, ...]:
            clock[0] = 1.25
            return super().releases(package, timeout=timeout)

    docker = FakeDocker("2.1")
    report, _ = repair(
        tmp_path,
        docker,
        index=SlowIndex(),
        clock=lambda: clock[0],
        wall_seconds=2,
        step_timeout=1,
    )
    assert report.search is not None
    assert report.search.result.status is Termination.TIMEOUT
    assert used(report.search) == (0, 0, 0) and docker.installs == ["2.0"]


def test_repair_stops_when_the_oracle_rejects(tmp_path: Path) -> None:
    docker = FakeDocker("2.1", oracle_results=[CommandResult(1)])
    report, output = repair(tmp_path, docker)
    assert report.outcome == "not_repaired" and not output.exists()
    assert report.reason.startswith("rejected_by_oracle")
    assert docker.installs == ["2.0", "2.1"]


def test_repair_without_an_oracle_is_published_as_limited(tmp_path: Path) -> None:
    report, output = repair(tmp_path, FakeDocker("2.1"), supplied_validation=None)
    assert report.search is not None
    assert report.search.result.status is Termination.LIMITED_VALIDATION
    assert report.search.result.winner is None
    assert report.outcome == "repaired" and report.repair_validation == "limited"
    assert report.reason.startswith("limited_validation")
    assert report.result.candidate is not None and output.exists()


@pytest.mark.parametrize(
    "baseline",
    [
        CommandResult(125, stderr=b"Docker daemon unavailable"),
        CommandResult(1, stderr=NO_INDEX),
    ],
)
def test_repair_reports_a_broken_baseline_environment(
    tmp_path: Path, baseline: CommandResult
) -> None:
    seen: list[Attempt] = []
    docker = FakeDocker(baseline=baseline)
    report, _ = repair(tmp_path, docker, on_attempt=seen.append)
    assert report.outcome == "unavailable"
    assert report.result.execution.state is JobState.UNAVAILABLE
    assert len(report.attempts) == 1 and report.search is None
    # A callback must not see a failure of the project either.
    assert report.attempts[0].state is JobState.UNAVAILABLE
    assert seen == list(report.attempts)
    lost_index = baseline.exit_code == 1
    assert ("package index" in report.reason) is lost_index


def test_repair_does_not_blame_a_candidate_for_the_index(tmp_path: Path) -> None:
    lost = CommandResult(1, stderr=NO_INDEX)
    docker = FakeDocker(candidate_results=dict.fromkeys(PINS, lost))
    report, _ = repair(tmp_path, docker)
    assert report.outcome == "unavailable"
    assert report.search is not None
    assert [run.status for run in report.search.runs] == [RunStatus.INTERRUPTED] * 4
    assert all(run.log is not None for run in report.search.runs)
    assert all(item.state is JobState.UNAVAILABLE for item in report.attempts[1:])


def test_repair_ignores_index_errors_on_standard_output(tmp_path: Path) -> None:
    baseline = CommandResult(
        1,
        stdout=b"ERROR: HTTP error 503 while getting https://a.invalid\n",
        stderr=FAILED.stderr,
    )
    docker = FakeDocker("2.1", baseline=baseline, oracle_results=[CommandResult(0)] * 2)
    assert repair(tmp_path, docker)[0].outcome == "repaired"


def test_repair_stops_at_the_deadline_of_the_job(tmp_path: Path) -> None:
    clock = [0.0]

    def finished(attempt: Attempt) -> None:
        # The callback runs before the second check is reported to the search.
        if attempt.label.endswith("-check"):
            clock[0] = 11

    docker = FakeDocker("2.1", oracle_results=[CommandResult(0)] * 2)
    report, output = repair(
        tmp_path,
        docker,
        clock=lambda: clock[0],
        deadline=10,
        step_timeout=5,
        on_attempt=finished,
    )
    assert report.search is not None
    assert report.search.result.status is Termination.TIMEOUT
    assert report.search.limits.wall_seconds == 10
    assert used(report.search) == (1, 0, 1)
    assert report.outcome == "not_repaired" and not output.exists()


class TimedDocker(FakeDocker):
    """A container ends by itself after the lifetime it was started with."""

    def __init__(self, *args: Any, **options: Any) -> None:
        super().__init__(*args, **options)
        self.clock = 0.0
        self.ends: dict[str, float] = {}

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] == "run" and "--mount" in argv:
            name = argv[argv.index("--name") + 1]
            self.ends[name] = self.clock + float(argv[-1])
        return super().__call__(argv, timeout=timeout, output_limit=output_limit)


class RandomDocker(TimedDocker):
    """Steps and cleanup take a random time and end in a random way."""

    def __init__(self, pick: random.Random) -> None:
        super().__init__()
        self.pick = pick
        # The last step each container really finished, in the order they started.
        self.truth: dict[str, tuple[str, CommandResult] | None] = {}

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        step = ""
        if argv[1] == "run" and "--mount" in argv:
            name = argv[argv.index("--name") + 1]
            self.truth[name] = None
        elif argv[1] == "exec":
            step = "install" if "pip" in argv else "oracle"
            self.oracle_results.append(CommandResult(0))
        answer = super().__call__(argv, timeout=timeout, output_limit=output_limit)
        self.oracle_results.clear()
        pick, name = self.pick, argv[2]
        if not step:
            self.clock += min(timeout, pick.choice([0, 0.2, 3]))
            return answer
        # The last one is longer than a step may take.
        cost = pick.choices([0.5, 2, 7], [8, 8, 1])[0]
        self.clock += min(cost, timeout)
        if cost > timeout:
            result = CommandResult(None, interruption="timeout")
        elif len(self.truth) == 1:
            result = FAILED
        else:
            bad = FAILED if step == "install" else CommandResult(1)
            lost = CommandResult(125, stderr=b"Docker daemon unavailable")
            result = pick.choices([CommandResult(0), bad, lost], [6, 2, 0.5])[0]
        if result.exit_code == 0:
            self.installed.add(name)
        self.truth[name] = (step, result)
        return result


def random_repair(seed: int, folder: Path) -> str:
    """Compare what a whole repair saves with what each container really did."""
    pick = random.Random(seed)
    docker = RandomDocker(pick)
    wall = pick.choice([20, 30, 45, 600])
    report, output = repair(
        folder, docker, clock=lambda: docker.clock, wall_seconds=wall, step_timeout=6
    )
    if report.search is None:
        assert report.outcome == "unavailable" and not output.exists()
        return "none"
    outcome = report.search
    check_record(outcome)
    truths = list(docker.truth.values())[1:]
    # Only a last run can end before its container starts.
    assert 0 <= len(outcome.runs) - len(truths) <= 1
    expected = {
        ("install", 1): RunStatus.FAILED,
        ("oracle", 0): RunStatus.PASSED,
        ("oracle", 1): RunStatus.REJECTED_BY_ORACLE,
    }
    unclear = {RunStatus.INTERRUPTED, RunStatus.UNAVAILABLE, RunStatus.OUT_OF_TIME}
    for item, truth in zip(outcome.runs, truths, strict=False):
        real = expected.get((truth[0], truth[1].exit_code or 0)) if truth else None
        if truth is not None and truth[1].exit_code is None:
            real = None
        # Cleaning up late must not change what a finished run said.
        assert item.status is real if real else item.status in unclear
    status = outcome.result.status
    last = outcome.runs[-1] if outcome.runs else None
    if last is not None and last.status is RunStatus.REJECTED_BY_ORACLE:
        assert status is Termination.REJECTED_BY_ORACLE
        assert outcome.passed_once is None
    # A failed second check is unstable, and a passed run is never forgotten.
    failures = {RunStatus.FAILED, RunStatus.REJECTED_BY_ORACLE}
    checks = [item for item in outcome.runs if item.kind is CHECK]
    assert [node.state.edits for node in outcome.unstable] == [
        item.edits for item in checks if item.status in failures
    ]
    if last is not None and last.status is RunStatus.PASSED:
        assert (outcome.passed_once is None) is (status is Termination.VERIFIED)
    assert (report.outcome == "repaired") is output.exists()
    if output.exists():
        assert status is Termination.VERIFIED and docker.clock < wall
    if status is Termination.VERIFIED:
        assert [item.status for item in outcome.runs[-2:]] == [RunStatus.PASSED] * 2
        assert outcome.result.elapsed_seconds < wall
    return status.value


@pytest.mark.parametrize("block", range(4))
def test_every_repair_saves_what_really_happened(tmp_path: Path, block: int) -> None:
    for seed in range(block * 40, block * 40 + 40):
        try:
            random_repair(seed, tmp_path / str(seed))
        except BaseException as error:
            error.add_note(f"seed {seed}")
            raise


# A result just before the limit, and a cleanup that ends after it.
@pytest.mark.parametrize("step", ["install", "oracle", "passed"])
@pytest.mark.parametrize("check", [False, True])
def test_a_late_cleanup_does_not_erase_a_result(
    tmp_path: Path, step: str, check: bool
) -> None:
    clock = [0.0]

    class LateDocker(FakeDocker):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
            if len(self.installs) == 2 + check:
                clock[0] = 600.031 if argv[1] == "kill" else 599
                if step == "install" and "pip" in argv:
                    return FAILED
            return result

    codes = [0, 1] if check else [1]
    if step == "passed":
        codes = [0, 0]
    docker = LateDocker("2.1", oracle_results=[CommandResult(code) for code in codes])
    report, output = repair(
        tmp_path, docker, clock=lambda: clock[0], wall_seconds=600, step_timeout=1
    )
    assert report.search is not None and not output.exists()
    outcome = report.search
    assert outcome.result.status is (
        Termination.REJECTED_BY_ORACLE if step == "oracle" else Termination.TIMEOUT
    )
    assert len(outcome.unstable) == (check and step != "passed")
    assert (outcome.passed_once is not None) is (step == "passed")


class LastStepDocker(TimedDocker):
    """The chosen command of the last container ends exactly at the limit."""

    def __init__(self, last: int, slow: str, result: CommandResult) -> None:
        super().__init__("2.1", oracle_results=[CommandResult(1)])
        self.last, self.slow, self.result = last, slow, result

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
        if len(self.installs) != self.last:
            return result
        if argv[1] == self.slow:
            self.clock = 600
        return self.result if argv[1] == "exec" else result


@pytest.mark.parametrize(
    ("result", "status"),
    [
        (FAILED, RunStatus.FAILED),
        # A step that was stopped has no result to keep.
        (CommandResult(None, interruption="timeout"), RunStatus.OUT_OF_TIME),
    ],
)
def test_a_step_that_ends_at_the_limit_keeps_only_a_real_result(
    tmp_path: Path, result: CommandResult, status: RunStatus
) -> None:
    docker = LastStepDocker(2, "exec", result)
    report, _ = repair(
        tmp_path, docker, clock=lambda: docker.clock, wall_seconds=600, step_timeout=1
    )
    assert report.search is not None
    assert report.search.result.status is Termination.TIMEOUT
    assert [item.status for item in report.search.runs] == [status]


@pytest.mark.parametrize(
    ("search", "last"), [(None, 1), (None, 2), (DEFAULT_LIMITS, 1)]
)
@pytest.mark.parametrize("slow", ["exec", "kill"])
def test_a_late_run_outside_the_search_is_still_out_of_time(
    tmp_path: Path, search: SearchLimits | None, last: int, slow: str
) -> None:
    docker = LastStepDocker(last, slow, FAILED)
    report, output = repair(
        tmp_path,
        docker,
        clock=lambda: docker.clock,
        wall_seconds=600,
        step_timeout=1,
        search=search,
    )
    assert report.outcome == "unavailable" and report.search is None
    assert len(report.attempts) == last and not output.exists()
    assert report.attempts[-1].interruption == "wall-clock budget"


def test_an_oracle_given_as_iterators_still_runs(tmp_path: Path) -> None:
    validation = SuppliedValidation(
        iter([iter(("python", "{oracle}/check.py"))]),  # type: ignore[arg-type]
        files=iter(ORACLE.files),  # type: ignore[arg-type]
    )
    assert validation == ORACLE
    with pytest.raises(ValueError, match="argument lists"):
        SuppliedValidation(iter(()))  # type: ignore[arg-type]
    docker = FakeDocker("2.1", oracle_results=[CommandResult(0)] * 2)
    report, _ = repair(tmp_path, docker, supplied_validation=validation)
    assert report.outcome == "repaired" and len(docker.oracle_runs) == 2


@pytest.mark.parametrize("search", [None, DEFAULT_LIMITS])
@pytest.mark.parametrize("staged", [(), iter(())])
def test_an_oracle_without_a_command_verifies_nothing(
    tmp_path: Path, search: SearchLimits | None, staged: Any
) -> None:
    class Empty(SuppliedValidation):
        def stage(self, workspace: Path) -> Any:
            return staged

    report, output = repair(
        tmp_path,
        FakeDocker("2.1"),
        supplied_validation=Empty(ORACLE.commands),
        search=search,
    )
    assert report.outcome == "unavailable" and not report.result.verified
    assert report.attempts[-1].logs == "The supplied oracle has no command to run"
    assert not output.exists()


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_the_published_file_is_the_recorded_patch(
    tmp_path: Path, ending: bytes
) -> None:
    lines = (b"sample-widget==2.0", b"other-kit==1.0", b"")
    docker = FakeDocker("2.1", oracle_results=[CommandResult(0)] * 2)
    report, output = repair(tmp_path, docker, manifest=ending.join(lines))
    assert report.outcome == "repaired"
    assert report.search is not None and report.search.patch is not None
    published = (output / "project" / MANIFEST).read_bytes()
    assert published == report.search.patch.updated_text.encode()
    assert published == ending.join((b"sample-widget==2.1", *lines[1:]))


def test_repair_does_not_save_a_candidate_log(tmp_path: Path) -> None:
    marker = "synthetic-marker"
    log = CommandResult(1, stdout=marker.encode() + b"\n", stderr=FAILED.stderr)
    docker = FakeDocker(candidate_results=dict.fromkeys(PINS, log))
    report, _ = repair(tmp_path, docker)
    assert report.search is not None and len(report.search.runs) == 4
    assert all(run.log is not None for run in report.search.runs)
    assert marker not in repr(report.search.record()) + report.search.trace.to_json()
    assert marker not in repr(report.search.runs)


def test_repair_does_not_count_visible_tests_as_an_oracle(tmp_path: Path) -> None:
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "pytest.ini").write_bytes(b"[pytest]\n")
    docker = FakeDocker("2.1")
    report, output = repair(tmp_path, docker, supplied_validation=None)
    assert len(docker.tests) == 2
    assert report.search is not None
    assert report.search.result.status is Termination.LIMITED_VALIDATION
    assert report.repair_validation == "limited" and output.exists()


def test_the_cap_covers_both_streams_together(tmp_path: Path) -> None:
    full = b"x\n" * (STEP_OUTPUT_LIMIT // 2)
    for size in (STEP_OUTPUT_LIMIT, 1000, 0):
        errors = full[:size] + FAILED.stderr
        cut = CommandResult(1, full, errors[-STEP_OUTPUT_LIMIT:])
        docker = FakeDocker(
            "2.1", baseline=cut, candidate_results={"2.1": CommandResult(0)}
        )
        seen: list[LogEvidence] = []

        def keep(*args: Any, seen: list[LogEvidence] = seen, **options: Any) -> Any:
            seen.append(args[1])
            return search_repair(*args, **options)

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr("reproproof.repair.search_repair", keep)
            repair(tmp_path / str(size), docker)
        (evidence,) = seen
        assert evidence.capped
        assert STEP_OUTPUT_LIMIT - 2 <= evidence.captured_bytes <= STEP_OUTPUT_LIMIT
        # Standard error is kept first, so the package is still named.
        assert evidence.failure.requirements
    # Text outside the cap is not used to find an index failure either.
    certificate = (
        b"\nCould not fetch URL https://a.invalid/simple/sample-widget/: There was a "
        b"problem confirming the ssl certificate: bad certificate - skipping\n"
    )
    missing = FAILED.stderr.replace(b"2.1, 2.2", b"none")
    for errors, outcome in (
        (missing, "unavailable"),
        (missing.rjust(STEP_OUTPUT_LIMIT, b"\n"), "not_repaired"),
        # Exactly full, so there is no room at all for standard output.
        (missing.rjust(STEP_OUTPUT_LIMIT - 1, b"\n"), "not_repaired"),
    ):
        docker = FakeDocker(baseline=CommandResult(1, certificate, errors))
        project = tmp_path / f"{outcome}-{len(errors)}"
        assert repair(project, docker)[0].outcome == outcome
    # Standard output that is cut only here loses its partial line too.
    errors = missing.rjust(STEP_OUTPUT_LIMIT // 2, b"\n")
    room = STEP_OUTPUT_LIMIT - 1 - len(errors)
    inner = b"      " + certificate[1:]
    output = inner + b"\n" * (room - len(certificate) + 1)
    docker = FakeDocker(baseline=CommandResult(1, output, errors))
    assert repair(tmp_path / "output", docker)[0].outcome == "not_repaired"
    # A cut exactly between two lines loses nothing.
    for start in (b"\n", b"x\n", b"xx\n"):
        first = retry(0, "sample-widget")
        rest = STEP_OUTPUT_LIMIT - len(start) - len(first) - len(missing)
        errors = start + first + b"\n" * rest + missing
        docker = FakeDocker(baseline=CommandResult(1, b"", errors))
        report, _ = repair(tmp_path / f"whole-{len(start)}", docker)
        assert report.outcome == "unavailable"
    # Cutting off the indentation does not make a message one of pip's own.
    message = b"ERROR: HTTP error 503 while getting https://a.invalid\n"
    for extra in (0, 1, 2, 9):
        rest = STEP_OUTPUT_LIMIT - len(message) - len(FAILED.stderr) - extra
        errors = b" " * extra + message + b"\n" * rest + FAILED.stderr
        docker = FakeDocker(baseline=CommandResult(1, b"", errors))
        report, _ = repair(tmp_path / f"cut-{extra}", docker)
        assert report.outcome == "not_repaired"
    log = pip_log("demo-a").rjust(2 * MAX_LOG_BYTES, b"\n")
    assert read_log(classify(log, "python"), log).captured_bytes == MAX_LOG_BYTES


@pytest.mark.parametrize(
    ("oracle", "installs", "ends"),
    [
        # An oracle that cannot run could not confirm another candidate either.
        ([CommandResult(None, interruption="timeout")], CommandResult(0), True),
        ([], OSError("synthetic missing Docker executable"), True),
        ([], CommandResult(125, stderr=b"Docker daemon unavailable"), False),
    ],
)
def test_repair_stops_when_the_environment_is_lost(
    tmp_path: Path,
    oracle: list[CommandResult | OSError],
    installs: CommandResult | OSError,
    ends: bool,
) -> None:
    results = dict.fromkeys(PINS, installs)
    docker = FakeDocker(candidate_results=results, oracle_results=oracle)
    report, _ = repair(tmp_path, docker)
    assert report.outcome == "unavailable"
    assert report.search is not None
    assert used(report.search) == (1 if ends else 4, 0, 0)


def test_repair_reports_a_run_cut_off_by_the_time_limit(tmp_path: Path) -> None:
    clock = [0.0]

    class SlowDocker(FakeDocker):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            if "pip" in argv:
                # The candidate's install leaves too little for its oracle.
                clock[0] += 80 if self.installs else 10
            return super().__call__(argv, timeout=timeout, output_limit=output_limit)

    docker = SlowDocker("2.1", oracle_results=[CommandResult(0)] * 2)
    report, _ = repair(
        tmp_path, docker, clock=lambda: clock[0], wall_seconds=100, step_timeout=60
    )
    assert report.search is not None
    assert [run.status for run in report.search.runs] == [RunStatus.OUT_OF_TIME]
    assert report.search.result.status is Termination.TIMEOUT


@pytest.mark.parametrize("policy", ["wheel-only", "allow-source"])
def test_repair_passes_the_install_policy_on(tmp_path: Path, policy: str) -> None:
    class SourceIndex(RepairIndex):
        def releases(self, package: str, *, timeout: float = 15) -> tuple[Release, ...]:
            return (source("2.1"),)

    docker = FakeDocker("2.1", oracle_results=[CommandResult(0)] * 2)
    report, _ = repair(tmp_path, docker, index=SourceIndex(), install_policy=policy)
    assert report.search is not None
    assert report.search.result.status is (
        Termination.VERIFIED if policy == "allow-source" else Termination.NO_REPAIR
    )


@pytest.mark.parametrize(
    ("name", "data"),
    [
        (
            "pyproject.toml",
            b'[project]\nname="demo"\nversion="1"\ndependencies=["sample-widget==2.0"]\n',
        ),
        (MANIFEST, b"sample-widget==2.0\n# \xff\n"),
    ],
)
def test_repair_does_not_search_other_manifests(
    tmp_path: Path, name: str, data: bytes
) -> None:
    project = tmp_path / "source"
    project.mkdir()
    (project / name).write_bytes(data)
    # Lets the project be recognised when its requirements cannot be read.
    (project / "pytest.ini").write_bytes(b"[pytest]\n")

    class AnyDocker(FakeDocker):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            if "pip" in argv:
                return FAILED
            return super().__call__(argv, timeout=timeout, output_limit=output_limit)

    report = repair_project(
        project,
        TARGET,
        IMAGE,
        (name,),
        tmp_path / "output",
        executor=AnyDocker(),
        index=RepairIndex(),
        search=DEFAULT_LIMITS,
    )
    assert report.outcome == "not_repaired"
    assert report.reason.startswith("unsupported: The requirements file cannot")
    assert (project / name).read_bytes() == data


def test_repair_reads_the_whole_captured_log(tmp_path: Path) -> None:
    many = b", ".join(b"1.%d" % number for number in range(200))
    long = CommandResult(1, stderr=FAILED.stderr.replace(b"2.1, 2.2", many))
    docker = FakeDocker("2.1", baseline=long, oracle_results=[CommandResult(0)] * 2)
    report, _ = repair(tmp_path / "long", docker)
    assert report.outcome == "repaired"
    size = STEP_OUTPUT_LIMIT - len(FAILED.stderr)
    cut = CommandResult(1, stdout=b"\n" * size, stderr=FAILED.stderr)
    report, _ = repair(tmp_path / "cut", FakeDocker("2.1", baseline=cut))
    assert report.reason.startswith("unsupported")
    assert "the log was cut" in report.reason


def test_the_gate_cases_need_no_dependency_data_or_line_fallback() -> None:
    recorded = 0
    folders = sorted(Path("benchmarks/cases").glob("py-*-repair"))
    assert len(folders) == 3
    for folder in folders:
        manifest = (folder / "project" / MANIFEST).read_text(encoding="utf-8")
        name, _, version = manifest.strip().partition("==")
        real = RECORDED.read_bytes()
        own = f"{name}=={version}".encode() in real
        recorded += own
        # SYNTHETIC unless it is the case's own log: a made-up log with the name
        # filled in. It shows the shape only and is no evidence for G2.
        log = real if own else pip_log(name, version)
        evidence = read_log(classify(log, "python"), log)
        newer = f"{int(version.split('.')[0]) + 1}.0"
        packages: Packages = {name: (release(newer),)}
        world = World([name], script(PASSED, PASSED), packages=packages)
        outcome = world.search(baseline=evidence, manifest=manifest)
        assert outcome.result.status is Termination.VERIFIED, folder.name
    assert recorded == 1


# All candidates for the three gate cases, in the order in which they are tried.
GATE_CANDIDATES = [
    ["3.11.0", "3.11.1", "3.11.2"],
    ["1.4.2", "1.5.0", "1.6.0"],
    ["6.1.1", "6.1.0", "6.0.0"],
]


def only(name: str, version: str) -> Callable[[Pins], RunResult]:
    """Let one version pass, and let the install of every other one fail."""
    return lambda pins: PASSED if pins == {name: version} else failed(name, pins[name])


def test_the_real_logs_of_the_gate_cases_act_like_the_synthetic_ones() -> None:
    logs = [path.read_bytes() for path in RECORDED.parent.glob("real-wheel-only-*.log")]
    folders = sorted(Path("benchmarks/cases").glob("py-*-repair"))
    # The places in the shared list. The last two have fewer installable versions.
    every = zip(folders, GATE_CANDIDATES, (18, 14, 11), strict=True)
    for folder, expected, places in every:
        manifest = (folder / "project" / MANIFEST).read_text(encoding="utf-8")
        name, _, version = manifest.strip().partition("==")
        own = f"requirement {name}=={version} (from versions: ".encode()
        real = [log for log in logs if own in log]
        assert len(real) == 1, folder.name
        # The versions that pip itself listed on the target.
        listed = real[0].partition(own)[2].partition(b")")[0].decode().split(", ")
        packages: Packages = {name: tuple(map(release, listed))}
        for log in (real[0], pip_log(name, version)):
            evidence = read_log(classify(log, "python"), log)
            failure = evidence.failure
            assert failure.precision == "exact" and failure.fully_named
            assert [item.package for item in failure.requirements] == [name]
            # Every candidate but the last fails, so that all of them are tried.
            world = World([name], only(name, expected[-1]), packages=packages)
            outcome = world.search(baseline=evidence, manifest=manifest)
            assert [pins[name] for pins in world.ran] == [*expected, expected[-1]]
            assert outcome.result.status is Termination.VERIFIED, folder.name
            # The nearest three of a longer list. The first one passed in the live runs.
            assert outcome.generated == places
        receipt = Path("docs/evidence/g2") / folder.name / "report.json"
        live = json.loads(receipt.read_bytes())["search"]["candidate"]
        assert live == [f"{name}=={expected[0]}"]


@pytest.mark.parametrize("room", range(1, 16))
def test_a_full_trace_does_not_change_a_finished_result(
    room: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    for results in (
        [PASSED, REJECTED],
        [REJECTED],
        [PASSED, TESTS_FAILED, PASSED, PASSED],
        [TESTS_FAILED, UNAVAILABLE],
    ):
        monkeypatch.setattr(search_loop, "TRACE_LIMIT", 1024)
        expected = World(["demo-a"], script(*results)).search("demo-a")
        monkeypatch.setattr(search_loop, "TRACE_LIMIT", room)
        outcome = World(["demo-a"], script(*results)).search("demo-a")
        assert len(outcome.trace.entries) <= room
        if not outcome.runs:
            # The trace was full before anything ran.
            assert outcome.result.status is Termination.RESOURCE_LIMIT and room < 4
            continue
        assert outcome.result.status is expected.result.status
        assert [run.status for run in outcome.runs] == [
            run.status for run in expected.runs
        ]
        assert len(outcome.unstable) == len(expected.unstable)
        assert (outcome.passed_once is None) is (expected.passed_once is None)
        check_record(outcome)


def test_a_step_time_out_is_not_the_end_of_the_search(tmp_path: Path) -> None:
    stopped = CommandResult(None, interruption="timeout")
    docker = FakeDocker(
        "2.2",
        candidate_results={"2.1": stopped},
        oracle_results=[CommandResult(0)] * 2,
    )
    report, _ = repair(tmp_path, docker)
    assert report.search is not None and report.outcome == "repaired"
    assert report.search.result.status is Termination.VERIFIED
    assert [run.status for run in report.search.runs] == [
        RunStatus.INTERRUPTED,
        RunStatus.PASSED,
        RunStatus.PASSED,
    ]
