"""Wait, retry once and switch between the free AI providers, within one job's budget.

Every request still goes through `complete()`, so none of its rules can be skipped here.
A job never goes back to a provider that it has left.
"""

import math
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from enum import StrEnum
from threading import Lock
from time import monotonic, sleep
from typing import Literal

from reproproof.ai_gemini import GeminiProvider
from reproproof.ai_groq import GroqProvider
from reproproof.ai_http import Sender, https_post
from reproproof.ai_openrouter import OpenRouterProvider
from reproproof.ai_provider import (
    RETRY_ONCE,
    AiLimits,
    AiUsage,
    ErrorKind,
    HeldBack,
    KeyRing,
    Limit,
    LimitReached,
    LiveProvider,
    ModelId,
    OwnKeyFound,
    ProviderError,
    Refusal,
    Reply,
    Request,
    complete,
    has_own_key,
    prepare,
    tokens_needed,
)
from reproproof.ai_settings import GEMINI, GROQ, OPENROUTER, PROVIDERS

# The first one that can be used gets the request.
ORDER = tuple(item.model.provider for item in (GEMINI, GROQ, OPENROUTER))
ADAPTERS: dict[str, Callable[[KeyRing, Sender], LiveProvider]] = {
    "gemini": GeminiProvider,
    "groq": GroqProvider,
    "openrouter": OpenRouterProvider,
}
# If the provider does not say how long to wait.
DEFAULT_WAIT = 2.0
LONGEST_WAIT = 60.0
# A request with less time than this would be counted for nothing.
SHORTEST_TIMEOUT = 1.0

# Asking the same provider again cannot help, but another one can.
SWITCH_AT_ONCE = frozenset(
    {
        ErrorKind.QUOTA_EXHAUSTED,
        ErrorKind.AUTHENTICATION,
        ErrorKind.MODEL_UNAVAILABLE,
    }
)
# The provider said that it is busy, so other jobs must leave it alone for a while.
BUSY = frozenset({ErrorKind.RATE_LIMITED, ErrorKind.UNAVAILABLE})
# Money can be involved, so no other provider may hide it. An own key in a reply can
# hide a cost. No later job of this run may ask this provider again.
STOP_RUN = frozenset({ErrorKind.PAYMENT_REQUIRED, ErrorKind.OWN_KEY})

# The guard of the caller refused the request. This is no failure of the provider.
HELD_BACK = "held_back_by_caller"
# The job's own limits, as reasons for no retry.
JOB_LIMITS = ("time", Limit.REQUESTS.value, Limit.TOKENS.value)


# What the model itself did wrong. Everything else is an outage, a limit or a hard stop.
WRONG_ANSWERS = frozenset(
    {ErrorKind.INVALID_REPLY, ErrorKind.REFUSED, ErrorKind.TRUNCATED}
)


def wrong_answer(reason: str | None) -> bool:
    """Tell from the reason of an ending whether the model answered, but wrongly.

    Only for a job with one fixed model. The comparison reads the same text in a report, as
    `ai.ending_reason`, because `comparison` does not tell this apart from an outage.
    """
    # One provider that is left gives "gemini: invalid_reply", a stop only "refused".
    name, _, kind = (reason or "").rpartition(": ")
    return kind in WRONG_ANSWERS and ":" not in name


class Mode(StrEnum):
    # Normal use: another provider may take over.
    SWITCHING = "switching"
    # The research comparison: one model, and never another one.
    FIXED = "fixed_model"


class Status(StrEnum):
    # No online provider is left.
    UNAVAILABLE = "ai_unavailable"
    # Something that another provider must not hide.
    STOPPED = "stopped"
    # The job has used its requests, tokens, tool calls or time.
    BUDGET = "budget_used_up"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class Ending:
    """Why a job gets no further answer from an AI provider."""

    status: Status
    reason: str


@dataclass(frozen=True)
class Block:
    kind: ErrorKind
    # None for the rest of this run of the program.
    seconds: float | None


