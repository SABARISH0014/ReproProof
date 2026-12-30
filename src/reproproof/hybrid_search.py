"""The hybrid search strategy: the rules first, then the AI, with one set of limits.

The loop, the oracle rule and the second check are those of every search. Only the
question of who proposes, and what is tested next, is decided here.
"""

import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace

from reproproof.ai_agent import AiAgent
from reproproof.contracts import EnvironmentProfile, TargetSpec
from reproproof.dependency_graph import DependencyGraph
from reproproof.python_candidates import _version
from reproproof.python_index import IndexErrorResponse
from reproproof.search_control import CapacityExceeded
from reproproof.search_loop import (
    DEFAULT_LIMITS,
    NO_ROOM,
    LogEvidence,
    Proposer,
    RunKind,
    Runner,
    RunResult,
    RunStatus,
    SearchLimits,
    SearchOutcome,
    StrategyStopped,
    _Ended,
    _Search,
)
from reproproof.search_score import QueuedCandidate
from reproproof.search_state import BOTH_RULE, ConstraintEdit, SearchState, StateKey
from reproproof.search_structures import (
    Candidate,
    CandidateSource,
    SearchNode,
    Termination,
)
from reproproof.search_trace import Action, Reason

# The AI is asked after this many normal runs without a repair. The rules have offered 3
# versions of each package since Day 14. This was fixed before any search ran on the
# harder cases, and must never be changed because of their results.
RULE_TRIES = 3
# Of the candidates of the whole search, the rules leave at least this many to the AI.
AI_RESERVE = 3


@dataclass
class HybridCandidate:
    """Where one candidate came from, and when it was tested."""

    # Who proposed each change, in the order of the packages.
    # Two models can have proposed the same change.
    changes: dict[str, list[dict[str, str]]]
    versions: dict[str, str]
    # Who proposed the candidate itself. An earlier change can have another origin.
    proposed_by: set[CandidateSource]
    # Its place among all tested candidates, from 1. None if it was never tested.
    place: int | None = None
    after_ai: bool = False
    # Whether the rules alone would have tested it next, after the same earlier runs.
    rules_would_choose: bool = False

    def add(self, package: str, *origins: dict[str, str]) -> None:
        known = self.changes[package]
        known.extend(origin for origin in origins if origin not in known)

    def origins(self, package: str) -> list[dict[str, str]]:
        """The rules first, and then the models as they came."""
        known = self.changes[package]
        return sorted(known, key=lambda origin: origin["source"] != "rule")

    def record(self) -> dict[str, object]:
        tested = self.place is not None
        return {
            "changes": [
                {
                    "package": package,
                    "version": self.versions[package],
                    "origins": self.origins(package),
                }
                for package in sorted(self.changes)
            ],
            "proposed_by": [
                source for source in ("rule", "ai") if source in self.proposed_by
            ],
            "place": self.place,
            "tested": "not_tested"
            if not tested
            else "after_ai"
            if self.after_ai
            else "before_ai",
            "rules_would_choose": self.rules_would_choose if tested else None,
        }


@dataclass
class HybridStrategy:
    """The two strategies of one job, and what each of them did.

    The record is complete also if an own key ends the search with an exception.
    """

    rules: Proposer
    ai: AiAgent
    candidates: dict[StateKey, HybridCandidate] = field(default_factory=dict)
    # How many normal runs were used when the search turned to the AI.
    turned_after: int | None = None
    final: StateKey | None = None
    # The loop stopped because the AI was missing or must not be hidden. Candidates of the
    # rules may or may not have been waiting then.
    stopped_by_ai: bool = False

    def chosen_from_ai(self) -> list[dict[str, object]]:
        """Name the models that proposed changes of the final candidate, if any did."""
        if self.final is None:
            return []
        final = self.candidates[self.final]
        return [
            {
                "package": package,
                "version": final.versions[package],
                "provider": origin["provider"],
                "model": origin["model"],
            }
            for package in sorted(final.changes)
            for origin in final.origins(package)
            if origin["source"] == "ai"
        ]

    def record(self) -> dict[str, object]:
        places = [
            item.place
            for item in self.candidates.values()
            if item.place is not None and not item.rules_would_choose
        ]
        final = self.candidates[self.final] if self.final is not None else None
        return {
            "rule_tries": RULE_TRIES,
            "ai_reserve": AI_RESERVE,
            "turned_to_ai_after": self.turned_after,
            # Whether any request was sent. An AI that is unavailable can get none.
            "ai_asked": self.ai.asked,
            # The first place at which the rules alone would have tested something else,
            # or nothing. None means that no test was moved or added by the AI. The search can
            # still have ended earlier than the rules alone: read its status as well.
            "first_difference": min(places, default=None),
            "stopped_by_ai": self.stopped_by_ai,
            "final_candidate_place": final.place if final is not None else None,
            "candidates": [item.record() for item in self.candidates.values()],
        }


