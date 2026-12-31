"""Tests for waiting, one retry and switching. All services, keys and clocks are fake."""

import json
import math
from collections.abc import Callable
from dataclasses import replace

import pytest
from ai_wire import (
    DONE,
    GEMINI_DAY,
    GEMINI_KEY,
    GROQ_DONE,
    GROQ_KEY,
    Service,
    Step,
    answer,
    gemini_call,
    gemini_error,
    gemini_reply,
    groq_call,
    groq_error,
    groq_reply,
)
from provider_kit import LOOKUP
from test_ai_openrouter import ALL_KEYS, OPENROUTER_KEY
from test_ai_openrouter import reply as router_reply

from reproproof import ai_failover, ai_gemini
from reproproof.ai_failover import (
    ORDER,
    AiJob,
    Block,
    Breaker,
    Ending,
    Mode,
    Status,
    providers_for,
)
from reproproof.ai_http import Answer, Target
from reproproof.ai_provider import (
    AiLimits,
    AiUsage,
    ApiKey,
    ErrorKind,
    HeldBack,
    KeyRing,
    LimitReached,
    OwnKeyFound,
    ProviderError,
    Reply,
    Request,
    ToolResult,
    ToolResults,
    UserMessage,
    estimate_input_tokens,
    tokens_needed,
)
from reproproof.ai_settings import GEMINI, GROQ, OPENROUTER, PROVIDERS

REAL: dict[str, Callable[..., object]] = {
    "complete": ai_failover.complete,
    "adapter": ai_gemini.request_body,
}
HOSTS = {item.host: name for name, item in PROVIDERS.items()}
GOOD: dict[str, Step] = {
    "gemini": answer(200, gemini_reply(DONE)),
    "groq": answer(200, groq_reply(GROQ_DONE)),
    "openrouter": answer(200, router_reply(GROQ_DONE)),
}
CALLS: dict[str, Step] = {
    "gemini": answer(
        200,
        gemini_reply(gemini_call(name="alpha") | {"thoughtSignature": "Y2FsbA=="}),
    ),
    "groq": answer(
        200,
        groq_reply(
            {
                "tool_calls": [groq_call("fc_1", '{"name":"alpha"}')],
                "reasoning": "made-up thinking",
            },
            "tool_calls",
        ),
    ),
}


def http(name: str, status: int, wait: str | None = None) -> Answer:
    del name
    headers = {} if wait is None else {"retry-after": wait}
    return answer(status, {"error": {"code": status, "message": "made up"}}, headers)


def broken(name: str) -> Step:
    return {
        "gemini": answer(200, gemini_reply(gemini_call(limit=1))),
        "groq": answer(
            200, groq_reply({"tool_calls": [groq_call("x", "{")]}, "tool_calls")
        ),
        "openrouter": answer(
            200, router_reply({"tool_calls": [groq_call("x", "{")]}, "tool_calls")
        ),
    }[name]


def cut_off(name: str) -> Step:
    return {
        "gemini": answer(200, gemini_reply(DONE, finish="MAX_TOKENS")),
        "groq": answer(200, groq_reply(GROQ_DONE, "length")),
        "openrouter": answer(200, router_reply(GROQ_DONE, "length")),
    }[name]


def refused(name: str) -> Step:
    return {
        "gemini": answer(200, gemini_reply(DONE, finish="SAFETY")),
        "groq": answer(200, groq_reply(GROQ_DONE, "content_filter")),
        "openrouter": answer(200, router_reply(GROQ_DONE, "content_filter")),
    }[name]


def other_model(name: str) -> Step:
    return {
        "gemini": answer(200, gemini_reply(DONE, model="gemini-3.5-pro")),
        "groq": answer(200, groq_reply(GROQ_DONE, model="openai/other")),
        "openrouter": answer(200, router_reply(GROQ_DONE, model="nvidia/other")),
    }[name]


def own_key(name: str) -> Step:
    text = f"see {GROQ_KEY}"
    return {
        "gemini": answer(200, gemini_reply({"text": text})),
        "groq": answer(200, groq_reply({"content": text})),
        "openrouter": answer(200, router_reply({"content": text})),
    }[name]


def daily(name: str) -> Step:
    return {
        "gemini": gemini_error(429, GEMINI_DAY),
        "groq": groq_error(429, message="Limit reached on tokens per day (TPD)"),
        "openrouter": groq_error(429, message="free-models-per-day"),
    }[name]


