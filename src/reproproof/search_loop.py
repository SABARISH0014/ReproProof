"""Bounded search for a repair that passes two clean runs.

The loop is shared by every strategy. A strategy only proposes candidates: the
limits, the order, the oracle rule and the second check are the same for all.
"""

import hashlib
import math
import re
import time
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Callable, Collection
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from fractions import Fraction
from typing import Protocol

from packaging.version import Version

from reproproof.adapters.python import ManifestParseError
from reproproof.classifier import (
    MAX_LOG_BYTES,
    FailureCategory,
    FailureClassification,
    redact,
)
from reproproof.contracts import EnvironmentProfile, RepairCandidate, TargetSpec
from reproproof.dependency_graph import DependencyGraph, GraphInputError, build_graph
from reproproof.failure_targets import (
    FailureEvidence,
    RepairTargets,
    TargetStatus,
    extract_failure_evidence,
    repair_targets,
)
from reproproof.fixed_versions import limited_packages
from reproproof.python_candidates import STABLE, CandidateRefused
from reproproof.python_index import IndexErrorResponse
from reproproof.requirements_files import OTHER_LINE_ENDS, pip_decodes_differently
from reproproof.search_candidates import (
    MAX_PACKAGES,
    PIN,
    CandidateBatch,
    UnknownData,
    UnverifiedTarget,
)
from reproproof.search_control import (
    Budget,
    BudgetExceeded,
    CapacityExceeded,
    Exhaustion,
    Meter,
    Visited,
    require_duration,
    require_positive_count,
)
from reproproof.search_patch import (
    DESTINATION,
    PatchLineEndingError,
    RecordedPatch,
    record_patch,
)
from reproproof.search_profile import (
    ProfileRefused,
    TargetFacts,
    apply_facts,
    target_facts,
)
from reproproof.search_score import CandidateQueue, QueuedCandidate, score_edits
from reproproof.search_state import ConstraintEdit, SearchState, StateKey
from reproproof.search_structures import (
    Candidate,
    SearchNode,
    SearchResult,
    Termination,
    WheelStatus,
)
from reproproof.search_trace import Action, Reason, Rejection, SearchTrace

TRACE_LIMIT = 1024
# Far above any useful limit, and small enough to print and count with.
LARGEST_COUNT = 1_000_000
# The largest replacement text the v1 contract accepts.
REPLACEMENT_LIMIT = 1_048_576
# Only lines pip writes itself. Output of a build script is indented further.
MISSING = re.compile(
    rb"^ {0,4}ERROR: Could not find a version that satisfies the requirement "
    rb"([A-Za-z0-9][A-Za-z0-9._-]*)[^\r\n]*\(from versions: none\)",
    re.MULTILINE,
)
LAST_RETRY = re.compile(
    rb"^ {0,4}WARNING: Retrying \(Retry\(total=0\b([^\r\n]*)", re.MULTILINE
)
# pip writes this one to standard output.
BAD_CERTIFICATE = re.compile(
    rb"^ {0,4}Could not fetch URL (\S+): There was a problem confirming the ssl "
    rb"certificate: ",
    re.MULTILINE,
)
# These end the install, whatever package they are about.
DOWNLOAD_FAILURE = re.compile(
    rb"^ {0,4}ERROR: (?:HTTP error 5\d\d while getting"
    rb"|Could not install packages due to an OSError: [^\r\n]*"
    rb"Max retries exceeded with url)",
    re.MULTILINE,
)


@dataclass(frozen=True)
class SearchLimits:
    """The same limits apply to the rule, AI and hybrid strategies."""

    # Candidates for the whole search, not for each batch.
    generated: int = 24
    # Part of `generated` that the first batch cannot use.
    follow_up_reserve: int = 6
    runs: int = 8
    # Used after `runs`, only for candidates that edit two or more packages.
    extra_runs: int = 2
    # Second clean runs. They are never taken from `runs` or `extra_runs`.
    checks: int = 2
    edits: int = 3
    # The baseline counts towards the time, but not towards any run limit.
    wall_seconds: float = 600

    def __post_init__(self) -> None:
        for value in (
            self.generated,
            self.follow_up_reserve,
            self.runs,
            self.extra_runs,
            self.checks,
            self.edits,
        ):
            require_positive_count(value)
            if value > LARGEST_COUNT:
                raise ValueError("The search limit is too large")
        if self.follow_up_reserve >= self.generated:
            raise ValueError("The first batch needs room for at least one candidate")
        try:
            valid = (
                type(self.wall_seconds) in (int, float)
                and math.isfinite(self.wall_seconds)
                and self.wall_seconds > 0
            )
        except OverflowError:
            # An integer too large to compare with a clock.
            valid = False
        if not valid:
            raise ValueError("Expected a positive finite wall-clock limit")


DEFAULT_LIMITS = SearchLimits()