def _label(parent: SearchNode, step: tuple[ConstraintEdit, ...]) -> str:
    return SearchState(parent.state.edits + step).strategy


class _HybridSearch(_Search):
    def __init__(
        self,
        manifest: str,
        strategy: HybridStrategy,
        *,
        target: TargetSpec,
        profile: EnvironmentProfile | None,
        allowed_edits: Collection[str],
        run: Runner,
        has_oracle: bool,
        limits: SearchLimits,
        run_seconds: float,
        cancelled: Callable[[], bool],
        now: Callable[[], float],
        started: float | None,
    ) -> None:
        if limits.generated <= AI_RESERVE:
            raise ValueError("The rules need room for at least one candidate")
        super().__init__(
            manifest,
            target=target,
            profile=profile,
            allowed_edits=allowed_edits,
            run=run,
            propose=strategy.rules,
            has_oracle=has_oracle,
            limits=limits,
            run_seconds=run_seconds,
            cancelled=cancelled,
            now=now,
            started=started,
        )
        self.strategy = strategy
        # An AI suggestion failed since the last question about the original failure.
        self.learned = False
        # The candidate that was taken from the queue last.
        self.taken: QueuedCandidate | None = None
        self.rules_would_choose = False
        # The first spelling of each version: "2.3" and "2.3.0" are one version.
        self.spelling: dict[tuple[str, tuple[int, ...]], str] = {}
        # What the last batch of the AI was called before it got the known spelling.
        self.suggested_as: dict[StateKey, tuple[ConstraintEdit, ...]] = {}

    @property
    def turned(self) -> bool:
        return self.strategy.turned_after is not None

    @property
    def ai_ended(self) -> bool:
        return self.strategy_limit is not None or self.strategy_stopped is not None

    def check_log(self, log: LogEvidence) -> None:
        # Also while only the rules work: an own key must always stop the job.
        self.strategy.ai.check_log(log)

    # Who proposes

    def expand(self, node: SearchNode, log: LogEvidence, cap: int) -> str:
        if self.propose is self.strategy.rules:
            cap = min(cap, self.limits.generated - AI_RESERVE)
        return super().expand(node, log, cap)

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

    def turn_to_ai(self) -> None:
        if self.strategy.turned_after is None:
            self.strategy.turned_after = self.used[RunKind.NORMAL]
        self.learned = False

    def start(self, baseline: LogEvidence) -> str:
        try:
            reason = super().start(baseline)
        except CapacityExceeded as error:
            # The failure names too many packages for the rules.
            self.limited = True
            self.note(Action.SKIPPED, Reason.BUDGET, str(error))
            reason = NO_ROOM
        except IndexErrorResponse:
            # The AI can still help with another package. If it does not, the search still
            # ends as unavailable, because nobody knows what the rules would have offered.
            self.index_incomplete = True
            self.note(Action.SKIPPED, Reason.FAILED, "package index request failed")
            reason = "The package index request failed"
        if len(self.queue) or not self.expanded:
            return reason
        self.turn_to_ai()
        self.propose = self.strategy.ai
        try:
            return self.expand(self.root, baseline, self.limits.generated)
        except StrategyStopped as error:
            # This ends the search before its loop, so nothing else would note it.
            if error.final or (
                self.strategy.ai.one_model
                and error.status is Termination.INFRASTRUCTURE_UNAVAILABLE
            ):
                self.strategy.stopped_by_ai = True
            raise
        finally:
            self.propose = self.strategy.rules

    def ask_ai(self, node: SearchNode, log: LogEvidence) -> None:
        self.propose = self.strategy.ai
        try:
            super().follow_up(node, log)
        finally:
            self.propose = self.strategy.rules

    def follow_up(self, node: SearchNode, log: LogEvidence) -> str:
        """Ask the rules about a failed candidate, and later also the AI."""
        before = self.expanded
        reason = super().follow_up(node, log)
        # Otherwise the failure leaves nothing to ask about.
        if (
            self.turned
            and not self.ai_ended
            and self.runs_left
            and (self.expanded > before or reason == NO_ROOM)
        ):
            self.ask_ai(node, log)
        return reason

    def ask_again(self, baseline: LogEvidence) -> None:
        """Turn to the AI about the original failure, or ask once more after a failure."""
        used = self.used[RunKind.NORMAL]
        if (
            self.ai_ended
            or used >= self.limits.runs
            or self.queue.cheapest("ai") is not None
            or (
                not self.learned
                if self.turned
                else used < RULE_TRIES and len(self.queue) > 0
            )
        ):
            return
        self.turn_to_ai()
        self.ask_ai(self.root, baseline)
        self.nothing_new = self.queue.cheapest("ai") is None

    def strategy_ended(self, error: StrategyStopped) -> None:
        if error.final:
            # The rules must not hide this.
            self.strategy.stopped_by_ai = True
            raise _Ended(error.status, error.reason)
        super().strategy_ended(error)

    # Origins

    def known_changes(self, node: SearchNode) -> frozenset[tuple[str, str]]:
        """Only tested candidates count, so that the AI can agree with the rules."""
        paths = self.paths
        self.paths = {key: path for key, path in paths.items() if key in self.visited}
        try:
            return super().known_changes(node)
        finally:
            self.paths = paths

    def respell(self, proposals: tuple[Candidate, ...]) -> tuple[Candidate, ...]:
        self.suggested_as = {}
        found = []
        for item in proposals:
            edits = tuple(self.known_spelling(edit) for edit in item.state.edits)
            state = SearchState(edits)
            self.suggested_as[state.key] = item.state.edits
            found.append(
                item if edits == item.state.edits else replace(item, state=state)
            )
        return tuple(found)

    def known_spelling(self, edit: ConstraintEdit) -> ConstraintEdit:
        number = _version(edit.to_constraint.removeprefix("=="))
        if number is None:
            # Not a plain pin. `lift` refuses it.
            return edit
        known = self.spelling.setdefault((edit.package, number), edit.to_constraint)
        return (
            edit if known == edit.to_constraint else replace(edit, to_constraint=known)
        )

    def is_known(self, node: SearchNode, proposal: Candidate) -> bool:
        try:
            state = SearchState(node.state.edits + proposal.state.edits)
        except ValueError:
            # A package twice. `lift` refuses it.
            return False
        return state.key in self.paths

    def lift(
        self, parent: SearchNode, proposal: Candidate, graph: DependencyGraph
    ) -> Candidate | None:
        lifted = super().lift(parent, proposal, graph)
        if lifted is None or lifted.state.key in self.visited:
            return lifted
        key, source = lifted.state.key, proposal.source
        if source == "ai":
            said = self.suggested_as[proposal.state.key]
            provider, model = self.strategy.ai.origin_of(
                SearchState(parent.state.edits + said).key
            )
            origin = {"source": source, "provider": provider, "model": model}
        else:
            origin = {"source": source, "rule": proposal.source_rule}
        known = self.strategy.candidates.get(key)
        if known is None:
            known = self.strategy.candidates[key] = HybridCandidate(
                {edit.package: [] for edit in lifted.state.edits},
                {
                    edit.package: edit.to_constraint.removeprefix("==")
                    for edit in lifted.state.edits
                },
                set(),
            )
        known.proposed_by.add(source)
        if parent.state.key:
            earlier = self.strategy.candidates[parent.state.key].changes
            for package, origins in earlier.items():
                known.add(package, *origins)
        for edit in proposal.state.edits:
            known.add(edit.package, origin)
        self.join_paths(key, parent, proposal.state.edits)
        return lifted

    def join_paths(
        self, key: StateKey, parent: SearchNode, step: tuple[ConstraintEdit, ...]
    ) -> None:
        """Keep the label of the repair right if both strategies found this state."""
        if key not in self.paths:
            return
        old = _label(*self.paths[key])
        new = _label(parent, step)
        if old in (new, "hybrid"):
            return
        if new != "hybrid":
            # The rules found it in one way, and the AI alone in another.
            parent, step = self.paths[key]
            step = tuple(replace(edit, source_rule=BOTH_RULE) for edit in step)
        self.paths[key] = parent, step

    # Order

    @property
    def fewest_edits(self) -> int:
        """The extra runs are only for candidates that edit two or more packages."""
        return 2 if self.used[RunKind.NORMAL] >= self.limits.runs else 1

    def take(self) -> QueuedCandidate:
        """The suggestions of the AI come first, then the other ones of the rules."""
        rules = self.queue.cheapest("rule", edits=self.fewest_edits)
        self.taken = self.queue.pop(first="ai")
        self.rules_would_choose = (
            rules is not None and rules.state.key == self.taken.state.key
        )
        return self.taken

    def next_candidate(self) -> tuple[QueuedCandidate, RunKind]:
        if (
            self.strategy_stopped is not None
            and self.strategy.ai.one_model
            and self.queue.cheapest("ai", edits=self.fewest_edits) is None
        ):
            self.strategy.stopped_by_ai = True
            # Going on with the rules alone would count as a result of the hybrid search.
            raise _Ended(Termination.INFRASTRUCTURE_UNAVAILABLE, self.strategy_stopped)
        return super().next_candidate()

    def finished(self) -> _Ended:
        ended = super().finished()
        if (
            self.strategy_stopped is not None
            and ended.status is Termination.RESOURCE_LIMIT
        ):
            # A limit comes first, but it must not hide that the AI was missing.
            return _Ended(ended.status, f"{ended.reason}. {self.strategy_stopped}")
        return ended

    def execute(self, node: SearchNode, kind: RunKind, label: str) -> RunResult:
        before, after_ai = self.used[kind], self.strategy.ai.asked
        try:
            result = super().execute(node, kind, label)
        finally:
            if kind is not RunKind.CHECK and self.used[kind] > before:
                tested = self.strategy.candidates[node.state.key]
                tested.place = self.used[RunKind.NORMAL] + self.used[RunKind.EXTRA]
                tested.after_ai = after_ai
                tested.rules_would_choose = self.rules_would_choose
        assert self.taken is not None
        if result.status is RunStatus.FAILED and any(
            origin.source == "ai" for origin in self.taken.origins
        ):
            self.learned = True
        return result


def hybrid_repair(
    manifest: str,
    baseline: LogEvidence,
    *,
    strategy: HybridStrategy,
    target: TargetSpec,
    profile: EnvironmentProfile | None,
    allowed_edits: Collection[str],
    run: Runner,
    has_oracle: bool,
    limits: SearchLimits = DEFAULT_LIMITS,
    run_seconds: float = 0,
    cancelled: Callable[[], bool] = lambda: False,
    now: Callable[[], float] = time.monotonic,
    started: float | None = None,
) -> SearchOutcome:
    """Search as `search_repair` does, but with the rules first and then the AI.

    Use a new strategy for each search. It holds the record of the origins.
    """
    if strategy.candidates or strategy.turned_after is not None:
        raise ValueError("A hybrid strategy belongs to one search")
    outcome = _HybridSearch(
        manifest,
        strategy,
        target=target,
        profile=profile,
        allowed_edits=allowed_edits,
        run=run,
        has_oracle=has_oracle,
        limits=limits,
        run_seconds=run_seconds,
        cancelled=cancelled,
        now=now,
        started=started,
    ).outcome(baseline)
    if outcome.candidate is not None:
        strategy.final = outcome.candidate.state.key
    return outcome