class World:
    """Three fake services behind one sender, and one fake clock."""

    def __init__(self, **scripts: list[Step]) -> None:
        self.time = 1_000.0
        # How long each request takes.
        self.takes = 0.0
        # What happens elsewhere while a request is on its way.
        self.meanwhile: Callable[[], None] = lambda: None
        self.slept: list[float] = []
        self.order: list[str] = []
        self.services = {
            name: Service(*scripts.get(name, [GOOD[name]])) for name in ORDER
        }
        self.breaker = Breaker(lambda: self.time)

    def sender(
        self, target: Target, key: ApiKey, body: bytes, timeout: float
    ) -> Answer:
        name = HOSTS[target.host]
        self.order.append(name)
        self.time += self.takes
        self.meanwhile()
        return self.services[name](target, key, body, timeout)

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.time += seconds

    def job(
        self,
        *names: str,
        mode: Mode = Mode.SWITCHING,
        seconds: float = 600,
        limits: AiLimits | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> AiJob:
        return AiJob(
            providers_for(ALL_KEYS, names or ORDER, self.sender),
            self.breaker,
            mode=mode,
            seconds=seconds,
            limits=limits,
            now=lambda: self.time,
            sleep=sleep or self.sleep,
        )


def question(text: str = "Look up alpha.", *, output: int = 512) -> Request:
    return Request(
        GEMINI.model, "You help.", (UserMessage(text),), output, 60, (LOOKUP,)
    )


def after_call(request: Request, reply: Reply | Ending) -> Request:
    assert isinstance(reply, Reply)
    results = tuple(
        ToolResult(call.id, call.name, "1.0 and 2.0") for call in reply.message.calls
    )
    return replace(
        request, messages=(*request.messages, reply.message, ToolResults(results))
    )


def before(
    monkeypatch: pytest.MonkeyPatch, place: str, action: Callable[[], None]
) -> None:
    """Do something at the start of `complete`, or when Gemini's body is built."""
    module, name = {
        "complete": (ai_failover, "complete"),
        "adapter": (ai_gemini, "request_body"),
    }[place]
    real = REAL[place]

    def changed(*arguments: object, **named: object) -> object:
        action()
        return real(*arguments, **named)

    monkeypatch.setattr(module, name, changed)


def actions(job: AiJob) -> list[tuple[str, str | None, str]]:
    return [(step.provider, step.problem, step.action) for step in job.steps]


def needed(name: str, request: Request) -> int:
    (provider,) = providers_for(ALL_KEYS, (name,))
    return tokens_needed(provider, replace(request, model=PROVIDERS[name].model))


# What happens after each problem

RETRIED: list[tuple[Callable[[str], Step], ErrorKind, float]] = [
    (lambda name: http(name, 429, "7"), ErrorKind.RATE_LIMITED, 7),
    (lambda name: http(name, 503), ErrorKind.UNAVAILABLE, 2),
    (lambda name: TimeoutError(), ErrorKind.TIMEOUT, 2),
    (broken, ErrorKind.INVALID_REPLY, 0),
]
SWITCHED: list[tuple[Callable[[str], Step], ErrorKind]] = [
    (daily, ErrorKind.QUOTA_EXHAUSTED),
    (lambda name: http(name, 401), ErrorKind.AUTHENTICATION),
    (lambda name: http(name, 404), ErrorKind.MODEL_UNAVAILABLE),
]
STOPPED: list[tuple[Callable[[str], Step], ErrorKind]] = [
    (lambda name: http(name, 402), ErrorKind.PAYMENT_REQUIRED),
    (own_key, ErrorKind.OWN_KEY),
    (other_model, ErrorKind.MODEL_MISMATCH),
    (lambda name: http(name, 422), ErrorKind.INVALID_REQUEST),
    (refused, ErrorKind.REFUSED),
    (cut_off, ErrorKind.TRUNCATED),
    (lambda name: RuntimeError(), ErrorKind.UNKNOWN),
]


def test_every_kind_of_error_has_a_rule() -> None:
    kinds = [row[1] for row in RETRIED] + [row[1] for row in SWITCHED + STOPPED]
    assert sorted(kinds) == sorted(ErrorKind)


@pytest.mark.parametrize("name", ORDER)
@pytest.mark.parametrize(("make", "kind", "wait"), RETRIED)
def test_a_short_problem_gets_one_retry(
    name: str, make: Callable[[str], Step], kind: ErrorKind, wait: float
) -> None:
    world = World(**{name: [make(name), GOOD[name]]})
    job = world.job(name)
    reply = job.ask(question())
    assert isinstance(reply, Reply)
    assert reply.message.text == "Done."
    assert world.order == [name, name]
    assert world.slept == ([wait] if wait else [])
    assert actions(job) == [(name, kind.value, "retry"), (name, None, "answered")]
    assert job.steps[0].wait_seconds == wait
    assert not job.switched
    assert job.ending is None


@pytest.mark.parametrize(("make", "kind", "wait"), RETRIED)
def test_a_second_failure_switches(
    make: Callable[[str], Step], kind: ErrorKind, wait: float
) -> None:
    world = World(gemini=[make("gemini")])
    job = world.job()
    reply = job.ask(question())
    assert isinstance(reply, Reply)
    assert reply.requested == GROQ.model
    assert world.order == ["gemini", "gemini", "groq"]
    assert len(world.slept) == bool(wait)
    assert actions(job) == [
        ("gemini", kind.value, "retry"),
        ("gemini", kind.value, "switch"),
        ("groq", None, "answered"),
    ]
    assert job.steps[1].why == "already_retried"
    assert job.switched


@pytest.mark.parametrize("name", ("gemini", "groq"))
@pytest.mark.parametrize(("make", "kind"), SWITCHED)
def test_a_lasting_problem_of_one_provider_switches_at_once(
    name: str, make: Callable[[str], Step], kind: ErrorKind
) -> None:
    following = ORDER[ORDER.index(name) + 1]
    world = World(**{name: [make(name)]})
    job = world.job(name, following)
    assert isinstance(job.ask(question()), Reply)
    assert world.order == [name, following]
    assert world.slept == []
    assert actions(job)[0] == (name, kind.value, "switch")


@pytest.mark.parametrize("name", ORDER)
@pytest.mark.parametrize(("make", "kind"), STOPPED)
def test_a_serious_problem_stops_the_job(
    name: str, make: Callable[[str], Step], kind: ErrorKind
) -> None:
    world = World(**{name: [make(name)]})
    job = world.job(*ORDER[ORDER.index(name) :])
    ending = job.ask(question())
    assert ending == Ending(Status.STOPPED, kind.value)
    assert world.order == [name]
    assert world.slept == []
    assert actions(job) == [(name, kind.value, "stop")]
    # The job is over, also for another question.
    assert job.ask(question("Again")) is ending
    assert world.order == [name]
    assert job.record()["final_model"] is None


def test_a_request_too_large_for_one_minute_is_not_sent() -> None:
    world = World(gemini=[http("gemini", 401)])
    job = world.job()
    request = question("a" * 17_000)
    reply = job.ask(request)
    assert isinstance(reply, Reply)
    assert reply.requested == OPENROUTER.model
    assert world.order == ["gemini", "openrouter"]
    skip = job.steps[1]
    assert (skip.provider, skip.action, skip.request) == ("groq", "skip", None)
    assert (skip.problem, skip.why) == (
        "provider_tokens_per_minute",
        "request_too_large",
    )
    assert job.usage.requests == 2


# Waiting and time


@pytest.mark.parametrize(
    ("wait", "slept"), [("0", []), ("60", [60]), ("61", None), ("9000", None)]
)
def test_only_a_short_wait_is_waited_for(wait: str, slept: list[float] | None) -> None:
    world = World(gemini=[http("gemini", 429, wait), GOOD["gemini"]])
    job = world.job()
    assert isinstance(job.ask(question()), Reply)
    if slept is None:
        assert world.order == ["gemini", "groq"]
        assert job.steps[0].why == "wait_too_long"
        assert world.slept == []
    else:
        assert world.order == ["gemini", "gemini"]
        assert world.slept == slept


@pytest.mark.parametrize(("seconds", "again"), [(8.0, True), (7.9, False)])
def test_no_wait_is_longer_than_the_job(seconds: float, again: bool) -> None:
    world = World(gemini=[http("gemini", 429, "7"), GOOD["gemini"]])
    job = world.job(seconds=seconds)
    assert isinstance(job.ask(question()), Reply)
    assert world.order == ["gemini", "gemini" if again else "groq"]
    assert job.steps[0].why == (None if again else "time")


def test_a_timeout_is_never_longer_than_the_time_left() -> None:
    world = World(gemini=[TimeoutError(), CALLS["gemini"]])
    world.takes = 30
    job = world.job(seconds=80)
    request = question()
    reply = job.ask(request)
    # 30 seconds for the first request, 2 for the wait and 30 for the second one.
    assert world.services["gemini"].timeouts == [60, 48]
    world.takes = 18
    assert isinstance(job.ask(after_call(request, reply)), Reply)
    assert world.services["gemini"].timeouts == [60, 48, 18]
    assert [step.timeout_seconds for step in job.steps] == [60, 48, 18]
    ending = job.ask(after_call(request, reply))
    assert ending == Ending(Status.BUDGET, "time")
    assert len(world.order) == 3


@pytest.mark.parametrize("names", [("gemini",), ORDER])
@pytest.mark.parametrize("left", [10.0, 10.9, 11.0])
def test_a_job_without_time_is_no_failure_of_the_provider(
    names: tuple[str, ...], left: float
) -> None:
    fixed = len(names) == 1
    world = World(gemini=[TimeoutError()])
    world.takes = 10
    mode = Mode.FIXED if fixed else Mode.SWITCHING
    job = world.job(*names, mode=mode, seconds=left)
    assert job.ask(question()) == Ending(Status.BUDGET, "time")
    # With one second left, the next provider is asked, but its reply comes too late.
    assert world.order == ["gemini", "groq"][: 1 if fixed or left < 11 else 2]
    assert job.comparison == ("counted" if fixed else "excluded")


@pytest.mark.parametrize(
    ("step", "ending"),
    [
        (TimeoutError(), Ending(Status.BUDGET, "time")),
        (http("gemini", 503), Ending(Status.UNAVAILABLE, "gemini: unavailable")),
        # No connection at all.
        (
            ProviderError(ErrorKind.UNAVAILABLE),
            Ending(Status.UNAVAILABLE, "gemini: unavailable"),
        ),
    ],
)
def test_a_second_failure_at_the_end_of_the_time(step: Step, ending: Ending) -> None:
    # Only a timeout can come from the job's own time. A second 503 is an outage.
    world = World(gemini=[step])
    world.takes = 10
    job = world.job("gemini", mode=Mode.FIXED, seconds=22.5)
    assert job.ask(question()) == ending
    assert world.order == ["gemini", "gemini"]


def test_two_timeouts_with_time_left_are_an_outage() -> None:
    world = World(gemini=[TimeoutError()])
    world.takes = 10
    job = world.job("gemini", mode=Mode.FIXED, seconds=24)
    assert job.ask(question()) == Ending(Status.UNAVAILABLE, "gemini: timeout")
    assert world.order == ["gemini", "gemini"]
    assert job.comparison == "unavailable"


@pytest.mark.parametrize(
    ("seconds", "most", "ending", "comparison"),
    [
        (600, 8, Ending(Status.UNAVAILABLE, "gemini: unavailable"), "unavailable"),
        (10.5, 8, Ending(Status.BUDGET, "time"), "counted"),
        (600, 1, Ending(Status.BUDGET, "max_requests"), "counted"),
    ],
)
def test_a_retry_that_only_the_job_prevents_is_no_outage(
    seconds: float, most: int, ending: Ending, comparison: str
) -> None:
    world = World(gemini=[http("gemini", 503)])
    world.takes = 10
    limits = AiLimits(max_requests=most)
    job = world.job("gemini", mode=Mode.FIXED, seconds=seconds, limits=limits)
    assert job.ask(question()) == ending
    assert job.comparison == comparison


@pytest.mark.parametrize(
    "kind",
    [ErrorKind.PAYMENT_REQUIRED, ErrorKind.OWN_KEY, ErrorKind.QUOTA_EXHAUSTED],
)
@pytest.mark.parametrize("mode", list(Mode))
def test_the_deadline_does_not_hide_news_about_the_provider(
    monkeypatch: pytest.MonkeyPatch, kind: ErrorKind, mode: Mode
) -> None:
    world = World()

    def news() -> None:
        world.breaker.note("gemini", kind, 0)
        world.time += 6

    before(monkeypatch, "adapter", news)
    job = world.job("gemini", mode=mode, seconds=5)
    ending = job.ask(question())
    assert world.order == []
    if mode is Mode.SWITCHING and kind is not ErrorKind.QUOTA_EXHAUSTED:
        assert ending == Ending(Status.STOPPED, kind.value)
        assert actions(job) == [("gemini", kind.value, "stop")]
    else:
        assert ending == Ending(Status.UNAVAILABLE, f"gemini: {kind.value}")
        assert actions(job) == [("gemini", kind.value, "skip")]


@pytest.mark.parametrize("kind", [ErrorKind.PAYMENT_REQUIRED, ErrorKind.OWN_KEY])
def test_a_timeout_at_the_deadline_does_not_hide_a_payment_demand(
    kind: ErrorKind,
) -> None:
    world = World(gemini=[TimeoutError()])
    world.takes = 5
    world.meanwhile = lambda: world.breaker.note("groq", kind, 0)
    job = world.job(seconds=5)
    assert job.ask(question()) == Ending(Status.STOPPED, kind.value)
    # A payment demand anywhere stops the job. An own key counts when it would switch.
    payment = kind is ErrorKind.PAYMENT_REQUIRED
    assert actions(job) == [
        ("gemini", "timeout", "stop" if payment else "give_up"),
        ("groq", kind.value, "stop"),
    ]


@pytest.mark.parametrize("mode", list(Mode))
def test_news_during_a_late_reply_is_not_hidden(mode: Mode) -> None:
    world = World()
    world.takes = 6
    world.meanwhile = lambda: world.breaker.note(
        "gemini", ErrorKind.PAYMENT_REQUIRED, 0
    )
    job = world.job("gemini", mode=mode, seconds=5)
    ending = job.ask(question())
    if mode is Mode.FIXED:
        assert ending == Ending(Status.BUDGET, "time")
        return
    assert ending == Ending(Status.STOPPED, "payment_required")
    assert actions(job) == [
        ("gemini", "time", "stop"),
        ("gemini", "payment_required", "stop"),
    ]


@pytest.mark.parametrize("kind", [ErrorKind.PAYMENT_REQUIRED, ErrorKind.OWN_KEY])
@pytest.mark.parametrize(
    ("step", "problem"),
    [
        (http("gemini", 401), "authentication"),
        (http("gemini", 429, "61"), "rate_limited"),
        (http("gemini", 503), "unavailable"),
        (TimeoutError(), "timeout"),
        (broken("gemini"), "invalid_reply"),
        (cut_off("gemini"), "truncated"),
    ],
)
def test_a_job_never_switches_away_from_a_payment_demand(
    kind: ErrorKind, step: Step, problem: str
) -> None:
    world = World(gemini=[step])
    world.meanwhile = lambda: world.breaker.note("gemini", kind, 0)
    job = world.job()
    assert job.ask(question()) == Ending(Status.STOPPED, kind.value)
    assert world.order == ["gemini"]
    assert world.slept == []
    assert actions(job) == [
        ("gemini", problem, "stop"),
        ("gemini", kind.value, "stop"),
    ]


def test_a_good_reply_stays_good_but_is_the_last_one() -> None:
    world = World()
    world.meanwhile = lambda: world.breaker.note(
        "gemini", ErrorKind.PAYMENT_REQUIRED, 0
    )
    job = world.job()
    assert isinstance(job.ask(question()), Reply)
    assert job.ask(question()) == Ending(Status.STOPPED, "payment_required")
    assert world.order == ["gemini"]


def test_the_guard_of_the_caller_still_counts() -> None:
    def refuse(error: Exception) -> Callable[[], float]:
        def guard() -> float:
            raise error

        return guard

    def give(value: object) -> Callable[[], float]:
        return lambda: value  # type: ignore[return-value]

    errors = (
        HeldBack(),
        TimeoutError(),
        RuntimeError(),
        ProviderError(ErrorKind.PAYMENT_REQUIRED),
    )
    values = (0.0, -1, math.nan, None, "5", True)
    # A broken guard is no failure of the provider, and nothing is sent or counted.
    for guard in (*map(refuse, errors), *map(give, values)):
        world = World()
        job = world.job()
        ending = job.ask(replace(question(), guard=guard))
        assert ending == Ending(Status.STOPPED, "held_back_by_caller")
        assert world.order == []
        assert job.usage.requests == 0
        assert job.steps == ()
        assert world.breaker.block("gemini") is None
    world = World()

    def slow() -> float:
        world.time += 6
        return 7.0

    # The caller agrees, but the time is over by then.
    job = world.job(seconds=5)
    assert job.ask(replace(question(), guard=slow)) == Ending(Status.BUDGET, "time")
    assert world.order == []
    world = World()
    job = world.job()
    assert isinstance(job.ask(replace(question(), guard=lambda: 7.0)), Reply)
    assert isinstance(job.ask(replace(question(), guard=lambda: 700.0)), Reply)
    assert world.services["gemini"].timeouts == [7.0, 60]
    assert [step.timeout_seconds for step in job.steps] == [7.0, 60]


@pytest.mark.parametrize("over", [False, True])
@pytest.mark.parametrize("mode", list(Mode))
def test_a_failed_reply_above_the_token_budget_ends_the_job(
    over: bool, mode: Mode
) -> None:
    body: dict[str, object] = {
        "error": {"code": 429, "message": "free-models-per-day"},
        "usage": {"prompt_tokens": 30_000 + over, "completion_tokens": 0},
    }
    world = World(openrouter=[answer(429, body)])
    job = world.job("openrouter", mode=mode)
    ending = job.ask(question())
    assert job.usage.tokens == 30_000 + over
    if over:
        assert ending == Ending(Status.BUDGET, "max_tokens")
        assert actions(job) == [("openrouter", "quota_exhausted", "stop")]
        assert job.steps[0].why == "max_tokens"
    else:
        assert ending == Ending(Status.UNAVAILABLE, "openrouter: quota_exhausted")
    if mode is Mode.FIXED:
        assert job.comparison == ("counted" if over else "unavailable")


def test_a_payment_demand_above_the_token_budget_stays_one() -> None:
    body: dict[str, object] = {
        "error": {"code": 402, "message": "made up"},
        "usage": {"prompt_tokens": 30_001, "completion_tokens": 0},
    }
    world = World(openrouter=[answer(402, body)])
    job = world.job("openrouter", mode=Mode.FIXED)
    assert job.ask(question()) == Ending(Status.STOPPED, "payment_required")


@pytest.mark.parametrize(
    ("step", "ending"),
    [
        (http("gemini", 408, "61"), Ending(Status.UNAVAILABLE, "gemini: timeout")),
        (http("gemini", 408, "60"), Ending(Status.BUDGET, "time")),
        (http("gemini", 408), Ending(Status.BUDGET, "time")),
        (TimeoutError(), Ending(Status.BUDGET, "time")),
    ],
)
def test_a_long_wait_at_the_end_of_the_time_is_an_outage(
    step: Step, ending: Ending
) -> None:
    world = World(gemini=[step])
    world.takes = 10
    job = world.job("gemini", mode=Mode.FIXED, seconds=10.5)
    assert job.ask(question()) == ending


def test_a_loaded_key_is_in_no_other_part_of_a_request() -> None:
    fixed = (
        ("gemini", "generativelanguage.googleapis.com"),
        ("gemini", "Content-Type:application/json"),
        ("gemini", "Accept-Encoding:identity"),
        ("groq", "openai/v1/chat/completions"),
    )
    for name, value in fixed:
        world = World()
        providers = providers_for(KeyRing({name: ApiKey(value)}), sender=world.sender)
        job = AiJob(providers, world.breaker, mode=Mode.SWITCHING, seconds=60)
        assert job.ask(question()) == Ending(Status.STOPPED, "own_key")
        assert world.order == []


@pytest.mark.parametrize("kind", [ErrorKind.PAYMENT_REQUIRED, ErrorKind.OWN_KEY])
@pytest.mark.parametrize(
    "limits", [AiLimits(max_requests=1), AiLimits(max_tokens=1_000), None]
)
def test_the_limits_of_the_job_do_not_hide_a_payment_demand(
    kind: ErrorKind, limits: AiLimits | None
) -> None:
    world = World(gemini=[http("gemini", 503)])
    world.takes = 10
    payment = kind is ErrorKind.PAYMENT_REQUIRED
    if payment:
        # Known earlier, it would stop the job before the first request.
        world.meanwhile = lambda: world.breaker.note("groq", kind, 0)
    else:
        world.breaker.note("groq", kind, 0)
    seconds = 600 if limits else 10.5
    job = world.job(limits=limits, seconds=seconds)
    assert job.ask(question()) == Ending(Status.STOPPED, kind.value)
    assert payment or job.steps[0].why in ai_failover.JOB_LIMITS
    assert world.order == ["gemini"]


def test_a_provider_after_a_held_back_retry_gets_its_own_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(gemini=[broken("gemini")], groq=[broken("groq"), GOOD["groq"]])

    def news() -> None:
        if world.order == ["gemini"]:
            world.breaker.note("gemini", ErrorKind.QUOTA_EXHAUSTED, 0)

    before(monkeypatch, "adapter", news)
    job = world.job("gemini", "groq")
    assert isinstance(job.ask(question()), Reply)
    assert world.order == ["gemini", "groq", "groq"]


def test_a_wait_that_is_always_too_long_is_an_outage() -> None:
    world = World(gemini=[http("gemini", 503, "61")])
    job = world.job("gemini", mode=Mode.FIXED, seconds=30)
    assert job.ask(question()) == Ending(Status.UNAVAILABLE, "gemini: unavailable")


@pytest.mark.parametrize("place", ["complete", "adapter"])
@pytest.mark.parametrize("passed", [4.0, 4.5, 6.0])
def test_a_request_is_not_sent_after_the_time_of_the_job(
    monkeypatch: pytest.MonkeyPatch, place: str, passed: float
) -> None:
    world = World()

    def slow() -> None:
        world.time += passed

    before(monkeypatch, place, slow)
    job = world.job(seconds=5)
    result = job.ask(question())
    if passed == 4.0:
        assert isinstance(result, Reply)
        assert world.services["gemini"].timeouts == [1.0]
        assert job.steps[0].timeout_seconds == 1.0
        return
    assert result == Ending(Status.BUDGET, "time")
    assert world.order == []
    # Nothing was sent, so nothing is counted.
    assert job.usage.requests == job.usage.tokens == 0
    assert job.steps == ()
    assert job.record()["tried_providers"] == []


@pytest.mark.parametrize(("takes", "late"), [(5.0, False), (6.0, True)])
def test_a_reply_after_the_time_of_the_job_is_not_used(
    takes: float, late: bool
) -> None:
    world = World(gemini=[CALLS["gemini"]])
    world.takes = takes
    job = world.job(seconds=5)
    result = job.ask(question())
    assert isinstance(result, Reply) is not late
    # The usage counts either way.
    assert job.usage.records[0].input_tokens == 120
    if late:
        assert result == Ending(Status.BUDGET, "time")
        assert actions(job) == [("gemini", "time", "stop")]
        assert job.steps[0].why == "reply_not_used"
        assert job.record()["final_model"] is None


@pytest.mark.parametrize("over", [0, 1])
def test_a_reply_above_the_token_budget_is_not_used(over: int) -> None:
    request = question()
    need = needed("gemini", request)
    body = gemini_reply(DONE)
    body["usageMetadata"] = {"promptTokenCount": need, "candidatesTokenCount": over}
    world = World(gemini=[answer(200, body)])
    job = world.job(limits=AiLimits(max_tokens=need))
    result = job.ask(request)
    assert job.usage.tokens == need + over
    if over:
        assert result == Ending(Status.BUDGET, "max_tokens")
        assert actions(job) == [("gemini", "max_tokens", "stop")]
        assert job.record()["final_model"] is None
    else:
        assert isinstance(result, Reply)


@pytest.mark.parametrize("place", ["complete", "adapter"])
@pytest.mark.parametrize(
    ("kind", "order"),
    [
        (ErrorKind.PAYMENT_REQUIRED, []),
        (ErrorKind.OWN_KEY, []),
        (ErrorKind.QUOTA_EXHAUSTED, ["groq"]),
        (ErrorKind.AUTHENTICATION, ["groq"]),
        (ErrorKind.MODEL_UNAVAILABLE, ["groq"]),
    ],
)
def test_news_from_another_job_holds_back_a_prepared_request(
    monkeypatch: pytest.MonkeyPatch, place: str, kind: ErrorKind, order: list[str]
) -> None:
    world = World()
    before(monkeypatch, place, lambda: world.breaker.note("gemini", kind, 0))
    job = world.job()
    result = job.ask(question())
    assert world.order == order
    assert job.usage.requests == len(order)
    if order:
        assert isinstance(result, Reply)
        assert actions(job) == [
            ("gemini", kind.value, "skip"),
            ("groq", None, "answered"),
        ]
        assert job.steps[1].request == 0
    else:
        assert result == Ending(Status.STOPPED, kind.value)
    # The same in the fixed-model mode, without a switch.
    world = World()
    before(monkeypatch, place, lambda: world.breaker.note("gemini", kind, 0))
    fixed = world.job("gemini", mode=Mode.FIXED)
    assert fixed.ask(question()) == Ending(Status.UNAVAILABLE, f"gemini: {kind.value}")
    assert world.order == []


def test_only_the_last_request_can_be_withdrawn() -> None:
    usage = AiUsage()
    first = usage.reserve(GEMINI.model, 10)
    second = usage.reserve(GROQ.model, 20)
    with pytest.raises(ValueError):
        usage.withdraw(first)
    usage.withdraw(second)
    assert (usage.requests, usage.tokens) == (1, 10)


def test_a_moment_is_too_short_for_a_request() -> None:
    world = World()
    job = world.job(seconds=10)
    world.time += 9.5
    assert job.ask(question()) == Ending(Status.BUDGET, "time")
    assert world.order == []


def test_the_user_can_stop_a_wait() -> None:
    def stop(seconds: float) -> None:
        raise KeyboardInterrupt

    world = World(gemini=[http("gemini", 429)])
    job = world.job(sleep=stop)
    with pytest.raises(KeyboardInterrupt):
        job.ask(question())
    assert job.ending == Ending(Status.INTERRUPTED, "interrupted")
    assert actions(job) == [("gemini", "rate_limited", "retry")]
    assert job.ask(question()) is job.ending
    assert world.order == ["gemini"]


def test_the_user_can_stop_a_request() -> None:
    world = World(gemini=[KeyboardInterrupt()])
    job = world.job("gemini", mode=Mode.FIXED)
    with pytest.raises(KeyboardInterrupt):
        job.ask(question())
    assert actions(job) == [("gemini", "interrupted", "stop")]
    assert job.usage.records[0].outcome == "interrupted"
    assert job.record()["ending"] == "interrupted"
    assert job.comparison == "interrupted"


# One budget for all providers


def test_retries_and_switches_use_the_same_budget() -> None:
    world = World(gemini=[broken("gemini")], groq=[broken("groq")])
    job = world.job()
    assert isinstance(job.ask(question()), Reply)
    assert world.order == ["gemini", "gemini", "groq", "groq", "openrouter"]
    assert job.usage.requests == 5
    models = [record.requested.provider for record in job.usage.records]
    assert models == world.order
    assert job.usage.tokens == sum(item.counted_tokens for item in job.usage.records)


@pytest.mark.parametrize(("most", "again"), [(2, False), (3, True)])
def test_a_retry_leaves_a_request_for_the_next_provider(most: int, again: bool) -> None:
    world = World(gemini=[http("gemini", 503)])
    job = world.job(limits=AiLimits(max_requests=most))
    reply = job.ask(question())
    assert isinstance(reply, Reply)
    assert reply.requested == GROQ.model
    assert world.order == ["gemini"] * (1 + again) + ["groq"]
    if not again:
        assert job.steps[0].why == "max_requests"
        assert world.slept == []


@pytest.mark.parametrize("missing", [0, 1])
def test_two_timeouts_leave_tokens_for_the_next_provider(missing: int) -> None:
    request = question()
    first, second = needed("gemini", request), needed("groq", request)
    world = World(gemini=[TimeoutError()])
    limits = AiLimits(max_tokens=2 * first + second - missing)
    job = world.job(limits=limits)
    reply = job.ask(request)
    # Each timeout keeps its full reservation, and the switch still works.
    assert isinstance(reply, Reply)
    assert reply.requested == GROQ.model
    assert world.order == ["gemini"] * (2 - missing) + ["groq"]
    timeouts = [item for item in job.usage.records if item.outcome == "timeout"]
    assert [item.counted_tokens for item in timeouts] == [first] * (2 - missing)
    assert all(item.estimated for item in timeouts)


def test_a_skipped_provider_does_not_count_as_the_next_one() -> None:
    world = World(gemini=[http("gemini", 503), GOOD["gemini"]])
    world.breaker.note("groq", ErrorKind.AUTHENTICATION, 0)
    job = world.job("gemini", "groq", limits=AiLimits(max_requests=2))
    assert isinstance(job.ask(question()), Reply)
    assert world.order == ["gemini", "gemini"]
    # Looking ahead is not a skip.
    assert [step.provider for step in job.steps] == ["gemini", "gemini"]


def test_without_a_next_provider_only_the_job_budget_counts() -> None:
    world = World(gemini=[TimeoutError()])
    job = world.job("gemini", mode=Mode.FIXED, limits=AiLimits(max_requests=2))
    ending = job.ask(question())
    assert world.order == ["gemini", "gemini"]
    assert ending == Ending(Status.UNAVAILABLE, "gemini: timeout")
    world = World(gemini=[TimeoutError()])
    request = question()
    limits = AiLimits(max_tokens=2 * needed("gemini", request) - 1)
    job = world.job("gemini", mode=Mode.FIXED, limits=limits)
    # The job's own budget prevented the retry.
    assert job.ask(request) == Ending(Status.BUDGET, "max_tokens")
    assert world.order == ["gemini"]
    assert job.steps[0].why == "max_tokens"
    assert (job.steps[0].action, job.comparison) == ("give_up", "counted")


def test_a_used_up_budget_ends_the_job() -> None:
    world = World()
    job = world.job(limits=AiLimits(max_requests=1))
    assert isinstance(job.ask(question()), Reply)
    ending = job.ask(question())
    assert ending == Ending(Status.BUDGET, "max_requests")
    assert world.order == ["gemini"]
    assert job.steps[-1].request is None
    assert job.record()["final_model"] is None
    job = world.job(limits=AiLimits(max_tokens=100))
    assert job.ask(question()) == Ending(Status.BUDGET, "max_tokens")
    world = World(groq=[CALLS["groq"]])
    job = world.job("groq", limits=AiLimits(max_tool_calls=1))
    first = job.ask(question())
    world.services["groq"].script = (
        answer(
            200,
            groq_reply(
                {"tool_calls": [groq_call("fc_2", '{"name":"beta"}')]}, "tool_calls"
            ),
        ),
    )
    ending = job.ask(after_call(question(), first))
    assert ending == Ending(Status.BUDGET, "max_tool_calls")
    assert job.steps[-1].request == 1


# The conversation goes along


def test_a_switch_keeps_the_conversation_and_the_tool_results() -> None:
    world = World(
        gemini=[CALLS["gemini"], TimeoutError()],
        groq=[CALLS["groq"], http("groq", 401)],
    )
    job = world.job()
    request = question()
    first = job.ask(request)
    request = after_call(request, first)
    second = job.ask(request)
    assert isinstance(second, Reply)
    assert second.requested == GROQ.model
    sent = json.dumps(world.services["groq"].bodies[0])
    assert "Look up alpha." in sent
    assert "1.0 and 2.0" in sent
    # The data of one provider is not for another one.
    assert "Y2FsbA==" not in sent
    request = after_call(request, second)
    third = job.ask(request)
    assert isinstance(third, Reply)
    assert third.requested == OPENROUTER.model
    body = world.services["openrouter"].bodies[0]
    sent = json.dumps(body)
    assert sent.count("1.0 and 2.0") == 2
    assert "made-up thinking" not in sent
    assert "Y2FsbA==" not in sent
    # Both calls are there once, each with its result, and none was asked for again.
    messages = body["messages"]
    assert isinstance(messages, list)
    calls = [call["id"] for item in messages for call in item.get("tool_calls", ())]
    results = [item["tool_call_id"] for item in messages if item["role"] == "tool"]
    assert len(set(calls)) == 2
    assert calls == results
    assert job.usage.tool_calls == 2
    assert world.order == ["gemini"] * 3 + ["groq"] * 2 + ["openrouter"]


def test_data_of_another_provider_does_not_make_a_request_too_large() -> None:
    call = gemini_call(name="alpha") | {"thoughtSignature": "QUJD" * 4_000}
    world = World(
        gemini=[answer(200, gemini_reply(call)), http("gemini", 401)],
    )
    job = world.job()
    request = question()
    reply = job.ask(after_call(request, job.ask(request)))
    assert isinstance(reply, Reply)
    assert reply.requested == GROQ.model


def test_a_job_never_goes_back() -> None:
    world = World(gemini=[http("gemini", 429, "5"), http("gemini", 429, "5")])
    job = world.job()
    assert isinstance(job.ask(question()), Reply)
    # Gemini could be used again by now.
    world.time += 100
    assert world.breaker.block("gemini") is None
    assert isinstance(job.ask(question()), Reply)
    world.services["groq"].script = (http("groq", 401),)
    world.services["openrouter"].script = (http("openrouter", 401),)
    ending = job.ask(question())
    assert ending == Ending(
        Status.UNAVAILABLE,
        "gemini: rate_limited, groq: authentication, openrouter: authentication",
    )
    assert world.order.count("gemini") == 2
    assert actions(job)[-1] == ("openrouter", "authentication", "give_up")


def test_own_keys_are_searched_for_before_every_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (GEMINI_KEY, GROQ_KEY, OPENROUTER_KEY):
        world = World()
        job = world.job()
        ending = job.ask(question(f"use {key}"))
        assert ending == Ending(Status.STOPPED, "own_key")
        assert world.order == []
        assert not ALL_KEYS.found_in(json.dumps(job.record()), repr(job.steps))
    # The search before a switch does not depend on the one in `complete`.
    seen: list[str] = []

    def spy(provider: ai_failover.LiveProvider, request: Request) -> int:
        seen.append(provider.name)
        if provider.name == "groq" and len(seen) > 1:
            raise OwnKeyFound(["message 1"])
        return tokens_needed(provider, request)

    monkeypatch.setattr(ai_failover, "tokens_needed", spy)
    world = World(gemini=[http("gemini", 401)])
    job = world.job()
    assert job.ask(question()) == Ending(Status.STOPPED, "own_key")
    assert world.order == ["gemini"]
    assert actions(job)[-1] == ("groq", "own_key", "stop")


def test_the_check_before_sending_reserves_nothing() -> None:
    (provider,) = providers_for(ALL_KEYS, ("groq",))
    request = replace(question(), model=GROQ.model)
    assert tokens_needed(provider, request) == estimate_input_tokens(request) + 512
    with pytest.raises(OwnKeyFound) as found:
        tokens_needed(provider, replace(request, system=GEMINI_KEY))
    trace = found.value.__traceback__
    while trace is not None:
        if trace.tb_frame.f_code.co_name == "tokens_needed":
            assert GEMINI_KEY not in repr(trace.tb_frame.f_locals)
        trace = trace.tb_next
    large = replace(request, messages=(UserMessage("a" * 17_000),))
    with pytest.raises(LimitReached):
        tokens_needed(provider, large)


def test_a_wrong_request_is_an_error_of_the_caller() -> None:
    world = World()
    job = world.job()
    reply = job.ask(question())
    assert isinstance(reply, Reply)
    # The class refuses such a request itself, so it is damaged after it was built.
    wrong = question()
    object.__setattr__(wrong, "max_output_tokens", 0)
    with pytest.raises(ValueError, match="positive integer"):
        job.ask(wrong)
    assert job.ending is None
    assert world.order == ["gemini"]
    assert job.usage.requests == len(job.steps) == 1
    assert isinstance(job.ask(question()), Reply)


# The circuit breaker


@pytest.mark.parametrize(("make", "kind"), SWITCHED)
def test_a_lasting_problem_is_remembered_for_the_whole_run(
    make: Callable[[str], Step], kind: ErrorKind
) -> None:
    world = World(gemini=[make("gemini"), GOOD["gemini"]])
    assert isinstance(world.job().ask(question()), Reply)
    world.time += 1_000_000
    assert world.breaker.block("gemini") == Block(kind, None)
    later = world.job()
    assert isinstance(later.ask(question()), Reply)
    assert world.order == ["gemini", "groq", "groq"]
    assert actions(later)[0] == ("gemini", kind.value, "skip")
    skip = later.record()["steps"]
    assert isinstance(skip, list)
    assert skip[0]["why"] == "earlier_failure"
    assert skip[0]["wait_seconds"] is None
    assert later.switched
    assert later.record()["tried_providers"] == ["groq"]


@pytest.mark.parametrize(("status", "wait"), [(429, 40.0), (503, 40.0), (503, None)])
def test_a_busy_provider_is_skipped_until_its_time_has_passed(
    status: int, wait: float | None
) -> None:
    busy = http("gemini", status, None if wait is None else str(int(wait)))
    world = World(gemini=[busy, busy, GOOD["gemini"]])
    assert isinstance(world.job().ask(question()), Reply)
    seconds = wait or 2.0
    kind = ErrorKind.RATE_LIMITED if status == 429 else ErrorKind.UNAVAILABLE
    assert world.breaker.block("gemini") == Block(kind, seconds)
    world.time += seconds - 0.5
    second = world.job()
    assert isinstance(second.ask(question()), Reply)
    assert actions(second)[0] == ("gemini", kind.value, "skip")
    assert second.steps[0].wait_seconds == 0.5
    world.time += 0.5
    third = world.job()
    assert isinstance(third.ask(question()), Reply)
    assert actions(third) == [("gemini", None, "answered")]


@pytest.mark.parametrize(
    "make",
    [lambda name: TimeoutError(), broken, cut_off, refused, other_model],
)
def test_other_problems_do_not_block_a_provider(make: Callable[[str], Step]) -> None:
    world = World(gemini=[make("gemini")])
    world.job().ask(question())
    assert world.breaker.block("gemini") is None


@pytest.mark.parametrize(
    ("make", "kind"),
    [
        (lambda name: http(name, 402), ErrorKind.PAYMENT_REQUIRED),
        (own_key, ErrorKind.OWN_KEY),
    ],
)
def test_no_later_job_asks_or_replaces_a_provider_that_wanted_money(
    make: Callable[[str], Step], kind: ErrorKind
) -> None:
    world = World(gemini=[make("gemini")])
    world.job().ask(question())
    later = world.job()
    assert later.ask(question()) == Ending(Status.STOPPED, kind.value)
    assert world.order == ["gemini"]
    assert actions(later) == [("gemini", kind.value, "stop")]
    fixed = world.job("gemini", mode=Mode.FIXED)
    assert fixed.ask(question()) == Ending(Status.UNAVAILABLE, f"gemini: {kind.value}")
    assert world.order == ["gemini"]


def test_the_most_serious_block_stays() -> None:
    clock = [0.0]
    breaker = Breaker(lambda: clock[0])
    breaker.note("groq", ErrorKind.RATE_LIMITED, 50)
    breaker.note("groq", ErrorKind.UNAVAILABLE, 5)
    assert breaker.block("groq") == Block(ErrorKind.RATE_LIMITED, 50)
    breaker.note("groq", ErrorKind.UNAVAILABLE, 70)
    assert breaker.block("groq") == Block(ErrorKind.UNAVAILABLE, 70)
    breaker.note("groq", ErrorKind.QUOTA_EXHAUSTED, 5)
    breaker.note("groq", ErrorKind.RATE_LIMITED, 5)
    assert breaker.block("groq") == Block(ErrorKind.QUOTA_EXHAUSTED, None)
    breaker.note("groq", ErrorKind.OWN_KEY, 0)
    assert breaker.block("groq") == Block(ErrorKind.OWN_KEY, None)
    breaker.note("groq", ErrorKind.PAYMENT_REQUIRED, 0)
    breaker.note("groq", ErrorKind.AUTHENTICATION, 0)
    breaker.note("groq", ErrorKind.OWN_KEY, 0)
    assert breaker.block("groq") == Block(ErrorKind.PAYMENT_REQUIRED, None)
    assert breaker.block("gemini") is None


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (ErrorKind.QUOTA_EXHAUSTED, ["gemini", "groq"]),
        (ErrorKind.PAYMENT_REQUIRED, ["gemini"]),
    ],
)
def test_news_from_another_job_during_a_wait_is_used(
    kind: ErrorKind, expected: list[str]
) -> None:
    world = World(gemini=[http("gemini", 503)])

    def meanwhile(seconds: float) -> None:
        world.sleep(seconds)
        world.breaker.note("gemini", kind, 0)

    job = world.job(sleep=meanwhile)
    job.ask(question())
    assert world.order == expected
    action = "switch" if len(expected) > 1 else "give_up"
    assert actions(job)[0] == ("gemini", "unavailable", action)