@dataclass(frozen=True)
class LogEvidence:
    """What was read from one failed install log. The log itself is not kept."""

    # Not printed: its names come from the log, and an error report shows local values.
    failure: FailureEvidence = field(repr=False)
    rule_id: str
    # SHA-256 of the output that was read: standard output, a newline, standard
    # error, and of that at most the last MAX_LOG_BYTES.
    sha256: str
    captured_bytes: int
    # The start of the output may be missing.
    capped: bool

    def record(self) -> dict[str, object]:
        return {
            "category": self.failure.category,
            "rule_id": self.rule_id,
            "packages": [
                {"name": item.package, "specifier": item.specifier}
                for item in self.failure.requirements
            ],
            "precision": self.failure.precision,
            "fully_named": self.failure.fully_named,
            "log_sha256": self.sha256,
            "log_bytes": self.captured_bytes,
            "log_capped": self.capped,
        }


def read_log(
    failure: FailureClassification,
    log: bytes,
    *,
    capped: bool = False,
    limited: bool = False,
) -> LogEvidence:
    """Read an untrusted log. Only bounded and redacted requirements are kept.

    `limited` says that an upper limit had a part in the failure, or that this is unclear.
    The names in it then prove nothing about the project, so none is kept.
    """
    capped = capped or len(log) > MAX_LOG_BYTES
    evidence = extract_failure_evidence(failure, log)
    if capped:
        # A line that names another package may be in the missing part.
        evidence = replace(evidence, fully_named=False)
    if limited:
        evidence = replace(
            evidence, requirements=(), precision="unknown", fully_named=False
        )
    log = log[-MAX_LOG_BYTES:]
    return LogEvidence(
        evidence, failure.rule_id, hashlib.sha256(log).hexdigest(), len(log), capped
    )


def _package(url: bytes) -> bytes:
    """Return the normalized package name at the end of an index page's address."""
    path = re.split(rb"[?#]", url.strip(), maxsplit=1)[0]
    name = path.rstrip(b"/").rpartition(b"/")[2]
    return re.sub(rb"[-_.]+", b"-", name).lower()


def index_unreachable(
    errors: bytes, output: bytes = b"", *, limited: bool = False
) -> bool:
    """Tell whether pip gave up on its index, which looks like a missing version.

    `errors` is pip's standard error and `output` its standard output. `limited` says that
    an upper limit had a part in a conflict. pip reports a package that has a limit and no
    versions only in this way, never as a missing version.
    """
    if DOWNLOAD_FAILURE.search(errors):
        return True
    # A last retry can still succeed, so the same package must have no versions.
    lost = {_package(rest.rpartition(b": ")[2]) for rest in LAST_RETRY.findall(errors)}
    for stream in (errors, output):
        lost.update(map(_package, BAD_CERTIFICATE.findall(stream)))
    names = MISSING.findall(errors)
    if limited:
        listed = limited_packages(output, errors)
        if listed is None:
            # Nobody can say which package the conflict is about.
            return bool(lost)
        names += listed
    return any(_package(name) in lost for name in names)


class RunStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    REJECTED_BY_ORACLE = "rejected_by_oracle"
    # This run says nothing about the candidate, but another one may work.
    INTERRUPTED = "interrupted"
    OUT_OF_TIME = "out_of_time"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    step: str = "install"
    # Set only for a failed install.
    log: LogEvidence | None = None


class RunKind(StrEnum):
    NORMAL = "normal"
    EXTRA = "extra"
    CHECK = "second check"


@dataclass(frozen=True)
class RunRecord:
    label: str
    kind: RunKind
    edits: tuple[ConstraintEdit, ...]
    status: RunStatus
    step: str
    seconds: float
    log: LogEvidence | None

    def record(self) -> dict[str, object]:
        return {
            "label": self.label,
            "kind": self.kind.value,
            "edits": [edit.package + edit.to_constraint for edit in self.edits],
            "status": self.status.value,
            "step": self.step,
            "seconds": self.seconds,
            "log": self.log.record() if self.log is not None else None,
        }


class Runner(Protocol):
    """Run one candidate in a clean container."""

    def __call__(self, candidate: RepairCandidate, label: str) -> RunResult: ...


@dataclass(frozen=True)
class FailureContext:
    """Everything about one failed install that a strategy may need."""

    targets: RepairTargets
    graph: DependencyGraph
    log: LogEvidence
    # Packages that this candidate already changed.
    edited: frozenset[str]
    timeout: float
    # The changes behind this failure. Empty for the failure of the original project.
    edits: tuple[ConstraintEdit, ...] = ()
    # Every run that failed until now, oldest first. Its names can come from a log.
    failed: tuple[RunRecord, ...] = field(default=(), repr=False)
    # Packages and versions that were already tested here. One that still waits is not
    # among them, so the AI can suggest it again.
    known: frozenset[tuple[str, str]] = frozenset()

    def __repr__(self) -> str:
        """Leave out the names, so that no error report shows them."""
        return f"{type(self).__name__}(<{len(self.targets.rows)} rows>)"


