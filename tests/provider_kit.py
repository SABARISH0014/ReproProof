"""Checks that every AI provider adapter must pass, and a fake provider.

An adapter test calls `check_provider(make)`. For each scenario, `make` returns the
adapter with its service faked in the provider's own wire format, so that the
translation is what gets tested. All keys and texts here are made up.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum

from reproproof.ai_provider import (
    AiUsage,
    AssistantMessage,
    ErrorKind,
    Finish,
    ModelId,
    Parameter,
    Provider,
    ProviderError,
    RawCall,
    RawReply,
    RawText,
    Reply,
    Request,
    TextPart,
    Tool,
    ToolCall,
    ToolChoice,
    ToolResult,
    ToolResults,
    Usage,
    UserMessage,
    complete,
)

LOOKUP = Tool(
    "look_up",
    "Look up one package.",
    (
        Parameter("name", "string", "Package name"),
        Parameter("limit", "integer", "How many versions", required=False),
    ),
)
INPUT_TOKENS, OUTPUT_TOKENS, REASONING_TOKENS = 120, 45, 15
WAIT_SECONDS = 7.5


class Scenario(StrEnum):
    # Says "Done."
    TEXT = "text"
    # Says "Looking.", then calls look_up(name="alpha", limit=2) and look_up(name="beta").
    # Attach provider-only data everywhere that this provider can.
    TWO_CALLS = "two_calls"
    BROKEN_ARGUMENTS = "broken_arguments"
    # {"name": "alpha", "name": "beta"} in the body of the HTTP reply.
    REPEATED_ARGUMENT = "repeated_argument"
    OTHER_MODEL = "other_model"
    TRUNCATED = "truncated"
    # Suggests a wait of WAIT_SECONDS.
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    SERVER_ERROR = "server_error"
    BAD_KEY = "bad_key"
    PAYMENT_REQUIRED = "payment_required"
    # The quota of the whole day is spent. Also suggests a wait of WAIT_SECONDS.
    DAILY_QUOTA = "daily_quota"
    # The provider itself says that the model made a broken tool call.
    REPORTED_BROKEN_CALL = "reported_broken_call"
    # The provider blocked the answer after a part of its text.
    REFUSED = "refused"
    # Says "Done.", then sends an empty text part with provider-only data.
    EMPTY_PART = "empty_part"


FAILURES = {
    Scenario.BROKEN_ARGUMENTS: ErrorKind.INVALID_REPLY,
    Scenario.REPEATED_ARGUMENT: ErrorKind.INVALID_REPLY,
    Scenario.OTHER_MODEL: ErrorKind.MODEL_MISMATCH,
    Scenario.TRUNCATED: ErrorKind.TRUNCATED,
    Scenario.RATE_LIMITED: ErrorKind.RATE_LIMITED,
    Scenario.TIMEOUT: ErrorKind.TIMEOUT,
    Scenario.SERVER_ERROR: ErrorKind.UNAVAILABLE,
    Scenario.BAD_KEY: ErrorKind.AUTHENTICATION,
    Scenario.PAYMENT_REQUIRED: ErrorKind.PAYMENT_REQUIRED,
    Scenario.DAILY_QUOTA: ErrorKind.QUOTA_EXHAUSTED,
    Scenario.REPORTED_BROKEN_CALL: ErrorKind.INVALID_REPLY,
    Scenario.REFUSED: ErrorKind.REFUSED,
}
# `make` may return None for these, if the provider has nothing like it.
OPTIONAL = {Scenario.REFUSED, Scenario.EMPTY_PART}
STATUSES = {
    Scenario.RATE_LIMITED: 429,
    Scenario.SERVER_ERROR: 503,
    Scenario.BAD_KEY: 401,
    Scenario.PAYMENT_REQUIRED: 402,
    Scenario.DAILY_QUOTA: 429,
}
# The parts of each accepted reply, in order and unchanged.
PARTS: dict[Scenario, list[str | tuple[str, dict[str, object]]]] = {
    Scenario.TEXT: ["Done."],
    Scenario.EMPTY_PART: ["Done.", ""],
    Scenario.TWO_CALLS: [
        "Looking.",
        ("look_up", {"name": "alpha", "limit": 2}),
        ("look_up", {"name": "beta"}),
    ],
}
WAITS = (Scenario.RATE_LIMITED, Scenario.DAILY_QUOTA)


@dataclass(frozen=True)
class SentText:
    role: str
    text: str
    data: bytes | str | None = None


@dataclass(frozen=True)
class SentCall:
    # None if the request has no ID here. Allowed only for a created ID, and only if the
    # provider can match results without one.
    id: str | None
    name: str
    arguments: dict[str, object]
    data: bytes | str | None = None


@dataclass(frozen=True)
class SentData:
    """Provider-only data of a whole assistant message, after its parts."""

    data: bytes | str


@dataclass(frozen=True)
class SentResult:
    id: str | None
    name: str
    # Without the mark that the adapter adds to a failed result.
    content: str
    # True if the request says, in any way, that the tool failed.
    is_error: bool


@dataclass(frozen=True)
class Sent:
    """What one HTTP request said. Read it from the wire, not from the adapter."""

    model: str
    system: str
    max_output_tokens: int
    timeout_seconds: float
    tool_choice: str
    tools: list[tuple[str, str, dict[str, object]]]
    items: list[SentText | SentCall | SentData | SentResult]


@dataclass
class Case:
    """An adapter whose service answers with one scenario, then always with plain text."""

    provider: Provider
    model: ModelId
    # The number of HTTP requests that reached the faked service.
    sent: Callable[[], int]
    # The last HTTP request.
    last: Callable[[], Sent]
    # What the service attached to its reply: "text", the number of the call, or
    # "message", in this order.
    attached: Sequence[tuple[int | str, bytes | str]]
    # The IDs that the service gave the two calls. None where it gave none.
    given_ids: Sequence[str | None]
    # True if this provider matches results by ID only.
    needs_ids: bool


def ask(
    model: ModelId, *messages: UserMessage | AssistantMessage | ToolResults
) -> Request:
    return Request(
        model=model,
        system="Answer briefly.",
        messages=messages or (UserMessage("Look up two packages."),),
        max_output_tokens=512,
        timeout_seconds=5,
        tools=(LOOKUP,),
    )


def answer(case: Case, usage: AiUsage) -> Reply:
    return complete(
        case.provider, ask(case.model), usage, allowed=frozenset({case.model})
    )


def check_provider(make: Callable[[Scenario], Case | None]) -> None:
    """Fail with an AssertionError if the adapter breaks the contract."""

    def case_for(scenario: Scenario) -> Case:
        case = make(scenario)
        assert case is not None, f"{scenario}: this scenario is not optional"
        return case

    for scenario in Scenario:
        if scenario in OPTIONAL and make(scenario) is None:
            continue
        case, usage = case_for(scenario), AiUsage()
        if scenario in FAILURES:
            _check_failure(case, usage, scenario)
        else:
            _check_reply(case, usage, scenario)
        assert case.sent() == 1, f"{scenario}: expected exactly one HTTP request"
        if scenario in (Scenario.TWO_CALLS, Scenario.EMPTY_PART):
            _check_next_turn(case_for(scenario))
    _check_history(case_for(Scenario.TEXT), "none")
    _check_history(case_for(Scenario.TWO_CALLS), "required")


def _check_failure(case: Case, usage: AiUsage, scenario: Scenario) -> None:
    try:
        answer(case, usage)
    except ProviderError as error:
        assert error.kind is FAILURES[scenario], f"{scenario}: got {error.kind}"
        expected = WAIT_SECONDS if scenario in WAITS else None
        assert error.retry_after == expected, f"{scenario}: wrong waiting time"
        if scenario in STATUSES:
            assert error.status == STATUSES[scenario], f"{scenario}: wrong status"
    else:
        raise AssertionError(f"{scenario}: the reply was accepted")
    assert usage.requests == 1, f"{scenario}: the request was not counted"


def _check_reply(case: Case, usage: AiUsage, scenario: Scenario) -> None:
    reply = answer(case, usage)
    record = usage.records[0]
    assert (record.input_tokens, record.output_tokens, record.reasoning_tokens) == (
        INPUT_TOKENS,
        OUTPUT_TOKENS,
        REASONING_TOKENS,
    ), f"{scenario}: wrong usage"
    assert record.counted_tokens == INPUT_TOKENS + OUTPUT_TOKENS
    _check_parts(reply.message, scenario)
    if scenario is Scenario.TWO_CALLS:
        ids = [None if call.id_created else call.id for call in reply.message.calls]
        assert ids == list(case.given_ids), f"{scenario}: wrong call IDs"


def _check_parts(message: AssistantMessage, scenario: Scenario) -> None:
    parts = [
        part.text if isinstance(part, TextPart) else (part.name, part.arguments)
        for part in message.parts
    ]
    assert parts == PARTS[scenario], f"{scenario}: the reply was changed"


def _check_next_turn(case: Case) -> None:
    first = answer(case, AiUsage()).message
    _check_sent(case, ask(case.model))
    places: list[tuple[int | str, bytes | str]] = [
        ("text", part.opaque.data)
        for part in first.parts
        if isinstance(part, TextPart) and part.opaque
    ]
    places += [
        (number, call.opaque.data)
        for number, call in enumerate(first.calls)
        if call.opaque
    ]
    places += [("message", first.opaque.data)] if first.opaque else []
    assert places == list(case.attached), "provider data is in the wrong place"
    results = ToolResults(
        tuple(
            ToolResult(call.id, call.name, f"result {number}")
            for number, call in enumerate(first.calls)
        )
    )
    following = results if first.calls else UserMessage("Go on.")
    request = ask(case.model, UserMessage("Look up two packages."), first, following)
    second = complete(
        case.provider, request, AiUsage(), allowed=frozenset({case.model})
    )
    _check_parts(second.message, Scenario.TEXT)
    assert case.sent() == 2, "expected exactly one HTTP request for each turn"
    _check_sent(case, request)


def _check_history(case: Case, choice: ToolChoice) -> None:
    """Send a history with a created ID, a failed tool and calls without text."""
    first = AssistantMessage(
        (
            ToolCall("made", "look_up", '{"name":"alpha"}', id_created=True),
            ToolCall("older", "look_up", '{"name":"beta"}'),
        )
    )
    results = ToolResults(
        (
            ToolResult("made", "look_up", "no such package", is_error=True),
            ToolResult("older", "look_up", "found"),
        )
    )
    request = replace(
        ask(case.model, UserMessage("Look."), first, results, UserMessage("Go on.")),
        tool_choice=choice,
    )
    complete(case.provider, request, AiUsage(), allowed=frozenset({case.model}))
    assert case.sent() == 1, "expected exactly one HTTP request for a history"
    _check_sent(case, request)


def _check_sent(case: Case, request: Request) -> None:
    sent = case.last()
    expected = view(request)
    created = {
        call.id
        for message in request.messages
        if isinstance(message, AssistantMessage)
        for call in message.calls
        if call.id_created
    }
    assert len(sent.items) == len(expected.items), "messages are missing or added"
    items = [
        replace(item, id=None)
        if isinstance(item, (SentCall, SentResult))
        and isinstance(found, (SentCall, SentResult))
        and found.id is None
        and item.id in created
        and not case.needs_ids
        else item
        for item, found in zip(expected.items, sent.items, strict=True)
    ]
    assert sent == replace(expected, items=items), "the HTTP request is wrong"
    calls = [item.id for item in sent.items if isinstance(item, SentCall)]
    results = [item.id for item in sent.items if isinstance(item, SentResult)]
    assert calls == results, "a call and its result have different IDs"


def view(request: Request) -> Sent:
    items: list[SentText | SentCall | SentData | SentResult] = []
    for message in request.messages:
        if isinstance(message, UserMessage):
            items.append(SentText("user", message.text))
        elif isinstance(message, ToolResults):
            items += [
                SentResult(result.call_id, result.name, result.content, result.is_error)
                for result in message.results
            ]
        else:
            for part in message.parts:
                data = part.opaque.data if part.opaque else None
                if isinstance(part, TextPart):
                    items.append(SentText("assistant", part.text, data))
                else:
                    items.append(SentCall(part.id, part.name, part.arguments, data))
            if message.opaque:
                items.append(SentData(message.opaque.data))
    return Sent(
        request.model.name,
        request.system,
        request.max_output_tokens,
        request.timeout_seconds,
        request.tool_choice,
        [(tool.name, tool.description, tool.schema()) for tool in request.tools],
        items,
    )


# The fake provider


def opaque_data(request: Request) -> list[bytes | str]:
    found: list[bytes | str] = []
    for message in request.messages:
        if isinstance(message, AssistantMessage):
            found += [part.opaque.data for part in message.parts if part.opaque]
            found += [message.opaque.data] if message.opaque else []
    return found


@dataclass
class FakeProvider:
    """Answer from a script. The last answer repeats."""

    name: str
    script: Sequence[RawReply | Exception] = field(repr=False)
    requests: list[Request] = field(default_factory=list)

    def send(self, request: Request) -> RawReply:
        self.requests.append(request)
        step = self.script[min(len(self.requests), len(self.script)) - 1]
        if isinstance(step, Exception):
            raise step
        return step


MODEL = ModelId("fake", "fake-model")
OTHER = ModelId("other", "other-model")
USAGE = Usage(INPUT_TOKENS, OUTPUT_TOKENS, REASONING_TOKENS)


def raw(
    *parts: RawText | RawCall,
    model: object = MODEL.name,
    finish: Finish = Finish.COMPLETE,
    usage: Usage | None = USAGE,
    opaque: object = None,
) -> RawReply:
    return RawReply(model, parts or (RawText("Done."),), finish, usage, opaque)


ATTACHED = ("token=made-up", b"\x00\xffmade-up", "password=made-up")
TWO_CALLS = raw(
    RawText("Looking.", ATTACHED[0]),
    RawCall("look_up", {"name": "alpha", "limit": 2}, opaque=ATTACHED[1]),
    RawCall("look_up", '{"name": "beta"}', id="given"),
    opaque=ATTACHED[2],
)
SCRIPT: dict[Scenario, RawReply | Exception] = {
    Scenario.TEXT: raw(),
    Scenario.TWO_CALLS: TWO_CALLS,
    Scenario.BROKEN_ARGUMENTS: raw(RawCall("look_up", '{"name": ')),
    Scenario.REPEATED_ARGUMENT: raw(
        RawCall("look_up", '{"name": "alpha", "name": "beta"}')
    ),
    Scenario.OTHER_MODEL: raw(model="fake-model-large"),
    Scenario.TRUNCATED: raw(finish=Finish.TRUNCATED),
    Scenario.RATE_LIMITED: ProviderError(
        ErrorKind.RATE_LIMITED, status=429, retry_after=WAIT_SECONDS
    ),
    Scenario.TIMEOUT: TimeoutError(),
    Scenario.SERVER_ERROR: ProviderError(ErrorKind.UNAVAILABLE, status=503),
    Scenario.BAD_KEY: ProviderError(ErrorKind.AUTHENTICATION, status=401),
    Scenario.PAYMENT_REQUIRED: ProviderError(ErrorKind.PAYMENT_REQUIRED, status=402),
    Scenario.DAILY_QUOTA: ProviderError(
        ErrorKind.QUOTA_EXHAUSTED, status=429, retry_after=WAIT_SECONDS
    ),
    Scenario.REPORTED_BROKEN_CALL: raw(finish=Finish.MALFORMED),
    Scenario.REFUSED: raw(RawText("Sor"), finish=Finish.REFUSED),
    Scenario.EMPTY_PART: raw(RawText("Done."), RawText("", ATTACHED[0])),
}


FAKE_ATTACHED: dict[Scenario, Sequence[tuple[int | str, bytes | str]]] = {
    Scenario.TWO_CALLS: (
        ("text", ATTACHED[0]),
        (0, ATTACHED[1]),
        ("message", ATTACHED[2]),
    ),
    Scenario.EMPTY_PART: (("text", ATTACHED[0]),),
}


def fake_case(scenario: Scenario) -> Case:
    provider = FakeProvider(MODEL.provider, [SCRIPT[scenario], raw()])
    return Case(
        provider,
        MODEL,
        sent=lambda: len(provider.requests),
        last=lambda: view(provider.requests[-1]),
        attached=FAKE_ATTACHED.get(scenario, ()),
        given_ids=(None, "given"),
        needs_ids=True,
    )


def text_part(text: str) -> AssistantMessage:
    return AssistantMessage((TextPart(text),))