def test_a_provider_reached_after_such_news_still_gets_its_retry() -> None:
    world = World(gemini=[http("gemini", 503)], groq=[broken("groq"), GOOD["groq"]])

    def meanwhile(seconds: float) -> None:
        world.sleep(seconds)
        world.breaker.note("gemini", ErrorKind.QUOTA_EXHAUSTED, 0)

    job = world.job("gemini", "groq", sleep=meanwhile)
    assert isinstance(job.ask(question()), Reply)
    assert world.order == ["gemini", "groq", "groq"]


# The fixed-model mode


@pytest.mark.parametrize(
    "kind",
    [kind for kind in ErrorKind if kind in ai_failover.SWITCH_AT_ONCE]
    + [ErrorKind.RATE_LIMITED, ErrorKind.UNAVAILABLE, ErrorKind.PAYMENT_REQUIRED],
)
def test_the_breaker_never_switches_a_fixed_model(kind: ErrorKind) -> None:
    world = World()
    world.breaker.note("gemini", kind, 30)
    job = world.job("gemini", mode=Mode.FIXED)
    assert job.ask(question()) == Ending(Status.UNAVAILABLE, f"gemini: {kind.value}")
    assert world.order == []
    record = job.record()
    assert record["comparison"] == "unavailable"
    assert record["switched"] is False
    assert record["tried_providers"] == []