class Breaker:
    """Remember in memory which providers to leave alone. All jobs of a run share it."""

    def __init__(self, now: Callable[[], float] = monotonic) -> None:
        self._now = now
        self._lock = Lock()
        self._blocks: dict[str, tuple[ErrorKind, float]] = {}

    def note(self, provider: str, kind: ErrorKind, wait: float) -> None:
        if kind in SWITCH_AT_ONCE | STOP_RUN:
            until = math.inf
        elif kind in BUSY:
            until = self._now() + wait
        else:
            return
        with self._lock:
            known = self._blocks.get(provider)
            # A payment demand always stays visible, and a shorter wait never replaces a
            # longer one.
            if known is None or (
                known[0] is not ErrorKind.PAYMENT_REQUIRED
                and (kind in STOP_RUN or until > known[1])
            ):
                self._blocks[provider] = kind, until

    def payment(self) -> str | None:
        """Return the provider that has asked for payment. No job may ask any more."""
        with self._lock:
            for provider, (kind, _) in self._blocks.items():
                if kind is ErrorKind.PAYMENT_REQUIRED:
                    return provider
        return None

    def block(self, provider: str) -> Block | None:
        with self._lock:
            known = self._blocks.get(provider)
        if known is None:
            return None
        kind, until = known
        if until == math.inf:
            return Block(kind, None)
        left = until - self._now()
        return Block(kind, left) if left > 0 else None


# The action of a step whose reply passed all checks and was used.
ANSWERED = "answered"


@dataclass
class Step:
    """One request, or one provider that was passed over. It holds no text."""

    provider: str
    # What went wrong, or None for an accepted reply.
    problem: str | None = None
    action: str = "pending"
    # Why the action was chosen, if the problem alone does not say it.
    why: str | None = None
    # Position in the usage records, or None if nothing was sent.
    request: int | None = None
    wait_seconds: float | None = None
    timeout_seconds: float | None = None
    estimated_input_tokens: int | None = None
    input_tokens: int | None = None

    def record(self) -> dict[str, object]:
        real, guess = self.input_tokens, self.estimated_input_tokens
        return {
            "provider": self.provider,
            "problem": self.problem,
            "action": self.action,
            "why": self.why,
            "request": self.request,
            "wait_seconds": self.wait_seconds,
            "timeout_seconds": self.timeout_seconds,
            "estimated_input_tokens": guess,
            "input_tokens": real,
            "above_estimate": (None if real is None or guess is None else real > guess),
        }


@dataclass(frozen=True)
class _Ready:
    """The provider to ask next, and the request in its form."""

    position: int
    provider: LiveProvider
    request: Request
    tokens: int


@dataclass(frozen=True)
class _Failure:
    kind: ErrorKind
    # What the provider suggested.
    wait: float | None
    # Why the reply was refused.
    refusal: Refusal | None
    # Whether the provider sent an HTTP answer. If not, the job's own time can be the cause.
    answered: bool


def _explained(ready: _Ready, failure: _Failure) -> _Ready:
    """Tell the model why its reply was refused, in fixed words and never with its text.

    Only one more try to the same provider gets this. The conversation stays unchanged.
    """
    if failure.kind is not ErrorKind.INVALID_REPLY:
        return ready
    request = replace(ready.request, refusal=failure.refusal or Refusal.FORM)
    try:
        tokens = tokens_needed(ready.provider, request)
    except (LimitReached, OwnKeyFound):
        # The longer request does not fit, or the fixed words look like one of the user's
        # own keys. Then the same request goes out again.
        return ready
    if has_own_key(ready.provider, prepare(request)):
        # Hiding can also bring other text next to the fixed words.
        return ready
    return replace(ready, request=request, tokens=tokens)


def _call(guard: Callable[[], float]) -> float | None:
    """Return the timeout that the caller allows. A broken guard allows nothing."""
    try:
        given = guard()
    except Exception:  # noqa: BLE001 - it must not look like a failure of the provider
        return None
    return given if type(given) in (int, float) and given > 0 else None


def _onward(following: _Ready | Ending) -> str:
    return "switch" if isinstance(following, _Ready) else "give_up"


def providers_for(
    keys: KeyRing,
    allowed: Collection[str] = ORDER,
    sender: Sender = https_post,
) -> tuple[LiveProvider, ...]:
    """Return the allowed providers that have a key, in the fixed order."""
    unknown = set(allowed) - set(ORDER)
    if isinstance(allowed, str) or unknown:
        raise ValueError("Unknown AI provider")
    return tuple(
        ADAPTERS[name](keys, sender)
        for name in ORDER
        if name in allowed and name in keys.providers
    )