class ContextProposer(ABC):
    """A strategy that needs more than `Proposer` gives, such as the AI."""

    @abstractmethod
    def check_log(self, log: LogEvidence) -> None:
        """Look at every failed install, also at those that nobody asks about.

        An exception ends the search, before anything else runs.
        """

    @abstractmethod
    def propose(self, context: FailureContext) -> CandidateBatch: ...

    def has_untested(self, tested: frozenset[tuple[str, str]]) -> bool:
        """Whether a version for the original failure was offered, but never tested."""
        return False


class StrategyStopped(Exception):
    """The strategy could not propose anything, for a reason of its own.

    `final` means that no other strategy may take over, because that would hide it.
    """

    # The package index had already failed for a package when the strategy stopped.
    index_failed = False

    def __init__(
        self, status: Termination, reason: str, *, final: bool = False
    ) -> None:
        if status not in (
            Termination.UNSUPPORTED,
            Termination.RESOURCE_LIMIT,
            Termination.INFRASTRUCTURE_UNAVAILABLE,
        ):
            raise ValueError("A strategy cannot end a search in this way")
        self.status = status
        self.reason = reason
        self.final = final
        super().__init__(reason)


class Proposer(Protocol):
    """Propose edits of the given graph's rows. This is the strategy."""

    def __call__(
        self,
        targets: RepairTargets,
        graph: DependencyGraph,
        category: FailureCategory,
        *,
        timeout: float,
        trace: SearchTrace,
    ) -> CandidateBatch: ...


@dataclass(frozen=True)
class SearchOutcome:
    result: SearchResult
    limits: SearchLimits
    runs: tuple[RunRecord, ...]
    generated: int
    trace: SearchTrace
    # The candidate that ended the search. Only a verified result vouches for it.
    candidate: SearchNode | None = None
    # Passed the first run and failed the second.
    unstable: tuple[SearchNode, ...] = ()
    # Passed the first run and had no complete second one.
    passed_once: SearchNode | None = None
    # Set only if two clean runs passed.
    patch: RecordedPatch | None = None
    # What the candidates were not checked against.
    unknown: tuple[str, ...] = ()

    def used(self, kind: RunKind) -> int:
        return sum(run.kind is kind for run in self.runs)

    def record(self) -> dict[str, object]:
        """Return JSON-ready values for a report."""

        def pins(node: SearchNode | None) -> list[str] | None:
            if node is None:
                return None
            return [edit.package + edit.to_constraint for edit in node.state.edits]

        return {
            "status": self.result.status.value,
            "reason": self.result.reason,
            "elapsed_seconds": self.result.elapsed_seconds,
            "limits": asdict(self.limits),
            "generated": self.generated,
            "used": {kind.value: self.used(kind) for kind in RunKind},
            "runs": [run.record() for run in self.runs],
            "candidate": pins(self.candidate),
            "unstable": [pins(node) for node in self.unstable],
            "passed_once": pins(self.passed_once),
            "diff": self.patch.diff if self.patch is not None else None,
            "unknown": list(self.unknown),
        }


# Why an expansion queued nothing, although the failure names a line to edit.
NO_ROOM = "a limit left no candidate"


class _Ended(Exception):
    def __init__(self, status: Termination, reason: str) -> None:
        self.status = status
        self.reason = reason
        super().__init__(reason)


def _statuses(item: Candidate | QueuedCandidate) -> dict[str, WheelStatus]:
    names = (edit.package for edit in item.state.edits)
    return dict(zip(names, item.wheels, strict=True))


def _shared_order(item: Candidate) -> tuple[bool, Fraction, StateKey]:
    """Sort as the queue does. What cannot be scored is refused later, and comes last."""
    try:
        cost = score_edits(item.state.edits, tuple(_statuses(item).values())).cost
    except ValueError:
        return True, Fraction(0), item.state.key
    return False, cost, item.state.key