@pytest.mark.parametrize(("make", "kind", "wait"), RETRIED)
def test_a_fixed_model_gets_one_retry_and_no_switch(
    make: Callable[[str], Step], kind: ErrorKind, wait: float
) -> None:
    world = World(gemini=[make("gemini")])
    job = world.job("gemini", mode=Mode.FIXED)
    assert job.ask(question()) == Ending(Status.UNAVAILABLE, f"gemini: {kind.value}")
    assert world.order == ["gemini", "gemini"]
    assert job.steps[-1].action == "give_up"
    assert job.comparison == "unavailable"


def test_a_fixed_model_allows_only_one_provider() -> None:
    world = World()
    for mode in (Mode.FIXED, "fixed_model"):
        with pytest.raises(ValueError):
            world.job("gemini", "groq", mode=mode)  # type: ignore[arg-type]


# What is recorded


def test_the_record_says_how_the_comparison_must_treat_a_job() -> None:
    world = World()
    fixed = world.job("gemini", mode=Mode.FIXED)
    assert isinstance(fixed.ask(question()), Reply)
    assert fixed.comparison == "counted"
    limits = AiLimits(max_requests=1)
    poor = world.job("gemini", mode=Mode.FIXED, limits=limits)
    poor.ask(question())
    poor.ask(question())
    assert (poor.record()["ending"], poor.comparison) == ("budget_used_up", "counted")
    # In the switching mode a job never counts, whether it switched or not.
    plain = world.job()
    assert isinstance(plain.ask(question()), Reply)
    assert (plain.switched, plain.comparison) == (False, "excluded")
    world = World(gemini=[http("gemini", 402)])
    stopped = world.job("gemini", mode=Mode.FIXED)
    stopped.ask(question())
    assert stopped.comparison == "stopped"


