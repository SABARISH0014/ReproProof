"""The AI search strategy: facts out, checked suggestions back.

The model gets the facts of one failed install, the shared list of versions and three
tools. It never gets text of the install log. The search loop tests every suggestion as it tests those of the rules.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic

from reproproof.ai_facts import FailureFacts, failure_facts
from reproproof.ai_failover import (
    ANSWERED,
    HELD_BACK,
    SHORTEST_TIMEOUT,
    AiJob,
    Ending,
    Mode,
    Status,
    wrong_answer,
)
from reproproof.ai_provider import (
    ErrorKind,
    HeldBack,
    KeyRing,
    Message,
    OwnKeyFound,
    Reply,
    Request,
    UserMessage,
    _clean,
)
from reproproof.ai_settings import GEMINI
from reproproof.ai_tools import (
    ALREADY_TRIED,
    LIST_DEPENDENCIES,
    LIST_VERSIONS,
    SUGGEST_FIX,
    AiTools,
    _holds_own_key,
)
from reproproof.contracts import EnvironmentProfile, TargetSpec
from reproproof.python_index import IndexClient, IndexErrorResponse, JobIndex
from reproproof.search_candidates import CandidateBatch, _pin, generate_candidates
from reproproof.search_control import BudgetExceeded, Exhaustion
from reproproof.search_loop import (
    ContextProposer,
    FailureContext,
    LogEvidence,
    StrategyStopped,
)
from reproproof.search_state import SearchState, StateKey
from reproproof.search_structures import Candidate, SearchNode, Termination

# Questions for one failed install. The limits of the whole job also apply.
MAX_ROUNDS = 5
OUTPUT_TOKENS = 2_000
ASK_SECONDS = 60.0
# `read_failure` is not among them, so no text of the log can reach a provider.
# `read_target` is not needed, because the facts hold the target.
OFFERED = (LIST_DEPENDENCIES, LIST_VERSIONS, SUGGEST_FIX)
SYSTEM = (
    "You help to repair the pinned Python packages of a project whose install failed on "
    "a target system. The user message is a JSON object with checked facts about the "
    "failure. Its field versions lists, for each package, which versions can be installed "
    "on the target, as list_versions shows them. Call suggest_fix with versions exactly as "
    f"they stand there. Put at most {SUGGEST_FIX.per_reply} suggestions into one message, the best one first, "
    "because the conversation ends after an accepted suggestion. Every suggestion is tested later. "
    "failed_attempts, if it is there, lists the changes that were tested and failed, oldest "
    "first. Learn from it and never suggest the same change again. If still_applied is "
    "true, that change stays and your suggestion is added to it. "
    "If several versions seem equally likely to work, suggest the one nearest to the "
    "current version, because a smaller change is better. "
    "If no version can help, answer with one short sentence and call no tool."
)
IN_LOG = "log"
IN_CONVERSATION = "AI conversation"


@dataclass(frozen=True)
class Suggestion:
    # Its place among all suggestions after this failure, counted from 1 with the refused
    # ones. The AI search tests in this order. The hybrid search sorts by the shared cost.
    order: int
    package: str
    version: str
    wheel: str
    named_by_failure: bool
    # Whether the rule-based search could have tried this version after this failure.
    rule_could_try: bool

    def record(self) -> dict[str, object]:
        return {
            "order": self.order,
            "package": self.package,
            "version": self.version,
            "wheel": self.wheel,
            "named_by_failure": self.named_by_failure,
            "rule_could_try": self.rule_could_try,
        }


@dataclass
class Round:
    """What happened after one failed install. It holds no text of a conversation."""

    result: str = "pending"
    questions: int = 0
    packages: int = 0
    left_out: tuple[str, ...] = ()
    # Whether the package index gave no answer about a package. The AI knew less then.
    index_failed: bool = False
    suggestions: list[Suggestion] = field(default_factory=list)
    refused: list[dict[str, object]] = field(default_factory=list)
    # Suggestions after the first ones of an answer. They have no place in the order.
    ignored: int = 0

    def record(self) -> dict[str, object]:
        return {
            "result": self.result,
            "questions": self.questions,
            "packages_sent": self.packages,
            "facts_left_out": list(self.left_out),
            "index_failed": self.index_failed,
            "suggestions": [item.record() for item in self.suggestions],
            "refused_suggestions": list(self.refused),
            "ignored_suggestions": self.ignored,
        }


def _stays(text: str) -> bool:
    """Whether the hiding rules leave this text as it is, so that the model sees all of it."""
    try:
        return _clean(text) == text
    except Exception:  # noqa: BLE001 - its message can hold the text
        return False


def _first_message(facts: FailureFacts, box: AiTools) -> UserMessage:
    """Return the facts with the shared list.

    An error report can print local values, so only this short function holds the text.
    """
    message = UserMessage(facts.with_versions(box.first_list(facts.packages)).text())
    if _stays(message.text):
        # Otherwise a part is hidden, and the model has to call list_versions.
        box.note_first_list(facts.packages)
    return message


class AiAgent(ContextProposer):
    """Ask the model about each failed install of one job.

    `read_log` returns the captured output behind some evidence, before it was cut a
    second time. It is only searched for the user's own keys. OwnKeyFound means that the
    whole job must stop: every later call raises it again, and nothing more is sent.
    """

    def __init__(
        self,
        job: AiJob,
        index: IndexClient | JobIndex,
        target: TargetSpec,
        *,
        read_log: Callable[[LogEvidence], bytes],
        own_keys: KeyRing,
        profile: EnvironmentProfile,
        wheel_only: bool = True,
        now: Callable[[], float] = monotonic,
    ) -> None:
        self._job = job
        self._index = JobIndex.of(index)
        self._target = target
        self._read_log = read_log
        self._own_keys = own_keys
        self._profile = profile
        self._wheel_only = wheel_only
        self._now = now
        self._rounds: list[Round] = []
        # Where an own key was found. One of two fixed words.
        self._own_key: str | None = None
        # Which provider and model suggested each candidate. No candidate comes twice.
        self._origins: dict[StateKey, tuple[str, str]] = {}
        # The same for the last suggestion of a state. In a hybrid search two models can
        # suggest the same one.
        self._last_origins: dict[StateKey, tuple[str, str]] = {}
        # A payment demand or a wrong model. The user must see it, so nothing may follow.
        self._final_stop = False
        # The packages and tools of the first question, to see what was never tried.
        self._first: tuple[tuple[str, ...], AiTools] | None = None

    def record(self) -> dict[str, object]:
        """Return what happened, without any fact, text, log or key."""
        return {
            "own_key_found_in": self._own_key,
            "failures": [item.record() for item in self._rounds],
            "ai": self._job.record(),
        }

    @property
    def asked(self) -> bool:
        """Whether any request was sent to a provider."""
        return self._job.usage.requests > 0

    @property
    def usable_answers(self) -> int:
        """How many replies passed all checks and could be used."""
        return sum(step.action == ANSWERED for step in self._job.steps)

    @property
    def rules_may_repair(self) -> bool:
        """Whether the older rule-based method may still follow a hybrid search.

        A request that got no usable answer does not forbid it. A usable answer does,
        and so does every problem that must end the job.
        """
        return (
            self.usable_answers == 0 and not self._final_stop and self._own_key is None
        )

    @property
    def one_model(self) -> bool:
        """Whether this is a run of the research comparison, with one fixed model."""
        return self._job.mode is Mode.FIXED

    @property
    def only_waiting_suggestions(self) -> bool:
        """Whether the rules may not go on alone after the AI has failed.

        So it is after an outage in the research comparison. After a wrong answer they go
        on, because that is the work of the model.
        """
        ending = self._job.ending
        return self.one_model and not (
            ending is not None and wrong_answer(ending.reason)
        )

    def origin_of(self, key: StateKey) -> tuple[str, str]:
        """Return the provider and model that suggested this state last."""
        return self._last_origins[key]

    def chosen(self, candidate: SearchNode) -> list[dict[str, object]]:
        """Say who suggested each change of a candidate, in the order of the changes."""
        nodes, node = [], candidate
        while node.parent is not None:
            nodes.append(node)
            node = node.parent
        found: list[dict[str, object]] = []
        for step in reversed(nodes):
            provider, model = self._origins[step.state.key]
            for edit in step.edits:
                version = edit.to_constraint.removeprefix("==")
                found.append(
                    {
                        "package": edit.package,
                        "version": version,
                        "provider": provider,
                        "model": model,
                    }
                )
        return found

    def check_log(self, log: LogEvidence) -> None:
        """Search every failed install, because the search asks only about some."""
        self._stop_for_own_key()
        # The log gets no name here: an error report can print local values.
        self.check_output(self._read_log(log))

    def check_output(self, output: bytes) -> None:
        """Stop the job if some output of an install holds one of the user's own keys."""
        if _holds_own_key(output, self._own_keys):
            self._own_key = IN_LOG
        # Error reports can print local values.
        del output
        self._stop_for_own_key()

    def propose(self, context: FailureContext) -> CandidateBatch:
        self._stop_for_own_key()
        deadline = self._now() + context.timeout
        this = Round()
        self._rounds.append(this)
        try:
            return self._propose(context, deadline, this)
        except BaseException as error:
            if isinstance(error, (BudgetExceeded, StrategyStopped)):
                this.index_failed |= error.index_failed
                error.index_failed = this.index_failed
            if this.result == "pending":
                this.result = (
                    "time" if isinstance(error, BudgetExceeded) else "interrupted"
                )
            raise

    def _stop_for_own_key(self) -> None:
        if self._own_key is not None:
            raise OwnKeyFound((self._own_key,))

    def _propose(
        self, context: FailureContext, deadline: float, this: Round
    ) -> CandidateBatch:
        box = self._tools(context, deadline)
        if box is None:
            this.result = "own_key"
            self._stop_for_own_key()
        assert box is not None
        facts = failure_facts(
            context.log,
            context.targets,
            self._profile,
            self._target,
            wheel_only=self._wheel_only,
            tried=context.failed,
            project={
                row.name for row in context.graph.manifest_rows if _pin(row) is not None
            },
            changed=bool(context.edits),
        )
        this.packages, this.left_out = len(facts.packages), facts.left_out
        if not facts.packages:
            # Without a package the model could only guess, and requests are scarce.
            this.result = "no_package"
            raise StrategyStopped(
                Termination.UNSUPPORTED,
                "The AI was not asked: no package it could change is named",
            )
        try:
            can_suggest = box.can_suggest(facts.packages)
        except IndexErrorResponse:
            this.result, this.index_failed = "index_failed", True
            raise
        this.index_failed = bool(box.without_index)
        if self._first is None:
            self._first = facts.packages, box
        if not can_suggest:
            # Every suggestion would be refused, and requests are scarce.
            this.result = "nothing_left"
            return box.batch
        messages: tuple[Message, ...] = (_first_message(facts, box),)
        try:
            while this.questions < MAX_ROUNDS:
                this.questions += 1
                ignored = this.ignored
                answer = self._ask(messages, deadline, box, this)
                if isinstance(answer, Ending):
                    self._end(answer, this)
                elif not answer.message.calls:
                    this.result = "no_suggestion"
                    break
                else:
                    refused = len(box.refused)
                    messages += (answer.message, box.run(answer.message))
                    if box.batch.candidates:
                        origin = answer.requested.provider, answer.answered
                        self._note_origin(context, box.batch, origin)
                    elif this.ignored == ignored and [
                        item[3] for item in box.refused[refused:]
                    ] == [ALREADY_TRIED] * len(answer.message.calls):
                        # Every call only repeats what is known, so another question
                        # would be wasted. Any other call can still lead to a new idea,
                        # and so can one that was ignored.
                        this.result = "nothing_new"
                        break
                if box.batch.candidates:
                    break
            else:
                this.result = "rounds_used_up"
        finally:
            this.index_failed = bool(box.without_index)
            this.refused = [
                {
                    "order": order,
                    "package": package,
                    "version": version,
                    "reason": reason,
                }
                for order, package, version, reason in box.refused
            ]
        batch = box.batch
        if batch.candidates:
            by_rules = self._rule_choices(context, deadline)
            this.suggestions = [
                self._describe(order, item, context, by_rules)
                for order, item in zip(
                    box.accepted_order, batch.candidates, strict=True
                )
            ]
            this.result = "suggested"
            return batch
        if batch.index_failed:
            this.result = "index_failed"
            raise IndexErrorResponse("The package index request failed")
        if this.result == "rounds_used_up":
            raise StrategyStopped(
                Termination.RESOURCE_LIMIT, "The AI used all its questions"
            )
        return batch

    def has_untested(self, tested: frozenset[tuple[str, str]]) -> bool:
        if self._first is None:
            return False
        packages, box = self._first
        return box.can_suggest(packages, tested)

    def _note_origin(
        self, context: FailureContext, batch: CandidateBatch, origin: tuple[str, str]
    ) -> None:
        for item in batch.candidates:
            key = SearchState(context.edits + item.state.edits).key
            self._origins.setdefault(key, origin)
            self._last_origins[key] = origin

    def _tools(self, context: FailureContext, deadline: float) -> AiTools | None:
        """Return the tools, or None if one of the user's own keys is in the log."""
        try:
            # The log gets no name here: an error report can print local values.
            return AiTools(
                self._read_log(context.log),
                context.targets,
                context.graph,
                self._index,
                self._target,
                category=context.log.failure.category,
                own_keys=self._own_keys,
                profile=self._profile,
                timeout=deadline - self._now(),
                log_capped=context.log.capped,
                edited=context.edited,
                wheel_only=self._wheel_only,
                now=self._now,
                offered=OFFERED,
                only_shown=True,
                tried=context.known,
            )
        except OwnKeyFound:
            self._own_key = IN_LOG
        return None

    def _left(self, deadline: float) -> float:
        left = deadline - self._now()
        if left < SHORTEST_TIMEOUT:
            raise BudgetExceeded(Exhaustion.TIME)
        return left

    def _ask(
        self,
        messages: tuple[Message, ...],
        deadline: float,
        box: AiTools,
        this: Round,
    ) -> Reply | Ending:
        def guard() -> float:
            try:
                return self._left(deadline)
            except BudgetExceeded:
                raise HeldBack from None

        request = Request(
            # The job puts the model of the provider in use here.
            GEMINI.model,
            SYSTEM,
            messages,
            OUTPUT_TOKENS,
            min(ASK_SECONDS, self._left(deadline)),
            OFFERED,
            guard=guard,
        )
        before, used = self._job.usage.requests, None
        try:
            answer = self._job.ask(request)
            if isinstance(answer, Reply):
                used = answer.index
            return answer
        finally:
            # One question can need several requests. A reply that was refused or came too
            # late can hold suggestions as well, and they have their place in the order.
            records = self._job.usage.records
            for index in range(before, len(records)):
                this.ignored += records[index].ignored
                if index != used:
                    # Ignored ones are not in `called`, so they get no place.
                    for _ in range(records[index].called.count(SUGGEST_FIX.name)):
                        box.note_lost_fix()

    def _end(self, ending: Ending, this: Round) -> None:
        """Say how the search must take the end of the AI's work. Always raises."""
        this.result = ending.status.value
        if ending.reason == HELD_BACK:
            this.result = "time"
            raise BudgetExceeded(Exhaustion.TIME)
        if ending.reason == ErrorKind.OWN_KEY.value:
            this.result = "own_key"
            self._own_key = IN_CONVERSATION
            self._stop_for_own_key()
        if ending.status is Status.BUDGET:
            raise StrategyStopped(
                Termination.RESOURCE_LIMIT, f"The AI reached a limit: {ending.reason}"
            )
        # The user must see these. A reason can name the provider as well.
        self._final_stop = any(
            kind.value in ending.reason
            for kind in (ErrorKind.PAYMENT_REQUIRED, ErrorKind.MODEL_MISMATCH)
        )
        raise StrategyStopped(
            Termination.INFRASTRUCTURE_UNAVAILABLE,
            f"The AI was not available: {ending.reason}",
            final=self._final_stop,
        )

    def _describe(
        self,
        order: int,
        candidate: Candidate,
        context: FailureContext,
        by_rules: frozenset[StateKey],
    ) -> Suggestion:
        (edit,) = candidate.state.edits
        version = edit.to_constraint.removeprefix("==")
        return Suggestion(
            order,
            edit.package,
            version,
            candidate.wheels[0].value,
            edit.package in context.log.failure.packages,
            candidate.state.key in by_rules,
        )

    def _rule_choices(
        self, context: FailureContext, deadline: float
    ) -> frozenset[StateKey]:
        """Ask the rule-based search itself. The index data is already here.

        Both use the shared list, so this only records that they really agree.
        """
        batch = generate_candidates(
            context.targets,
            context.graph,
            self._index,
            self._target,
            category=context.log.failure.category,
            timeout=deadline - self._now(),
            profile=self._profile,
            wheel_only=self._wheel_only,
            now=self._now,
        )
        return frozenset(item.state.key for item in batch.candidates)