class AiJob:
    """The AI requests of one job. All of them share one budget and one time limit."""

    def __init__(
        self,
        providers: Sequence[LiveProvider],
        breaker: Breaker,
        *,
        mode: Mode,
        seconds: float,
        model: ModelId | None = None,
        limits: AiLimits | None = None,
        now: Callable[[], float] = monotonic,
        sleep: Callable[[float], None] = sleep,
    ) -> None:
        self.mode = Mode(mode)
        names = [provider.name for provider in providers]
        if names != [name for name in ORDER if name in names]:
            raise ValueError("Expected different known providers in the fixed order")
        if self.mode is Mode.FIXED and len(names) > 1:
            raise ValueError("The fixed-model mode has only one provider")
        if model is not None and (
            self.mode is not Mode.FIXED or names != [model.provider]
        ):
            raise ValueError("Only a job with one fixed model can name its model")
        if not (math.isfinite(seconds) and seconds > 0):
            raise ValueError("Expected a positive finite time limit")
        self.usage = AiUsage(limits)
        self.ending: Ending | None = None
        self._providers = tuple(providers)
        # None for the model of the settings, which is the only one in normal use.
        self._model = model
        self._breaker = breaker
        self._now, self._sleep = now, sleep
        self._deadline = now() + seconds
        self._position = 0
        self._steps: list[Step] = []
        # The last reason why each provider could not be used.
        self._reasons: dict[str, str] = {}
        self._answered: Reply | None = None
        # Measured, and both are part of the job's time.
        self._seconds = {"pause": 0.0, "request": 0.0}

    @property
    def steps(self) -> tuple[Step, ...]:
        return tuple(self._steps)

    def ask(self, request: Request) -> Reply | Ending:
        """Return a checked reply, or say why there is none. An ending is final.

        The model in the request is replaced by that of the provider in use. ValueError
        means that the request itself is wrong, and that nothing was sent.
        """
        if self.ending is not None:
            return self.ending
        with self._interruptions():
            result = self._ask(request)
        if isinstance(result, Ending):
            result = self._demand(result.reason) or result
            self.ending = result
        else:
            self._answered = result
        return result

    def _demand(self, known: str) -> Ending | None:
        """Stop if any provider has asked for payment, as another job has learned.

        Nothing may hide or replace that: no switch, no limit of the job and no other
        failure. An own key in a reply counts only for the provider in use.
        """
        if self.mode is Mode.FIXED:
            return None
        name = self._breaker.payment()
        if name is None:
            if not self._providers or known == HELD_BACK:
                return None
            name = self._providers[self._position].name
        block = self._breaker.block(name)
        if block is None or block.kind not in STOP_RUN or block.kind.value == known:
            return None
        self._steps.append(Step(name, block.kind.value, "stop", "earlier_job"))
        return Ending(Status.STOPPED, block.kind.value)

    @contextmanager
    def _interruptions(self) -> Iterator[None]:
        try:
            yield
        except Exception:
            raise
        except BaseException:
            # The user stopped the program, also during a wait.
            self.ending = Ending(Status.INTERRUPTED, "interrupted")
            if self._steps and self._steps[-1].action == "pending":
                self._steps[-1].action = "stop"
                self._steps[-1].problem = "interrupted"
            raise

    def _add_time(self, kind: Literal["pause", "request"], begun: float) -> None:
        """Add the time that really passed, also after an error or an interruption."""
        # The clock of a cancelled job raises. That must not hide what the provider has
        # just said, such as a demand for payment.
        with suppress(KeyboardInterrupt, Exception):
            self._seconds[kind] += max(0.0, self._now() - begun)

    def _ask(self, request: Request) -> Reply | Ending:
        ready = self._next(request, self._position)
        retried = False
        while isinstance(ready, _Ready):
            self._position = ready.position
            result = self._send(ready)
            if result is None:
                # Another job has just found out that this provider must not be asked.
                retried = False
                ready = self._next(request, ready.position)
                continue
            if not isinstance(result, _Failure):
                return result
            step = self._steps[-1]
            demand = self._demand(result.kind.value)
            if demand is not None:
                step.action = "stop"
                return demand
            again = _explained(ready, result)
            wait = self._retry(step, again, result, request, retried)
            if wait is None and again is not ready:
                # The reason must not cost the job its retry.
                again, step.why = ready, None
                wait = self._retry(step, again, result, request, retried)
            if wait is not None:
                retried, ready = True, again
                if wait:
                    begun = self._now()
                    try:
                        self._sleep(wait)
                    finally:
                        self._add_time("pause", begun)
                if self._closed(ready.provider.name):
                    # Another job has found out more during the wait.
                    retried = False
                    ready = self._next(request, ready.position)
                    step.action = _onward(ready)
                continue
            if result.kind not in RETRY_ONCE | SWITCH_AT_ONCE:
                step.action = "stop"
                return Ending(Status.STOPPED, result.kind.value)
            used_up = self._used_up(result)
            retried = False
            ready = self._next(request, ready.position + 1)
            step.action = _onward(ready)
            if isinstance(ready, Ending) and ready.status is Status.STOPPED:
                # A payment demand comes before every limit of the job.
                return ready
            if used_up is not None:
                step.action, step.why = "stop", used_up
                return Ending(Status.BUDGET, used_up)
            if isinstance(ready, Ending) and step.why in JOB_LIMITS:
                # Only the job's own limit prevented the retry.
                return Ending(Status.BUDGET, step.why)
        return ready

    def _next(
        self, request: Request, start: int, *, look_only: bool = False
    ) -> _Ready | Ending:
        """Find the first usable provider from this position on, and note each skip."""
        demanding = self._breaker.payment()
        if demanding is not None:
            demand = ErrorKind.PAYMENT_REQUIRED.value
            fixed = self.mode is Mode.FIXED
            if not look_only:
                self._reasons[demanding] = demand
                action = "skip" if fixed else "stop"
                self._steps.append(Step(demanding, demand, action, "earlier_job"))
            if not fixed:
                return Ending(Status.STOPPED, demand)
            return self._unavailable()
        for position in range(start, len(self._providers)):
            provider = self._providers[position]
            name = provider.name
            own = replace(request, model=self._model or PROVIDERS[name].model)
            block = self._breaker.block(name)
            problem = None if block is None else block.kind.value
            if (
                block is not None
                and block.kind in STOP_RUN
                and self.mode is Mode.SWITCHING
            ):
                if not look_only:
                    self._steps.append(Step(name, problem, "stop", "earlier_job"))
                return Ending(Status.STOPPED, block.kind.value)
            if block is None:
                try:
                    # The whole conversation is searched for own keys again here.
                    tokens = tokens_needed(provider, own)
                except OwnKeyFound:
                    if not look_only:
                        self._steps.append(Step(name, ErrorKind.OWN_KEY.value, "stop"))
                    return Ending(Status.STOPPED, ErrorKind.OWN_KEY.value)
                except LimitReached as reached:
                    problem = reached.limit.value
                else:
                    return _Ready(position, provider, own, tokens)
            if not look_only:
                assert problem is not None
                self._reasons[name] = problem
                self._steps.append(
                    Step(
                        name,
                        problem,
                        "skip",
                        "earlier_failure" if block else "request_too_large",
                        wait_seconds=block.seconds if block else None,
                    )
                )
        return self._unavailable()

    def _unavailable(self) -> Ending:
        reasons = [f"{name}: {why}" for name, why in self._reasons.items()]
        return Ending(Status.UNAVAILABLE, ", ".join(reasons) or "no provider")

    def _send(self, ready: _Ready) -> Reply | Ending | _Failure | None:
        """Ask once. None means that this provider must not be asked any more."""
        step = Step(
            ready.provider.name,
            request=self.usage.requests,
            estimated_input_tokens=ready.tokens - ready.request.max_output_tokens,
        )

        vetoed = False
        # Set directly before the request is sent, so that our own checks do not count.
        sent: float | None = None

        def guard() -> float:
            nonlocal vetoed, sent
            own = ready.request.guard
            seconds = ready.request.timeout_seconds
            if own is not None:
                # The caller can also hold the request back, or shorten its timeout.
                vetoed = True
                given = _call(own)
                if given is None:
                    raise HeldBack
                seconds = min(seconds, given)
                vetoed = False
            now = self._now()
            left = self._deadline - now
            if left < SHORTEST_TIMEOUT or self._closed(step.provider):
                raise HeldBack
            sent = now
            step.timeout_seconds = min(seconds, left)
            return step.timeout_seconds

        self._steps.append(step)
        try:
            try:
                reply = complete(
                    ready.provider, replace(ready.request, guard=guard), self.usage
                )
            finally:
                if sent is not None:
                    self._add_time("request", sent)
        except HeldBack:
            # Nothing was sent or counted, so this is no step.
            self._steps.pop()
            if self._breaker.payment() is not None:
                return None
            if vetoed:
                # Before any other news, because a switch would ask the guard again.
                return Ending(Status.STOPPED, HELD_BACK)
            if self._closed(step.provider):
                return None
            return Ending(Status.BUDGET, "time")
        except LimitReached as reached:
            step.problem, step.action = reached.limit.value, "stop"
            if self.usage.requests == step.request:
                step.request = None
            else:
                step.input_tokens = self.usage.records[-1].input_tokens
            return Ending(Status.BUDGET, reached.limit.value)
        except ProviderError as error:
            step.problem = error.kind.value
            step.input_tokens = self.usage.records[-1].input_tokens
            self._reasons[step.provider] = error.kind.value
            wait = DEFAULT_WAIT if error.retry_after is None else error.retry_after
            self._breaker.note(step.provider, error.kind, wait)
            return _Failure(
                error.kind, error.retry_after, error.refusal, error.status is not None
            )
        step.input_tokens = self.usage.records[-1].input_tokens
        # The reply came, but the job has no right to it any more. Its usage stays counted.
        over = None
        if self.usage.tokens > self.usage.limits.max_tokens:
            over = Limit.TOKENS.value
        elif self._now() > self._deadline:
            over = "time"
        if over is not None:
            step.problem, step.action, step.why = over, "stop", "reply_not_used"
            return Ending(Status.BUDGET, over)
        step.action = ANSWERED
        return reply

    def _closed(self, provider: str) -> bool:
        """Whether this provider must not be asked again in this run of the program."""
        if self._breaker.payment() is not None:
            return True
        block = self._breaker.block(provider)
        return block is not None and block.seconds is None

    def _used_up(self, failure: _Failure) -> str | None:
        """Return the limit of the job that a failed request has used up."""
        if self.usage.tokens > self.usage.limits.max_tokens:
            return Limit.TOKENS.value
        if (
            failure.kind is ErrorKind.TIMEOUT
            and not failure.answered
            and self._deadline - self._now() < SHORTEST_TIMEOUT
        ):
            # The job ran out of time, so this is no failure of the provider.
            return "time"
        return None

    def _retry(
        self,
        step: Step,
        ready: _Ready,
        failure: _Failure,
        request: Request,
        retried: bool,
    ) -> float | None:
        """Return the seconds to wait before one more try, or None for no retry."""
        if failure.kind not in RETRY_ONCE:
            return None
        if retried:
            step.why = "already_retried"
            return None
        wait = DEFAULT_WAIT if failure.wait is None else failure.wait
        if failure.kind is ErrorKind.INVALID_REPLY:
            # The provider works, so there is nothing to wait for.
            wait = 0.0
        if wait > LONGEST_WAIT:
            step.why = "wait_too_long"
            return None
        if self._deadline - self._now() - wait < SHORTEST_TIMEOUT:
            step.why = "time"
            return None
        following = self._next(request, ready.position + 1, look_only=True)
        requests, tokens = 1, ready.tokens
        if isinstance(following, _Ready):
            # The retry may not use up what the next provider would need.
            requests, tokens = 2, tokens + following.tokens
        limits = self.usage.limits
        if self.usage.requests + requests > limits.max_requests:
            step.why = Limit.REQUESTS.value
            return None
        if self.usage.tokens + tokens > limits.max_tokens:
            step.why = Limit.TOKENS.value
            return None
        step.action, step.wait_seconds = "retry", wait
        return wait

    @property
    def switched(self) -> bool:
        """Whether another provider than the first one was asked."""
        first = self._providers[0].name if self._providers else None
        return any(item.requested.provider != first for item in self.usage.records)

    @property
    def comparison(self) -> str:
        """How the research comparison must treat this job. No job may be dropped."""
        if self.mode is Mode.SWITCHING:
            return "excluded"
        if self.ending is None or self.ending.status is Status.BUDGET:
            return "counted"
        if self.ending.status is Status.UNAVAILABLE:
            return "unavailable"
        return self.ending.status.value

    def record(self) -> dict[str, object]:
        """Return what happened, without any text, call ID or key."""
        # The last reply is not the final answer if the job then ended without one.
        final = self._answered if self.ending is None else None
        return {
            "mode": self.mode.value,
            "comparison": self.comparison,
            "allowed_providers": [provider.name for provider in self._providers],
            "tried_providers": list(
                dict.fromkeys(item.requested.provider for item in self.usage.records)
            ),
            "switched": self.switched,
            "final_provider": final.requested.provider if final else None,
            "final_model": final.answered if final else None,
            "ending": self.ending.status.value if self.ending else None,
            "reason": self.ending.reason if self.ending else None,
            "above_estimate": any(
                step.record()["above_estimate"] for step in self._steps
            ),
            "pause_seconds": round(self._seconds["pause"], 6),
            "request_seconds": round(self._seconds["request"], 6),
            "steps": [step.record() for step in self._steps],
            "usage": self.usage.record(),
        }