def test_the_record_of_a_switch() -> None:
    world = World(gemini=[http("gemini", 429, "3")])
    job = world.job("gemini", "groq")
    job.ask(question("a private question"))
    record = job.record()
    text = json.dumps(record)
    assert "private" not in text
    assert "Done." not in text
    steps = record.pop("steps")
    usage = record.pop("usage")
    assert record == {
        "mode": "switching",
        "comparison": "excluded",
        "allowed_providers": ["gemini", "groq"],
        "tried_providers": ["gemini", "groq"],
        "switched": True,
        "final_provider": "groq",
        "final_model": GROQ.model.name,
        "ending": None,
        "reason": None,
        "above_estimate": False,
        "pause_seconds": 3.0,
        "request_seconds": 0.0,
    }
    assert usage == job.usage.record()
    assert isinstance(steps, list)
    assert [step["request"] for step in steps] == [0, 1, 2]
    assert steps[0] == {
        "provider": "gemini",
        "problem": "rate_limited",
        "action": "retry",
        "why": None,
        "request": 0,
        "wait_seconds": 3.0,
        "timeout_seconds": 60,
        "estimated_input_tokens": estimate_input_tokens(question("a private question")),
        "input_tokens": None,
        "above_estimate": None,
    }
    assert (steps[2]["input_tokens"], steps[2]["above_estimate"]) == (120, False)