class _Search:
    def __init__(
        self,
        manifest: str,
        *,
        target: TargetSpec,
        profile: EnvironmentProfile | None,
        allowed_edits: Collection[str],
        run: Runner,
        propose: Proposer | ContextProposer,
        has_oracle: bool,
        limits: SearchLimits,
        run_seconds: float,
        cancelled: Callable[[], bool],
        now: Callable[[], float],
        started: float | None,
    ) -> None:
        self.manifest = manifest
        self.target = target
        self.profile = profile
        self.allowed_edits = allowed_edits
        self.run_candidate = run
        self.propose = propose
        self.has_oracle = has_oracle
        self.limits = limits
        # NaN or a negative number would let every run start.
        require_duration(run_seconds)
        self.run_seconds = run_seconds
        self.cancelled = cancelled
        self.budget = Budget(
            limits.generated,
            limits.runs + limits.extra_runs,
            limits.edits,
            limits.wall_seconds,
        )
        self.meter = Meter(self.budget, now, started=started)
        self.trace = SearchTrace(TRACE_LIMIT)
        self.queue = CandidateQueue(limits.generated, trace=self.trace)
        # The queue owns its own list. The extra place is for the root.
        self.visited = Visited(limits.generated + 1)
        self.root = SearchNode((), visited=self.visited, budget=self.budget)
        self.paths: dict[StateKey, tuple[SearchNode, tuple[ConstraintEdit, ...]]] = {}
        # The wheel status of each edit, for candidates built on this one.
        self.wheels: dict[StateKey, dict[str, WheelStatus]] = {self.root.state.key: {}}
        self.facts: TargetFacts | None = None
        self.runs: list[RunRecord] = []
        self.used: Counter[RunKind] = Counter()
        self.unstable: list[SearchNode] = []
        self.unknown: set[str] = set()
        self.candidate: SearchNode | None = None
        self.passed_once: SearchNode | None = None
        self.patch: RecordedPatch | None = None
        self.expanded = self.rejected = self.validated = 0
        # Something was left out because of a limit, so not everything was tried.
        self.limited = False
        self.index_failed = False
        # The strategy proposed something, but the index told it nothing about a package.
        self.index_incomplete = False
        # Why the strategy could not be asked about a follow-up edit.
        self.strategy_stopped: str | None = None
        # The limit that ended the work of the strategy.
        self.strategy_limit: str | None = None
        # How many failed runs the strategy knew when it was last asked about the original.
        self.answered = 0
        # The same for the last answer about a changed project.
        self.followed = 0
        # When the AI suggested each candidate last: the answer, and the place in it.
        # The newest answer has the smallest number.
        self.suggested: dict[StateKey, tuple[int, int]] = {}
        self.nothing_new = False

    def check_time(self) -> None:
        # Time is reported before any other limit.
        if self.meter.exhausted() is Exhaustion.TIME:
            raise BudgetExceeded(Exhaustion.TIME)

    def note(self, action: Action, reason: Reason, detail: str) -> None:
        """Add to the trace. A full trace must not change how the search ends."""
        with suppress(CapacityExceeded):
            self.trace.append(action, reason, detail)

    def reject(self, reason: Rejection) -> None:
        self.rejected += 1
        self.note(Action.REJECTED, reason.reason, reason.detail)

    # Candidates

    def lift(
        self, parent: SearchNode, proposal: Candidate, graph: DependencyGraph
    ) -> Candidate | None:
        """Add the proposed edits to the parent's, or refuse the proposal."""
        rows = {row.name: row for row in graph.manifest_rows if row.editable}
        edited = {edit.package for edit in parent.state.edits}
        for edit in proposal.state.edits:
            row = rows.get(edit.package)
            pin = PIN.fullmatch(edit.to_constraint)
            old = PIN.fullmatch(edit.from_constraint)
            if row is None or edit.package in edited:
                self.reject(Rejection(Reason.NOT_ALLOWED, "package is not editable"))
                return None
            if (
                row.specifier != edit.from_constraint
                or pin is None
                or old is None
                or not STABLE.fullmatch(pin[1])
                or not STABLE.fullmatch(old[1])
                # Another spelling of the same version changes nothing.
                or Version(pin[1]) == Version(old[1])
            ):
                self.reject(Rejection(Reason.CONSTRAINT, "not a change of the pin"))
                return None
        if len(edited) + len(proposal.state.edits) > self.limits.edits:
            self.limited = True
            self.reject(Rejection(Reason.DEPTH_LIMIT, "too many packages edited"))
            return None
        statuses = self.wheels[parent.state.key] | _statuses(proposal)
        state = SearchState(parent.state.edits + proposal.state.edits)
        try:
            state.to_candidate(self.manifest, candidate_id="lift")
        except ValueError:
            # For example, the edited text is longer than the contract allows.
            self.limited = True
            self.reject(Rejection(Reason.BUDGET, "the edited file is not allowed"))
            return None
        return Candidate(
            state,
            proposal.source,
            proposal.source_rule,
            tuple(statuses[edit.package] for edit in state.edits),
        )

    def expand(self, node: SearchNode, log: LogEvidence, cap: int) -> str:
        """Queue edits for the packages a failed install names.

        Return why nothing was queued, or an empty text.
        """
        assert self.facts is not None
        self.check_time()
        text = self.manifest
        if node.parent is not None:
            edits = node.state.to_candidate(text, candidate_id="expand").edits
            assert edits[0].replacement is not None
            text = edits[0].replacement
        graph = apply_facts(
            build_graph(text, {}, allowed_edits=tuple(self.allowed_edits)),
            self.facts,
            check_time=self.check_time,
        ).graph
        targets = repair_targets(
            log.failure, graph, tuple(self.allowed_edits), trace=self.trace
        )
        if (
            targets.status is TargetStatus.TARGETS_FOUND
            and len(log.failure.packages) > MAX_PACKAGES
        ):
            # Before any strategy, so that all of them refuse the same failures. Packages
            # that cannot be changed, or were changed already, count as named too.
            raise CapacityExceeded("Candidate package limit reached")
        edited = {edit.package for edit in node.state.edits}
        rows = tuple(row for row in targets.rows if row.name not in edited)
        if targets.status is not TargetStatus.TARGETS_FOUND:
            capped = ", the log was cut" if log.capped else ""
            return f"no line to edit: {targets.status.value}{capped}"
        if not rows:
            return "the failure names only packages already edited"
        if not any(PIN.fullmatch(row.specifier) for row in rows):
            return "no line to edit: not a plain == pin"
        if len(edited) >= self.limits.edits:
            self.limited = True
            self.reject(Rejection(Reason.DEPTH_LIMIT, "too many packages edited"))
            return "too many packages edited"
        if self.meter.generated >= cap:
            # No candidate could be used, so do not ask the index either.
            self.limited = True
            self.reject(Rejection(Reason.BUDGET, "no candidate left to generate"))
            return NO_ROOM
        if isinstance(self.propose, ContextProposer) and not self.runs_left:
            # No answer could be tested, so do not ask the AI either.
            self.limited = True
            return NO_ROOM
        # Building the graph takes time too, so this check comes last.
        left = self.limits.wall_seconds - self.meter.begin()
        self.expanded += 1
        targets = replace(targets, rows=rows)
        try:
            if isinstance(self.propose, ContextProposer):
                batch = self.propose.propose(
                    FailureContext(
                        targets,
                        graph,
                        log,
                        frozenset(edited),
                        left,
                        node.state.edits,
                        self.failed_runs(),
                        self.known_changes(node),
                    )
                )
            else:
                batch = self.propose(
                    targets,
                    graph,
                    log.failure.category,
                    timeout=left,
                    trace=self.trace,
                )
        except (BudgetExceeded, StrategyStopped) as error:
            # A limit must not hide that the index had already failed for a package.
            self.index_incomplete |= error.index_failed
            raise
        if isinstance(batch, CandidateBatch) and batch.index_failed is True:
            # Noted before the time is checked, for the same reason.
            self.index_incomplete = True
        self.check_time()
        if (
            not isinstance(batch, CandidateBatch)
            or type(batch.candidates) is not tuple
            or type(batch.unknown) is not tuple
            or type(batch.index_failed) is not bool
            or not all(isinstance(item, Candidate) for item in batch.candidates)
            or not all(isinstance(item, UnknownData) for item in batch.unknown)
        ):
            raise CandidateRefused("The strategy returned a malformed batch")
        # Raises UnverifiedTarget before anything is counted.
        proposals = batch.for_execution()
        self.unknown.update(item.value for item in batch.unknown)
        if batch.index_failed:
            self.note(Action.SKIPPED, Reason.FAILED, "package index request failed")
        proposals = self.respell(self.arrange(proposals))
        repeats = tuple(item for item in proposals if self.is_known(node, item))
        new = tuple(item for item in proposals if item not in repeats)
        room = max(0, cap - self.meter.generated)
        if len(new) > room:
            self.limited = True
            self.reject(
                Rejection(
                    Reason.BUDGET,
                    f"{len(new) - room} candidates over the generation limit",
                )
            )
            new = new[:room]
        lifted = []
        for proposal in proposals:
            if proposal in new:
                self.meter.generate(len(edited) + 1)
            elif proposal not in repeats:
                continue
            candidate = self.lift(node, proposal, graph)
            if candidate is None:
                continue
            lifted.append(candidate)
            key = candidate.state.key
            self.paths.setdefault(key, (node, proposal.state.edits))
        self.queue.add(replace(batch, candidates=tuple(lifted)))
        if isinstance(self.propose, ContextProposer):
            self.suggested |= {
                item.state.key: (-self.expanded, place)
                for place, item in enumerate(lifted)
            }
        if lifted:
            return ""
        return NO_ROOM if self.limited else "no installable candidate"

    def arrange(self, proposals: tuple[Candidate, ...]) -> tuple[Candidate, ...]:
        """Say which proposals get the last places. The order of the strategy counts.

        What cannot be scored is refused later, so it takes no place from another one.
        """
        return tuple(sorted(proposals, key=lambda item: _shared_order(item)[0]))

    def respell(self, proposals: tuple[Candidate, ...]) -> tuple[Candidate, ...]:
        """Give equal versions one spelling, if two strategies can spell them."""
        return proposals

    def is_known(self, node: SearchNode, proposal: Candidate) -> bool:
        """Tell whether this only repeats a known candidate and so needs no room."""
        if not isinstance(self.propose, ContextProposer):
            return False
        try:
            state = SearchState(node.state.edits + proposal.state.edits)
        except ValueError:
            # A package twice. `lift` refuses it.
            return False
        return state.key in self.paths

    def failed_runs(self) -> tuple[RunRecord, ...]:
        return tuple(run for run in self.runs if run.status is RunStatus.FAILED)

    def known_changes(self, node: SearchNode) -> frozenset[tuple[str, str]]:
        """Return the single changes that lead from this node to a tested candidate."""
        before = set(node.state.key)
        found = set()
        for key in self.paths:
            if key not in self.visited:
                continue
            added = set(key) - before
            if len(added) == 1 and before < set(key):
                ((package, constraint),) = added
                found.add((package, constraint.removeprefix("==")))
        return frozenset(found)

    def follow_up(self, node: SearchNode, log: LogEvidence) -> str:
        """Ask for more after a failure. A strategy that cannot answer ends nothing.

        Return why nothing was queued, or an empty text.
        """
        try:
            before = self.expanded
            reason = self.expand(node, log, self.limits.generated)
            if not reason and self.expanded > before:
                self.followed = len(self.failed_runs())
            return reason
        except IndexErrorResponse:
            # The end of the time can cut a request short. That says nothing about the index.
            self.check_time()
            # Other candidates are still waiting, so go on without it.
            self.index_failed = True
            self.note(Action.SKIPPED, Reason.FAILED, "package index request failed")
        except StrategyStopped as error:
            self.strategy_ended(error)
        except CapacityExceeded as error:
            # This failure names too many packages. Others may still work.
            self.limited = True
            self.note(Action.SKIPPED, Reason.BUDGET, str(error))
        return ""

    def strategy_ended(self, error: StrategyStopped) -> None:
        """Note why the strategy stopped. Candidates that already wait still count."""
        if error.final:
            # Such as a payment demand. The user must see it, so nothing may follow.
            raise _Ended(error.status, error.reason)
        if error.status is Termination.RESOURCE_LIMIT:
            self.limited = True
            self.strategy_limit = error.reason
        elif error.status is Termination.INFRASTRUCTURE_UNAVAILABLE:
            self.strategy_stopped = error.reason
        self.note(Action.SKIPPED, Reason.BUDGET, error.reason)

    def ask_again(self, baseline: LogEvidence) -> None:
        """Let the AI learn: ask about the original failure after every failed run.

        An answer about the changed project counts as well, as long as something waits.
        This ends, because every new question needs a new failed run, the runs are
        limited, and a tested candidate is never queued again.
        """
        failed = len(self.failed_runs())
        if (
            not isinstance(self.propose, ContextProposer)
            or failed == self.answered
            or (failed == self.followed and len(self.queue))
            or self.strategy_limit is not None
            or self.strategy_stopped is not None
        ):
            return
        if self.used[RunKind.NORMAL] >= self.limits.runs:
            if self.propose.has_untested(self.known_changes(self.root)):
                # As for the rules, whose other candidates would still wait.
                self.limited = True
            return
        self.answered = failed
        self.follow_up(self.root, baseline)
        self.nothing_new = not len(self.queue)

    # Runs

    @property
    def runs_left(self) -> bool:
        """Whether any run is left for an answer about a changed project.

        Without one, a request would be wasted, and its failure would still mark the job as
        unavailable in the comparison.
        """
        return (
            self.used[RunKind.NORMAL] < self.limits.runs
            or self.used[RunKind.EXTRA] < self.limits.extra_runs
        )

    def next_candidate(self) -> tuple[QueuedCandidate, RunKind]:
        if self.used[RunKind.NORMAL] < self.limits.runs:
            if len(self.queue):
                return self.take(), RunKind.NORMAL
        elif self.used[RunKind.EXTRA] < self.limits.extra_runs:
            while len(self.queue):
                item = self.take()
                if len(item.state.edits) > 1:
                    return item, RunKind.EXTRA
                # One-edit candidates never use the extra runs.
                self.limited = True
        elif len(self.queue):
            self.limited = True
        raise self.finished()

    def take(self) -> QueuedCandidate:
        """The rules test the cheapest first, the AI search its newest answer first."""
        waiting = [key for key in self.suggested if key in self.queue]
        if waiting:
            return self.queue.take(min(waiting, key=self.suggested.__getitem__))
        return self.queue.pop()

    def finished(self) -> _Ended:
        """Describe a search that has nothing left it may run."""
        first_runs = [run for run in self.runs if run.kind is not RunKind.CHECK]
        if first_runs and all(
            run.status is RunStatus.INTERRUPTED for run in first_runs
        ):
            return _Ended(
                Termination.INFRASTRUCTURE_UNAVAILABLE,
                "Every candidate run was interrupted",
            )
        if self.limited:
            return _Ended(
                Termination.RESOURCE_LIMIT,
                "Candidates were left out by a limit"
                + (
                    ". The package index also failed for a follow-up edit"
                    if self.index_failed
                    else ". The package index also failed for a package"
                    if self.index_incomplete
                    else ""
                )
                + (f". {self.strategy_limit}" if self.strategy_limit else ""),
            )
        if self.index_failed:
            return _Ended(
                Termination.INFRASTRUCTURE_UNAVAILABLE,
                "The package index failed for a follow-up edit",
            )
        if self.index_incomplete:
            return _Ended(
                Termination.INFRASTRUCTURE_UNAVAILABLE,
                "The package index failed for a package, so not everything was tried",
            )
        if self.strategy_stopped is not None:
            return _Ended(
                Termination.INFRASTRUCTURE_UNAVAILABLE,
                f"No follow-up edit. {self.strategy_stopped}",
            )
        interrupted = sum(run.status is RunStatus.INTERRUPTED for run in first_runs)
        return _Ended(
            Termination.EXHAUSTED,
            "Every candidate was tried"
            + (f", {interrupted} without a result" if interrupted else "")
            + (", and the AI suggested nothing new" if self.nothing_new else ""),
        )

    def execute(self, node: SearchNode, kind: RunKind, label: str) -> RunResult:
        candidate = node.state.to_candidate(self.manifest, candidate_id=label)
        if self.cancelled():
            raise _Ended(Termination.CANCELLED, "The search was cancelled")
        if kind is not RunKind.CHECK:
            self.meter.execute(node.depth)
        # Everything is ready, so the time is checked last. No run starts late.
        before = self.meter.begin(self.run_seconds)
        self.used[kind] += 1
        result = self.run_candidate(candidate, label)
        if result.log is not None:
            self.check_log(result.log)
        self.runs.append(
            RunRecord(
                label,
                kind,
                node.state.edits,
                result.status,
                result.step,
                self.meter.elapsed_seconds - before,
                result.log,
            )
        )
        self.note(
            Action.EXECUTED,
            Reason.PASSED if result.status is RunStatus.PASSED else Reason.FAILED,
            f"{label}, {kind.value} run, {result.step} {result.status.value}",
        )
        if result.status is RunStatus.OUT_OF_TIME:
            raise BudgetExceeded(Exhaustion.TIME)
        if result.status is RunStatus.UNAVAILABLE:
            raise _Ended(
                Termination.INFRASTRUCTURE_UNAVAILABLE,
                "The execution environment was unavailable",
            )
        if result.status is RunStatus.REJECTED_BY_ORACLE:
            self.candidate = node
            if kind is RunKind.CHECK:
                self.passed_once = None
                self.unstable.append(node)
            raise _Ended(
                Termination.REJECTED_BY_ORACLE,
                "The oracle rejected a candidate, which ends the search",
            )
        return result

    def confirm(self, node: SearchNode, label: str, first: RunResult) -> None:
        """Run a passing candidate again. Return only if it proved unstable."""
        self.passed_once = node
        if self.used[RunKind.CHECK] >= self.limits.checks:
            self.candidate = node
            raise _Ended(
                Termination.PASSED_ONCE,
                "Passed once, not verified: no second check was left",
            )
        result = self.execute(node, RunKind.CHECK, f"{label}-check")
        if result.status is RunStatus.INTERRUPTED:
            raise _Ended(
                Termination.INFRASTRUCTURE_UNAVAILABLE,
                "The second check was interrupted",
            )
        if result.status is not RunStatus.PASSED:
            self.passed_once = None
            self.unstable.append(node)
            return
        self.patch = record_patch(
            self.manifest, node, allowed_edits=tuple(self.allowed_edits)
        )
        self.passed_once = None
        self.candidate = node
        self.validated += 1
        # Both runs must have reached the oracle, whatever the caller announced.
        if self.has_oracle and first.step == result.step == "oracle":
            raise _Ended(Termination.VERIFIED, "Two clean runs and the oracle passed")
        raise _Ended(
            Termination.LIMITED_VALIDATION,
            "Two clean runs passed, but no oracle confirmed them",
        )

    def check_log(self, log: LogEvidence) -> None:
        if isinstance(self.propose, ContextProposer):
            self.propose.check_log(log)

    def start(self, baseline: LogEvidence) -> str:
        """Ask about the original failure. Return why nothing was queued."""
        return self.expand(
            self.root, baseline, self.limits.generated - self.limits.follow_up_reserve
        )

    def search(self, baseline: LogEvidence) -> None:
        self.check_log(baseline)
        try:
            self.manifest.encode()
        except UnicodeEncodeError:
            raise _Ended(
                Termination.UNSUPPORTED, "The requirements file is not valid text"
            ) from None
        if (
            DESTINATION not in self.allowed_edits
            or len(self.manifest) > REPLACEMENT_LIMIT
            or redact(self.manifest) != self.manifest
            or pip_decodes_differently(self.manifest)
            or OTHER_LINE_ENDS.search(self.manifest)
        ):
            raise _Ended(
                Termination.UNSUPPORTED, "The requirements file cannot be edited"
            )
        # Refuse line endings that could not be recorded after a success.
        record_patch(self.manifest, self.root, allowed_edits=(DESTINATION,))
        self.facts = target_facts(self.profile, self.target)
        if not self.facts.verified:
            raise UnverifiedTarget("A probed target profile is required")
        reason = self.start(baseline)
        if not len(self.queue):
            raise _Ended(
                Termination.UNSUPPORTED
                if not self.expanded
                else Termination.RESOURCE_LIMIT
                if self.limited
                else Termination.INFRASTRUCTURE_UNAVAILABLE
                if self.index_incomplete
                else Termination.NO_REPAIR,
                reason[:1].upper() + reason[1:],
            )
        while True:
            self.ask_again(baseline)
            item, kind = self.next_candidate()
            parent, step = self.paths[item.state.key]
            node = SearchNode(
                step, parent=parent, visited=self.visited, budget=self.budget
            )
            self.wheels[node.state.key] = _statuses(item)
            label = f"search-{self.used[RunKind.NORMAL] + self.used[RunKind.EXTRA] + 1}"
            result = self.execute(node, kind, label)
            if result.status is RunStatus.PASSED:
                self.confirm(node, label, result)
            elif result.status is RunStatus.FAILED and result.log is not None:
                self.follow_up(node, result.log)

    def outcome(self, baseline: LogEvidence) -> SearchOutcome:
        try:
            self.search(baseline)
            raise AssertionError("A search ends with a reason")
        except (_Ended, StrategyStopped) as error:
            status, reason = error.status, error.reason
        except BudgetExceeded as error:
            timed_out = error.reason is Exhaustion.TIME
            status = Termination.TIMEOUT if timed_out else Termination.RESOURCE_LIMIT
            reason = "The time limit was reached" if timed_out else str(error)
        except CapacityExceeded as error:
            status, reason = Termination.RESOURCE_LIMIT, str(error)
        except IndexErrorResponse:
            self.index_failed = self.meter.exhausted() is not Exhaustion.TIME
            status = Termination.INFRASTRUCTURE_UNAVAILABLE
            reason = "The package index request failed"
        except (
            CandidateRefused,
            GraphInputError,
            ManifestParseError,
            PatchLineEndingError,
            ProfileRefused,
            UnverifiedTarget,
        ) as error:
            status, reason = Termination.UNSUPPORTED, str(error)
        result = self.result(status, reason)
        # The elapsed time is now fixed. Whatever ends at the limit or later is a
        # time-out, unless the oracle or the user ended the search.
        if (
            status
            not in (
                Termination.TIMEOUT,
                Termination.REJECTED_BY_ORACLE,
                Termination.CANCELLED,
            )
            and self.meter.exhausted() is Exhaustion.TIME
        ):
            if status in (Termination.VERIFIED, Termination.LIMITED_VALIDATION):
                # The second run came too late to count.
                self.passed_once = self.candidate
                self.patch = None
                self.validated = 0
            status, reason = Termination.TIMEOUT, "The time limit was reached"
            result = self.result(status, reason)
        if (self.index_failed or self.index_incomplete) and status in (
            Termination.EXHAUSTED,
            Termination.NO_REPAIR,
            # One clean run is no repair either.
            Termination.PASSED_ONCE,
            Termination.RESOURCE_LIMIT,
            Termination.TIMEOUT,
            Termination.UNSUPPORTED,
        ):
            # Nobody knows what the missing versions would have changed. A limit or the
            # time must not hide that.
            result = self.result(
                Termination.INFRASTRUCTURE_UNAVAILABLE,
                reason
                if "package index" in reason
                else f"The package index failed for a package. {reason}",
            )
        return SearchOutcome(
            result,
            self.limits,
            tuple(self.runs),
            self.meter.generated,
            self.trace,
            self.candidate,
            tuple(self.unstable),
            self.passed_once,
            self.patch,
            tuple(sorted(self.unknown)),
        )

    def result(self, status: Termination, reason: str) -> SearchResult:
        if self.passed_once is not None and status is not Termination.PASSED_ONCE:
            self.candidate = self.passed_once
            reason += ". A candidate passed once, not verified"
        reason += (
            f". Runs used: {self.used[RunKind.NORMAL]} of {self.limits.runs} normal, "
            f"{self.used[RunKind.EXTRA]} of {self.limits.extra_runs} extra, "
            f"{self.used[RunKind.CHECK]} of {self.limits.checks} second checks"
        )
        return SearchResult(
            status,
            self.meter,
            self.candidate if status is Termination.VERIFIED else None,
            expanded=self.expanded,
            rejected=self.rejected,
            duplicates=self.queue.duplicates,
            validated=self.validated,
            reason=reason,
        )


def search_repair(
    manifest: str,
    baseline: LogEvidence,
    *,
    target: TargetSpec,
    profile: EnvironmentProfile | None,
    allowed_edits: Collection[str],
    run: Runner,
    propose: Proposer | ContextProposer,
    has_oracle: bool,
    limits: SearchLimits = DEFAULT_LIMITS,
    run_seconds: float = 0,
    cancelled: Callable[[], bool] = lambda: False,
    now: Callable[[], float] = time.monotonic,
    started: float | None = None,
) -> SearchOutcome:
    """Search for a repair after the baseline install failed.

    `started` is when the job began, so that the baseline's time counts.
    A run starts only if `run_seconds` are left. An oracle rejection ends
    the search, because going on would let the oracle choose the repair.
    """
    return _Search(
        manifest,
        target=target,
        profile=profile,
        allowed_edits=allowed_edits,
        run=run,
        propose=propose,
        has_oracle=has_oracle,
        limits=limits,
        run_seconds=run_seconds,
        cancelled=cancelled,
        now=now,
        started=started,
    ).outcome(baseline)