def test_more_real_tokens_than_estimated_are_visible() -> None:
    body = router_reply(GROQ_DONE)
    body["usage"] = {"prompt_tokens": 5_000, "completion_tokens": 5}
    world = World(openrouter=[answer(200, body)])
    job = world.job("openrouter")
    assert isinstance(job.ask(question()), Reply)
    record = job.record()
    assert record["above_estimate"] is True
    steps = record["steps"]
    assert isinstance(steps, list)
    assert steps[0]["input_tokens"] == 5_000
    assert steps[0]["above_estimate"] is True


def test_more_real_tokens_are_visible_after_a_failure_too() -> None:
    body = router_reply(GROQ_DONE, "length")
    body["usage"] = {"prompt_tokens": 5_000, "completion_tokens": 5}
    world = World(openrouter=[answer(200, body)])
    job = world.job("openrouter")
    assert job.ask(question()) == Ending(Status.STOPPED, "truncated")
    assert job.record()["above_estimate"] is True
    calls = [groq_call(f"fc_{number}", '{"name":"a"}') for number in range(2)]
    body = router_reply({"tool_calls": calls}, "tool_calls")
    body["usage"] = {"prompt_tokens": 5_000, "completion_tokens": 5}
    world = World(openrouter=[answer(200, body)])
    job = world.job("openrouter", limits=AiLimits(max_tool_calls=1))
    assert job.ask(question()) == Ending(Status.BUDGET, "max_tool_calls")
    assert job.record()["above_estimate"] is True


def test_a_provider_that_was_not_asked_is_no_switch() -> None:
    world = World(gemini=[http("gemini", 503)])
    job = world.job(limits=AiLimits(max_requests=1))
    assert job.ask(question()) == Ending(Status.BUDGET, "max_requests")
    assert not job.switched
    assert job.record()["tried_providers"] == ["gemini"]


def test_without_any_provider_ai_is_unavailable() -> None:
    world = World()
    job = AiJob((), world.breaker, mode=Mode.SWITCHING, seconds=5)
    assert job.ask(question()) == Ending(Status.UNAVAILABLE, "no provider")
    assert job.record()["ending"] == "ai_unavailable"


# Which providers


def test_only_allowed_providers_with_a_key_are_used() -> None:
    names = [provider.name for provider in providers_for(ALL_KEYS)]
    assert names == ["gemini", "groq", "openrouter"]
    few = providers_for(ALL_KEYS, ("openrouter", "gemini"))
    assert [provider.name for provider in few] == ["gemini", "openrouter"]
    keys = KeyRing({"groq": ApiKey(GROQ_KEY)})
    assert [provider.name for provider in providers_for(keys)] == ["groq"]
    for wrong in (("other",), "groq"):
        with pytest.raises(ValueError):
            providers_for(ALL_KEYS, wrong)


@pytest.mark.parametrize("seconds", [0, -1, math.inf, math.nan])
def test_a_job_needs_a_time_limit(seconds: float) -> None:
    with pytest.raises(ValueError):
        World().job(seconds=seconds)


def test_providers_must_be_different_and_in_order() -> None:
    one, two, _ = providers_for(ALL_KEYS)
    for wrong in ((two, one), (one, one)):
        with pytest.raises(ValueError):
            AiJob(wrong, Breaker(), mode=Mode.SWITCHING, seconds=5)


# The estimate for OpenRouter


@pytest.mark.parametrize("letters", [10, 3_000, 3_600, 30_000])
def test_openrouter_gets_a_higher_estimate(letters: int) -> None:
    request = question("a" * letters)
    plain = estimate_input_tokens(request)
    assert estimate_input_tokens(replace(request, model=GROQ.model)) == plain
    extra = estimate_input_tokens(replace(request, model=OPENROUTER.model)) - plain
    assert extra == max(200, math.ceil(plain / 10))
