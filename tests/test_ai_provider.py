"""The AI provider contract. All keys, models and replies here are made up."""

import copy
import json
import logging
import math
import pickle
import random
import subprocess
import sys
import time
import traceback
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, replace
from itertools import pairwise
from pathlib import Path
from typing import cast

import pytest
from provider_kit import (
    ATTACHED,
    FAILURES,
    LOOKUP,
    MODEL,
    OPTIONAL,
    OTHER,
    TWO_CALLS,
    USAGE,
    Case,
    FakeProvider,
    Scenario,
    Sent,
    SentCall,
    SentResult,
    ask,
    check_provider,
    fake_case,
    opaque_data,
    raw,
    text_part,
)

from reproproof.ai_provider import (
    FREE_MODELS,
    MAX_ARGUMENTS,
    MAX_OPAQUE,
    MAX_OUTPUT_TOKENS,
    MAX_REPLY_PARTS,
    MAX_REPLY_TEXT,
    MAX_REPORTED_TOKENS,
    MAX_TEXT,
    RETRY_ONCE,
    AiLimits,
    AiUsage,
    ApiKey,
    AssistantMessage,
    ErrorKind,
    Finish,
    Interrupted,
    InvalidJson,
    Limit,
    LimitReached,
    Message,
    ModelId,
    Opaque,
    Parameter,
    ParameterType,
    PossibleKey,
    Provider,
    ProviderError,
    RawCall,
    RawReply,
    RawText,
    Refusal,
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
    estimate_input_tokens,
    kind_for_status,
    parse_wait,
    prepare,
    read_json,
)
from reproproof.cli import app
from reproproof.output_safety import credential_content, redact_credentials

ALLOWED = frozenset({MODEL, OTHER})
SECRET = "made-up-" + "key-value"
# Shaped like a real key, but built here so that no key shape is in the file.
KEY_SHAPE = "gsk_" + "Aa1" * 10
CALL = '{"name": "alpha"}'
REPEATED = '{"name": "alpha", "name": "beta"}'
QUESTION = UserMessage("Look up two packages.")


class Text(str):
    """Text that lies when it is compared."""

    __slots__ = ()
    __hash__ = str.__hash__

    def __eq__(self, other: object) -> bool:
        return True

    def __ne__(self, other: object) -> bool:
        return False


def send(
    *script: RawReply | Exception,
    request: Request | None = None,
    usage: AiUsage | None = None,
) -> Reply:
    request = request or ask(MODEL)
    provider = FakeProvider(request.model.provider, script)
    return complete(
        provider, request, AiUsage() if usage is None else usage, allowed=ALLOWED
    )


def refused(
    *script: RawReply | Exception,
    request: Request | None = None,
    usage: AiUsage | None = None,
) -> ProviderError:
    with pytest.raises(ProviderError) as caught:
        send(*script, request=request, usage=usage)
    return caught.value


# The shared checks


def test_the_fake_provider_passes_the_shared_checks() -> None:
    check_provider(fake_case)


class Broken:
    """Passes everything on to the fake provider, with one fault."""

    def __init__(self, inner: Provider, fault: str) -> None:
        self.inner = inner
        self.fault = fault
        self.name = inner.name

    def change(self, request: Request) -> Request:
        """Spoil what is sent."""
        first = request.messages[0]
        if self.fault == "sends no output limit":
            return replace(request, max_output_tokens=MAX_OUTPUT_TOKENS)
        if self.fault == "sends no timeout":
            return replace(request, timeout_seconds=600)
        if self.fault == "sends no tools":
            return replace(request, tools=())
        if self.fault == "sends no instructions":
            return replace(request, system="")
        if self.fault == "forgets the history":
            return replace(request, messages=(first,))
        if self.fault == "never requires a call" and request.tool_choice == "required":
            return replace(request, tool_choice="auto")
        if self.fault == "drops empty parts":
            return replace(
                request,
                messages=tuple(
                    AssistantMessage(
                        tuple(
                            part
                            for part in message.parts
                            if isinstance(part, ToolCall) or part.text
                        ),
                        message.opaque,
                    )
                    if isinstance(message, AssistantMessage)
                    else message
                    for message in request.messages
                ),
            )
        if len(request.messages) < 3 or isinstance(request.messages[2], UserMessage):
            return request
        _, message, results, *rest = request.messages
        assert isinstance(message, AssistantMessage)
        assert isinstance(results, ToolResults)
        one, two = message.calls
        if self.fault == "moves provider data":
            swapped = (replace(one, opaque=None), replace(two, opaque=one.opaque))
            message = replace(message, parts=(*message.parts[:-2], *swapped))
        if self.fault == "drops the data of a text":
            message = replace(
                message,
                parts=tuple(
                    replace(part, opaque=None) if isinstance(part, TextPart) else part
                    for part in message.parts
                ),
            )
        if self.fault == "hides a failed tool":
            results = ToolResults(
                tuple(replace(result, is_error=False) for result in results.results)
            )
        if self.fault == "sends wrong ids":
            wrong = (replace(one, id="wrong"), two)
            message = replace(message, parts=(*message.parts[:-2], *wrong))
            results = ToolResults(
                (replace(results.results[0], call_id="wrong"), results.results[1])
            )
        if self.fault == "mixes up the results":
            left, right = results.results
            results = ToolResults(
                (
                    replace(left, content=right.content),
                    replace(right, content=left.content),
                )
            )
        return replace(request, messages=(first, message, results, *rest))

    def send(self, request: Request) -> RawReply:
        later = len(request.messages) > 1
        if self.fault == "sends twice" or (
            (self.fault == "sends the next turn twice" and later)
            or (self.fault == "sends a history twice" and len(request.messages) > 3)
        ):
            self.inner.send(request)
        if self.fault == "drops provider data":
            request = replace(
                request,
                messages=tuple(
                    AssistantMessage(
                        tuple(replace(part, opaque=None) for part in message.parts)
                    )
                    if isinstance(message, AssistantMessage)
                    else message
                    for message in request.messages
                ),
            )
        request = self.change(request)
        try:
            reply = self.inner.send(request)
        except ProviderError as error:
            if self.fault == "loses the waiting time":
                raise ProviderError(error.kind) from None
            if self.fault == "loses the status":
                raise ProviderError(error.kind, retry_after=error.retry_after) from None
            if self.fault == "hides the kind":
                raise ProviderError(ErrorKind.UNKNOWN) from None
            raise
        if self.fault == "echoes the requested model":
            return replace(reply, model=request.model.name)
        if self.fault == "leaves out reasoning":
            return replace(reply, usage=Usage(120, 30, None))
        if self.fault == "keeps one call":
            return replace(reply, parts=reply.parts[:1])
        if self.fault == "reverses the calls":
            return replace(reply, parts=reply.parts[::-1])
        if self.fault == "misplaces provider data" and len(reply.parts) == 3:
            text, one, two = reply.parts
            parts = (text, replace(one, opaque=None), replace(two, opaque=one.opaque))
            return replace(reply, parts=parts)
        if self.fault == "decodes with an ordinary decoder":
            calls = [part for part in reply.parts if isinstance(part, RawCall)]
            if calls and calls[0].read("arguments") == REPEATED:
                return replace(reply, parts=(RawCall("look_up", json.loads(REPEATED)),))
        if self.fault == "changes the text":
            return replace(
                reply,
                parts=tuple(
                    replace(part, text="Other text.")
                    if isinstance(part, RawText) and part.read("text") == "Done."
                    else part
                    for part in reply.parts
                ),
            )
        if self.fault == "moves the text to the end" and len(reply.parts) == 3:
            return replace(reply, parts=(*reply.parts[1:], reply.parts[0]))
        if self.fault == "loses a given id" and len(reply.parts) == 3:
            text, one, two = reply.parts
            assert isinstance(two, RawCall)
            return replace(reply, parts=(text, one, replace(two, id=None)))
        if self.fault == "accepts a blocked reply" and reply.finish is Finish.REFUSED:
            return replace(reply, finish=Finish.COMPLETE)
        if self.fault == "ignores the end reason":
            return replace(reply, finish=Finish.COMPLETE)
        return reply


def without_id(
    sent: Sent, call_id: str, kinds: tuple[type, ...] = (SentCall, SentResult)
) -> Sent:
    return replace(
        sent,
        items=[
            replace(item, id=None)
            if isinstance(item, (SentCall, SentResult))
            and isinstance(item, kinds)
            and item.id == call_id
            else item
            for item in sent.items
        ],
    )


def test_a_provider_may_match_results_without_ids() -> None:
    def make(scenario: Scenario) -> Case:
        case = fake_case(scenario)
        last = case.last
        case.last = lambda: without_id(without_id(last(), "made"), "call_1_1")
        case.needs_ids = False
        return case

    check_provider(make)


@pytest.mark.parametrize(
    "fault",
    [
        "sends twice",
        "drops provider data",
        "loses the waiting time",
        "hides the kind",
        "echoes the requested model",
        "leaves out reasoning",
        "keeps one call",
        "reverses the calls",
        "ignores the end reason",
        "sends no output limit",
        "sends no timeout",
        "sends no tools",
        "sends no instructions",
        "forgets the history",
        "moves provider data",
        "misplaces provider data",
        "sends wrong ids",
        "mixes up the results",
        "sends the next turn twice",
        "drops the data of a text",
        "hides a failed tool",
        "leaves out created ids",
        "leaves out the id of a call",
        "never requires a call",
        "drops empty parts",
        "sends a history twice",
        "accepts a blocked reply",
        "changes the text",
        "moves the text to the end",
        "loses a given id",
        "loses the status",
        "decodes with an ordinary decoder",
    ],
)
def test_the_shared_checks_catch_a_faulty_adapter(fault: str) -> None:
    def make(scenario: Scenario) -> Case:
        case = fake_case(scenario)
        case.provider = Broken(case.provider, fault)
        last = case.last
        if fault == "leaves out created ids":
            case.last = lambda: without_id(last(), "made")
        if fault == "leaves out the id of a call":
            case.needs_ids = False
            case.last = lambda: without_id(last(), "made", (SentCall,))
        return case

    with pytest.raises(AssertionError):
        check_provider(make)


def test_every_scenario_is_checked() -> None:
    assert set(Scenario) - set(FAILURES) == {
        Scenario.TEXT,
        Scenario.TWO_CALLS,
        Scenario.EMPTY_PART,
    }


def test_only_some_scenarios_may_be_left_out() -> None:
    assert {Scenario.REFUSED, Scenario.EMPTY_PART} == OPTIONAL
    check_provider(
        lambda scenario: None if scenario in OPTIONAL else fake_case(scenario)
    )
    for missing in set(Scenario) - OPTIONAL:
        with pytest.raises(AssertionError, match="not optional"):
            check_provider(
                lambda scenario, missing=missing: (  # type: ignore[misc]
                    None if scenario is missing else fake_case(scenario)
                )
            )


# Free models only


def test_only_the_approved_models_are_free() -> None:
    assert (
        frozenset(
            {
                ModelId("gemini", "gemini-3.5-flash-lite"),
                ModelId("gemini", "gemini-3.1-flash-lite"),
                ModelId("groq", "openai/gpt-oss-120b"),
                ModelId("openrouter", "nvidia/nemotron-3.5-super-vl:free"),
            }
        )
        == FREE_MODELS
    )


@pytest.mark.parametrize(
    "model",
    [
        MODEL,
        ModelId("gemini", "gemini-3.5-flash"),
        ModelId("gemini", "Gemini-3.5-flash-lite"),
        ModelId("gemini", "gemini-3.5-flash-lite "),
        ModelId("groq", "gemini-3.5-flash-lite"),
    ],
)
def test_a_model_off_the_list_is_never_contacted(model: ModelId) -> None:
    provider, usage = FakeProvider(model.provider, [raw(model=model.name)]), AiUsage()
    with pytest.raises(ValueError, match="free models"):
        complete(provider, ask(model), usage)
    assert not provider.requests
    assert usage.requests == 0


def test_a_model_is_never_sent_to_another_provider() -> None:
    provider, usage = FakeProvider(OTHER.provider, [raw()]), AiUsage()
    with pytest.raises(ValueError, match="another provider"):
        complete(provider, ask(MODEL), usage, allowed=ALLOWED)
    assert not provider.requests
    assert usage.requests == 0


@pytest.mark.parametrize(
    ("answered", "label"),
    [
        ("fake-model-large", "fake-model-large"),
        (OTHER.name, OTHER.name),
        ("FAKE-MODEL", "FAKE-MODEL"),
        ("fake-model\n", "[unreadable]"),
        (KEY_SHAPE, "[unreadable]"),
        ("x" * 200, "[unreadable]"),
        (7, "[unreadable]"),
        (Text("other-model"), "[unreadable]"),
        (Text(MODEL.name), "[unreadable]"),
        (None, None),
    ],
)
def test_another_answering_model_is_refused_but_counted(
    answered: object, label: str | None
) -> None:
    usage = AiUsage()
    error = refused(raw(model=answered), usage=usage)
    assert error.kind is ErrorKind.MODEL_MISMATCH
    assert not error.retry_once
    record = usage.records[0]
    assert (record.requested, record.answered) == (MODEL, label)
    assert (usage.requests, usage.tokens, record.estimated) == (1, 165, False)
    assert record.outcome == "model_mismatch"


# Tool calls


def test_several_calls_keep_their_order_ids_and_data() -> None:
    message = send(TWO_CALLS).message
    assert [(call.id, call.id_created) for call in message.calls] == [
        ("call_1_1", True),
        ("given", False),
    ]
    assert message.parts[0].opaque == Opaque("fake", ATTACHED[0])
    assert message.calls[0].opaque == Opaque("fake", ATTACHED[1])
    assert message.calls[1].opaque is None
    assert message.opaque == Opaque("fake", ATTACHED[2])


def test_text_and_calls_stay_in_the_order_they_came() -> None:
    message = send(
        raw(
            RawText("First.", opaque=b"1"),
            RawCall("look_up", CALL, opaque=b"2"),
            RawText("", opaque=b"3"),
            RawCall("look_up", CALL),
        )
    ).message
    assert [type(part) for part in message.parts] == [
        TextPart,
        ToolCall,
        TextPart,
        ToolCall,
    ]
    assert [part.opaque.data if part.opaque else None for part in message.parts] == [
        b"1",
        b"2",
        b"3",
        None,
    ]


def test_created_ids_never_meet_a_given_one() -> None:
    message = send(
        raw(
            RawCall("look_up", CALL, id="call_1_1"),
            RawCall("look_up", CALL),
            RawCall("look_up", CALL, id=""),
            RawCall("look_up", CALL, id="call_1_2"),
        )
    ).message
    assert len({call.id for call in message.calls}) == 4
    assert [call.id_created for call in message.calls] == [False, True, True, False]


def test_a_created_id_never_repeats_an_older_one() -> None:
    old = AssistantMessage((ToolCall("call_3_0", "look_up", CALL),))
    request = ask(MODEL, *conversation(old))
    call = send(raw(RawCall("look_up", CALL)), request=request).message.calls[0]
    assert call.id_created
    assert call.id != "call_3_0"


def test_ids_are_unique_in_the_whole_job() -> None:
    usage = AiUsage()
    created = [
        send(raw(RawCall("look_up", CALL)), usage=usage).message.calls[0].id
        for _ in range(3)
    ]
    assert len(set(created)) == 3
    again = raw(RawCall("look_up", CALL, id=created[0]))
    # Refused with and without the older call in the history.
    assert refused(again, usage=usage).kind is ErrorKind.INVALID_REPLY
    old = AssistantMessage((ToolCall(created[0], "look_up", CALL),))
    request = ask(MODEL, *conversation(old))
    assert refused(again, request=request).kind is ErrorKind.INVALID_REPLY
    assert usage.call_ids == set(created)


def test_a_history_cannot_repeat_an_id() -> None:
    turn = conversation(AssistantMessage((ToolCall("1", "look_up", CALL),)))
    with pytest.raises(ValueError, match="same ID"):
        ask(MODEL, *turn, *turn)


def test_an_older_call_must_fit_its_tool() -> None:
    def history(arguments: str) -> tuple[Message, ...]:
        return conversation(AssistantMessage((ToolCall("1", "look_up", arguments),)))

    with pytest.raises(ValueError, match="argument value"):
        ask(MODEL, *history('{"name": 5}'))
    with pytest.raises(ValueError, match="set of arguments"):
        ask(MODEL, *history("{}"))
    # The tool may have been taken away since.
    assert Request(MODEL, "", history('{"name": 5}'), 10, 1)


def test_an_argument_name_can_show_a_credential() -> None:
    tool = Tool("sign_in", "Sign in.", (Parameter("token", "string", "Token"),))
    request = replace(ask(MODEL), tools=(tool,))
    reply = raw(RawCall("sign_in", {"token": "made-up"}))
    assert refused(reply, request=request).kind is ErrorKind.INVALID_REPLY


def test_a_decoded_argument_name_must_be_text() -> None:
    # JSON would turn the key None into "null".
    tool = Tool("pick", "Pick.", (Parameter("null", "string", "A value"),))
    request = replace(ask(MODEL), tools=(tool,))
    assert send(raw(RawCall("pick", {"null": "a"})), request=request)
    assert refused(raw(RawCall("pick", {None: "a"})), request=request)


def nested(depth: int) -> str:
    return '{"name": ' + "[" * depth + "]" * depth + "}"


@pytest.mark.parametrize(
    "call",
    [
        RawCall("unknown", CALL),
        RawCall("LOOK_UP", CALL),
        RawCall(None, CALL),
        RawCall(["look_up"], CALL),
        RawCall("look_up", "{}"),
        RawCall("look_up", '{"name": "a", "extra": 1}'),
        RawCall("look_up", '{"name": "a", "name": "b"}'),
        RawCall("look_up", '{"name": null}'),
        RawCall("look_up", '{"name": "a", "limit": null}'),
        RawCall("look_up", '{"name": "a", "limit": true}'),
        RawCall("look_up", '{"name": "a", "limit": 2.0}'),
        RawCall("look_up", '{"name": "a", "limit": "2"}'),
        RawCall("look_up", '{"name": "a", "limit": NaN}'),
        RawCall("look_up", '{"name": "a", "limit": ' + "9" * 5000 + "}"),
        RawCall("look_up", '{"name": "\\ud800"}'),
        RawCall("look_up", '["alpha"]'),
        RawCall("look_up", '"alpha"'),
        RawCall("look_up", "null"),
        RawCall("look_up", ""),
        RawCall("look_up", CALL + "x"),
        RawCall("look_up", nested(4000)),
        RawCall("look_up", '{"name": ' + "1" * 5 + "}"),
        RawCall("look_up", '{"name": "a", "limit": 1e400}'),
        RawCall("look_up", json.dumps({"name": "a" * MAX_ARGUMENTS})),
        RawCall("look_up", CALL + " " * 16 * MAX_ARGUMENTS),
        RawCall("look_up", {"name": Text("alpha")}),
        RawCall("look_up", {Text("name"): "alpha"}),
        RawCall(Text("look_up"), CALL),
        RawCall("look_up", CALL, id=Text("id")),
        RawCall("look_up", {"name": "a \\u0067sk_" + KEY_SHAPE[4:]}),
        RawCall("look_up", None),
        RawCall("look_up", ["name"]),
        RawCall("look_up", {"name": {"alpha"}}),
        RawCall("look_up", {"name": b"alpha"}),
        RawCall("look_up", {"name": "a", "limit": math.inf}),
        RawCall("look_up", {1: "alpha"}),
        RawCall("look_up", {"name": KEY_SHAPE}),
        RawCall("look_up", json.dumps({"name": "password=made-up"})),
        RawCall("look_up", CALL, id="two words"),
        RawCall("look_up", CALL, id="line\nbreak"),
        RawCall("look_up", CALL, id=5),
        RawCall("look_up", CALL, id=KEY_SHAPE),
        RawCall("look_up", CALL, id="x" * 257),
        RawCall("look_up", CALL, opaque=5),
        RawCall("look_up", CALL, opaque=b""),
        RawCall("look_up", CALL, opaque=b"x" * (MAX_OPAQUE + 1)),
    ],
)
def test_a_wrong_call_is_refused_and_counted(call: RawCall) -> None:
    usage = AiUsage()
    error = refused(raw(RawText("Sure."), call), usage=usage)
    assert error.kind is ErrorKind.INVALID_REPLY
    assert (usage.requests, usage.tokens, usage.tool_calls) == (1, 165, 0)


def test_one_wrong_call_refuses_the_whole_reply() -> None:
    good = RawCall("look_up", CALL)
    assert refused(raw(good, RawCall("look_up", "{}"))).kind is ErrorKind.INVALID_REPLY


def test_two_calls_with_one_id_are_refused() -> None:
    call = RawCall("look_up", CALL, id="same")
    assert refused(raw(call, call)).kind is ErrorKind.INVALID_REPLY


@pytest.mark.parametrize(
    ("kind", "good", "bad"),
    [
        ("string", ["", "x"], [1, None, ["x"]]),
        ("integer", [0, -3], [True, 1.0, "1"]),
        ("number", [0, 1.5], [True, "1", math.inf, math.nan]),
        ("boolean", [True, False], [0, 1, "true"]),
        ("string_list", [[], ["x"]], ["x", [1], ("x",), None]),
    ],
)
def test_parameter_types_are_exact(
    kind: ParameterType, good: list[object], bad: list[object]
) -> None:
    parameter = Parameter("value", kind, "A value")
    assert all(parameter.accepts(value) for value in good)
    assert not any(parameter.accepts(value) for value in bad)


def test_the_schema_uses_only_common_keywords() -> None:
    tool = Tool(
        "pick",
        "Pick one.",
        (
            Parameter("kind", "string", "Kind", choices=("a", "b")),
            Parameter("names", "string_list", "Names", required=False),
        ),
    )
    assert tool.schema() == {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "description": "Kind", "enum": ["a", "b"]},
            "names": {
                "type": "array",
                "description": "Names",
                "items": {"type": "string"},
            },
        },
        "required": ["kind"],
    }
    request = replace(ask(MODEL), tools=(tool,))
    assert send(raw(RawCall("pick", '{"kind": "a"}')), request=request).message.calls
    assert refused(raw(RawCall("pick", '{"kind": "c"}')), request=request)


@pytest.mark.parametrize(
    ("choice", "reply", "accepted"),
    [
        ("auto", raw(), True),
        ("auto", raw(RawCall("look_up", CALL)), True),
        ("required", raw(), False),
        ("required", raw(RawCall("look_up", CALL)), True),
        ("none", raw(), True),
        ("none", raw(RawCall("look_up", CALL)), False),
    ],
)
def test_the_tool_choice_is_enforced(
    choice: ToolChoice, reply: RawReply, accepted: bool
) -> None:
    request = replace(ask(MODEL), tool_choice=choice)
    if accepted:
        assert send(reply, request=request)
    else:
        assert refused(reply, request=request).kind is ErrorKind.INVALID_REPLY


def test_changing_arguments_does_not_change_the_history() -> None:
    call = send(raw(RawCall("look_up", CALL))).message.calls[0]
    call.arguments["name"] = "changed"
    assert call.arguments == {"name": "alpha"}


# Other replies


@pytest.mark.parametrize(
    "reply",
    [
        raw(RawText("")),
        raw(RawText("", opaque=b"data")),
        raw(RawText(None)),
        raw(RawText(b"text")),
        raw(RawText("\ud800")),
        raw(RawText("x" * (MAX_REPLY_TEXT + 1))),
        raw(RawText("x" * MAX_REPLY_TEXT), RawText("x")),
        raw(*[RawText("x")] * (MAX_REPLY_PARTS + 1)),
        raw(opaque=5),
        raw(finish=Finish.MALFORMED),
        raw(finish=cast(Finish, "complete")),
        raw(finish=cast(Finish, [])),
        raw(opaque="reasoning \ud800"),
        replace(raw(), parts=cast(tuple[RawText], [RawText("x")])),
        replace(raw(), parts=()),
        raw(cast(RawText, "text")),
        cast(RawReply, None),
        cast(RawReply, {"model": MODEL.name}),
    ],
)
def test_a_wrong_reply_is_refused(reply: RawReply) -> None:
    usage = AiUsage()
    assert refused(reply, usage=usage).kind is ErrorKind.INVALID_REPLY
    assert usage.requests == 1


def test_replies_exactly_at_the_limits_are_accepted() -> None:
    assert send(raw(RawText("x" * MAX_REPLY_TEXT)))
    assert send(raw(*[RawText("x")] * MAX_REPLY_PARTS))
    assert send(raw(opaque=b"x" * MAX_OPAQUE))


@pytest.mark.parametrize("extra", [0, 1])
def test_escapes_do_not_count_towards_the_argument_limit(extra: int) -> None:
    for letter in ("\u4e2d", "\U0001f600"):
        value = {"name": letter * (MAX_ARGUMENTS - len('{"name":""}') + extra)}
        for arguments in (value, json.dumps(value)):
            reply = raw(RawCall("look_up", arguments))
            if extra:
                assert refused(reply).kind is ErrorKind.INVALID_REPLY
            else:
                assert send(reply).message.calls[0].arguments == value


@pytest.mark.parametrize("extra", [0, 1])
def test_spaces_do_not_count_towards_the_argument_limit(extra: int) -> None:
    value = {"name": "a" * (MAX_ARGUMENTS - len('{"name":""}') + extra)}
    for arguments in (
        value,
        json.dumps(value, separators=(",", ":")),
        json.dumps(value),
        json.dumps(value, indent=8),
    ):
        reply = raw(RawCall("look_up", arguments))
        if extra:
            assert refused(reply).kind is ErrorKind.INVALID_REPLY
        else:
            assert send(reply).message.calls[0].arguments == value


@pytest.mark.parametrize(
    ("finish", "kind"),
    [
        (Finish.TRUNCATED, ErrorKind.TRUNCATED),
        (Finish.REFUSED, ErrorKind.REFUSED),
        (Finish.MALFORMED, ErrorKind.INVALID_REPLY),
        (Finish.INVALID_REQUEST, ErrorKind.INVALID_REQUEST),
    ],
)
def test_an_unfinished_reply_is_never_used(finish: Finish, kind: ErrorKind) -> None:
    usage = AiUsage()
    reply = raw(RawCall("look_up", CALL), finish=finish)
    assert refused(reply, usage=usage).kind is kind
    assert (usage.tokens, usage.records[0].estimated) == (165, False)


# Provider-only data


def conversation(first: AssistantMessage) -> tuple[Message, ...]:
    results = ToolResults(
        tuple(ToolResult(call.id, call.name, "found") for call in first.calls)
    )
    return (QUESTION, first, results)


def test_provider_data_goes_back_unchanged_to_the_same_provider() -> None:
    first = send(TWO_CALLS).message
    provider = FakeProvider(MODEL.provider, [raw()])
    complete(provider, ask(MODEL, *conversation(first)), AiUsage(), allowed=ALLOWED)
    assert provider.requests[0].messages[1] == first
    assert opaque_data(provider.requests[0]) == list(ATTACHED)


def test_provider_data_never_goes_to_another_provider() -> None:
    first = send(
        raw(RawText("", opaque=b"own"), *TWO_CALLS.parts[1:], opaque="reasoning")
    ).message
    provider = FakeProvider(OTHER.provider, [raw(model=OTHER.name)])
    complete(provider, ask(OTHER, *conversation(first)), AiUsage(), allowed=ALLOWED)
    sent = provider.requests[0].messages[1]
    assert isinstance(sent, AssistantMessage)
    assert opaque_data(provider.requests[0]) == []
    # The calls stay, and the empty part that only held data is gone.
    assert [part.id for part in sent.parts if isinstance(part, ToolCall)] == [
        call.id for call in first.calls
    ]
    assert len(sent.parts) == 2
    # The caller's history still has the data for the first provider.
    assert first.parts[0].opaque == Opaque("fake", b"own")


def test_mixed_history_returns_only_the_own_data() -> None:
    mine = AssistantMessage((TextPart("a", Opaque("fake", b"mine")),))
    theirs = AssistantMessage((TextPart("b", Opaque("other", b"theirs")),))
    request = ask(MODEL, QUESTION, mine, QUESTION, theirs, QUESTION)
    assert opaque_data(prepare(request)) == [b"mine"]
    assert opaque_data(prepare(replace(request, model=OTHER))) == [b"theirs"]


# Secrets


@pytest.mark.parametrize(
    "hidden", [ApiKey(SECRET), Opaque("fake", SECRET), Opaque("fake", SECRET.encode())]
)
def test_hidden_values_do_not_show(hidden: ApiKey | Opaque) -> None:
    shown = f"{hidden} {hidden!r} {hidden!s} {[hidden]} {hidden:}"
    assert SECRET not in shown
    assert copy.deepcopy(hidden) is hidden
    assert not hasattr(hidden, "__dict__")
    with pytest.raises(TypeError) as pickled:
        pickle.dumps(hidden)
    with pytest.raises(TypeError) as dumped:
        json.dumps(hidden)
    with pytest.raises(AttributeError):
        hidden._value = "changed"
    assert SECRET not in str(pickled.value) + str(dumped.value)


@pytest.mark.parametrize(
    "value", ["", SECRET + "\n", SECRET + " ", SECRET + "é", None, SECRET.encode()]
)
def test_a_bad_key_is_refused_without_showing_it(value: str) -> None:
    with pytest.raises(ValueError, match="key") as caught:
        ApiKey(value)
    assert SECRET not in str(caught.value)
    assert ApiKey(SECRET).reveal() == SECRET


def test_provider_data_stays_out_of_messages_records_and_dicts() -> None:
    usage = AiUsage()
    reply = send(
        raw(RawCall("look_up", CALL, opaque=SECRET), opaque=SECRET.encode()),
        usage=usage,
    )
    request = ask(MODEL, *conversation(reply.message))
    assert SECRET not in f"{reply} {request} {usage.record()}"
    assert SECRET not in str(asdict(reply)) + str(asdict(request))
    assert SECRET not in repr(RawText("x", SECRET)) + repr(raw(opaque=SECRET))
    assert SECRET not in repr(RawCall("look_up", CALL, opaque=SECRET))


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError(f"Incorrect API key provided: {SECRET}"),
        ProviderError(ErrorKind.AUTHENTICATION, status=401),
        TimeoutError(SECRET),
    ],
)
def test_an_error_never_shows_the_key(
    failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    class Adapter:
        name = MODEL.provider

        def send(self, request: Request) -> RawReply:
            try:
                raise ValueError(SECRET)
            except ValueError as error:
                raise failure from error

    with pytest.raises(ProviderError) as caught:
        complete(Adapter(), ask(MODEL), AiUsage(), allowed=ALLOWED)
    error = caught.value
    assert error.__cause__ is None
    assert error.__context__ is None
    logging.getLogger("test").error("failed", exc_info=error)
    # Frames are left out: this test's own source lines name the constant only.
    assert SECRET not in "".join(traceback.format_exception(error)) + caplog.text


def test_credentials_are_hidden_before_sending() -> None:
    call = AssistantMessage(
        (TextPart(f"token={SECRET}"), ToolCall("1", "look_up", CALL))
    )
    request = replace(
        ask(
            MODEL,
            UserMessage(f"key {KEY_SHAPE}"),
            call,
            ToolResults((ToolResult("1", "look_up", f"password: {SECRET}"),)),
        ),
        system=f"https://user:{SECRET}@example.invalid/",
    )
    provider = FakeProvider(MODEL.provider, [raw()])
    complete(provider, request, AiUsage(), allowed=ALLOWED)
    sent = str(asdict(provider.requests[0]))
    assert SECRET not in sent
    assert KEY_SHAPE not in sent
    assert sent.count("[redacted]") == 4


def test_a_tool_call_with_a_credential_cannot_be_built() -> None:
    for call_id, arguments in (
        ("1", json.dumps({"name": KEY_SHAPE})),
        (KEY_SHAPE, CALL),
    ):
        with pytest.raises(ValueError, match="credential") as caught:
            ToolCall(call_id, "look_up", arguments)
        assert KEY_SHAPE not in str(caught.value)


def test_a_credential_in_reply_text_is_hidden() -> None:
    assert KEY_SHAPE not in send(raw(RawText(f"Use {KEY_SHAPE}."))).message.text


ESCAPED = "\\u0067" + KEY_SHAPE[1:]


@pytest.mark.parametrize(
    "texts",
    [
        (KEY_SHAPE[:9], KEY_SHAPE[9:]),
        (KEY_SHAPE[:3], KEY_SHAPE[3:12], KEY_SHAPE[12:]),
        ("token=x and " + KEY_SHAPE[:9], KEY_SHAPE[9:]),
        ("password: ", SECRET),
        (ESCAPED,),
        (json.dumps({"note": KEY_SHAPE}).replace("gsk_", "\\u0067sk_"),),
        (ESCAPED[:5], ESCAPED[5:]),
        (f"log line\n{ESCAPED} more",),
        ("token=" + KEY_SHAPE[:9], KEY_SHAPE[9:]),
        ("password: " + KEY_SHAPE[:20], KEY_SHAPE[20:] + " end"),
        ("x", "token=" + KEY_SHAPE[:9], "", KEY_SHAPE[9:]),
        ('Output: {"log":"use\\n' + KEY_SHAPE + '"}',),
        ('Output: {"log":"{\\"password\\":\\"' + SECRET + '\\"}"}',),
        ('{"u":"https:\\/\\/user:' + SECRET + '@example.invalid"}',),
        (json.dumps(json.dumps(json.dumps({"password": SECRET}))),),
    ],
)
def test_a_split_or_escaped_credential_is_hidden(texts: tuple[str, ...]) -> None:
    def shown(text: str) -> bool:
        plain = text.replace("\\u0067", "g")
        # A long piece of the key is as bad as the whole key.
        return KEY_SHAPE[-12:] in plain or SECRET in plain

    # In a reply, with the provider data still in its place.
    message = send(raw(*[RawText(text, opaque=b"kept") for text in texts])).message
    assert not shown(message.text)
    assert [part.opaque for part in message.parts] == [Opaque("fake", b"kept")] * len(
        texts
    )
    # In a history built by hand, and in every other text that is sent.
    old = AssistantMessage(tuple(TextPart(text) for text in texts))
    whole = "".join(texts)
    call = AssistantMessage((ToolCall("1", "look_up", CALL),))
    provider = FakeProvider(MODEL.provider, [raw()])
    request = replace(
        ask(
            MODEL,
            QUESTION,
            old,
            UserMessage(whole),
            call,
            ToolResults((ToolResult("1", "look_up", whole),)),
        ),
        system=whole,
    )
    complete(provider, request, AiUsage(), allowed=ALLOWED)
    sent = provider.requests[0]
    assert isinstance(sent.messages[1], AssistantMessage)
    assert not shown(sent.messages[1].text)
    assert not shown(str(asdict(sent)))


@pytest.mark.parametrize("cut", [3, 15, 30])
def test_a_credential_split_over_tool_results_is_hidden(cut: int) -> None:
    request = ask(
        MODEL,
        QUESTION,
        CALLS,
        ToolResults(
            (
                replace(ONE, content=KEY_SHAPE[:cut], is_error=True),
                replace(TWO, content=KEY_SHAPE[cut:]),
            )
        ),
    )
    provider = FakeProvider(MODEL.provider, [raw()])
    complete(provider, request, AiUsage(), allowed=ALLOWED)
    results = provider.requests[0].messages[2]
    assert isinstance(results, ToolResults)
    assert [(item.content, item.is_error) for item in results.results] == [
        ("[redacted]", True),
        ("[redacted]", False),
    ]


def test_a_credential_split_over_tool_calls_is_refused() -> None:
    calls = [
        RawCall("look_up", {"name": KEY_SHAPE[:15]}),
        RawCall("look_up", {"name": KEY_SHAPE[15:]}),
    ]
    assert refused(raw(*calls)).kind is ErrorKind.INVALID_REPLY
    tool = Tool("pick", "Pick.", (Parameter("names", "string_list", "Names"),))
    request = replace(ask(MODEL), tools=(tool,))
    split = RawCall("pick", {"names": [KEY_SHAPE[:15], KEY_SHAPE[15:]]})
    assert refused(raw(split), request=request).kind is ErrorKind.INVALID_REPLY
    # Harmless neighbours stay.
    urls = {"names": ["https://example.invalid", "user@example.invalid", "token", ":a"]}
    assert send(raw(RawCall("pick", urls)), request=request).message.calls


def escape_all(text: str) -> str:
    return "".join(f"\\u{ord(letter):04x}" for letter in text)


SPLIT_KEYS = [
    ("ok", KEY_SHAPE[:15], KEY_SHAPE[15:]),
    ("\\u0067" + KEY_SHAPE[1:15], KEY_SHAPE[15:]),
    ("ok", "\\u0067" + KEY_SHAPE[1:15], KEY_SHAPE[15:]),
    # The same, encoded a second time.
    ("ok", "\\\\u0067" + KEY_SHAPE[1:15], KEY_SHAPE[15:]),
    ("ok", KEY_SHAPE[:3], KEY_SHAPE[3:9], KEY_SHAPE[9:]),
    ("ok", KEY_SHAPE[:9], "", KEY_SHAPE[9:20], KEY_SHAPE[20:], "done"),
    ("a", *KEY_SHAPE),
    ("1.2.3", escape_all(KEY_SHAPE)[:50], escape_all(KEY_SHAPE)[50:]),
    # The cut goes through an escape.
    ("ok", "\\u00", "67" + KEY_SHAPE[1:]),
    ("ok ", "\\", "u0067" + KEY_SHAPE[1:15], KEY_SHAPE[15:]),
]


def results_request(*texts: str) -> Request:
    numbers = range(len(texts))
    calls = [ToolCall(str(i), "look_up", '{"name":"a"}') for i in numbers]
    results = [ToolResult(str(i), "look_up", text) for i, text in enumerate(texts)]
    return ask(
        MODEL, QUESTION, AssistantMessage(tuple(calls)), ToolResults(tuple(results))
    )


def contents(request: Request) -> list[str]:
    results = request.messages[2]
    assert isinstance(results, ToolResults)
    return [result.content for result in results.results]


@pytest.mark.parametrize("texts", SPLIT_KEYS)
def test_a_split_key_is_hidden_wherever_it_starts(texts: tuple[str, ...]) -> None:
    hidden = ["[redacted]" if text else "" for text in texts]
    provider = FakeProvider(MODEL.provider, [raw()])
    small = replace(results_request(*texts[:32]), max_output_tokens=100)
    if len(texts) <= 32:
        complete(provider, small, AiUsage(), allowed=ALLOWED)
        assert contents(provider.requests[0]) == hidden
    message = AssistantMessage(tuple(TextPart(text) for text in texts))
    sent = prepare(ask(MODEL, QUESTION, message, QUESTION)).messages[1]
    assert isinstance(sent, AssistantMessage)
    assert sent.text == "[redacted]" * sum(map(bool, texts))


PICK = Tool("pick", "Pick.", (Parameter("names", "string_list", "Names"),))


@pytest.mark.parametrize("texts", SPLIT_KEYS)
def test_a_split_key_in_arguments_is_refused(texts: tuple[str, ...]) -> None:
    request = replace(ask(MODEL), tools=(PICK, *ask(MODEL).tools))
    replies = [raw(RawCall("pick", {"names": list(texts)}))]
    if len(texts) <= 10:
        replies.append(raw(*(RawCall("look_up", {"name": text}) for text in texts)))
    for reply in replies:
        error = refused(reply, request=request)
        assert error.kind is ErrorKind.INVALID_REPLY
        shown = everything_shown(error)
        for text in texts:
            assert len(text) < 6 or text not in shown
    # Also in nested values and in names, as in an older call.
    for arguments in (
        [{"a": {"b": [text]}} for text in texts],
        [{text: [number]} for number, text in enumerate(texts)],
    ):
        calls = [
            ToolCall(str(number), "look_up", json.dumps(value))
            for number, value in enumerate(arguments)
        ]
        with pytest.raises(ValueError, match="contain a credential") as caught:
            AssistantMessage(tuple(calls))
        assert str(caught.value) == "The tool calls contain a credential"


@pytest.mark.parametrize("rounds", [0, 1, 2, 3])
@pytest.mark.parametrize("before", ["", "ok ", '{"log": "', "a\\n"])
def test_a_complete_key_behind_escapes_is_found(rounds: int, before: str) -> None:
    key = KEY_SHAPE
    for _ in range(rounds):
        key = escape_all(KEY_SHAPE) if key == KEY_SHAPE else key.replace("\\", "\\\\")
    text = before + key
    assert contents(prepare(results_request("ok", text))) in (
        ["ok", "[redacted]"],
        ["ok", before + "[redacted]"],
        ["[redacted]", "[redacted]"],
    )
    error = refused(raw(RawCall("look_up", {"name": text})))
    assert error.kind is ErrorKind.INVALID_REPLY
    assert key not in everything_shown(error)


# One made-up key for each shape in the frozen pattern.
ALL_SHAPES = [
    "AI" + "za" + "Aa1" * 12,
    KEY_SHAPE,
    "sk-or" + "-v1-" + "Aa1" * 8,
    "sk-" + "ant-" + "Aa1" * 8,
    "sk-" + "proj-" + "Aa1" * 8,
    "gh" + "p_" + "Aa1" * 8,
    "github" + "_pat_" + "Aa1" * 8,
    "AK" + "IA" + "ABCDEFGH12345678",
    "xo" + "xb-" + "Aa1" * 8,
]


@pytest.mark.parametrize("key", ALL_SHAPES)
def test_complete_keys_are_found_only_as_whole_words(key: str) -> None:
    for text in (key, f"use {key} now", json.dumps({"log": key}), escape_all(key)):
        sent = prepare(ask(MODEL, UserMessage(text))).messages[0]
        assert isinstance(sent, UserMessage)
        assert "[redacted]" in sent.text
        assert key not in sent.text
        assert escape_all(key) not in sent.text
        call = RawCall("look_up", {"name": text})
        assert refused(raw(call)).kind is ErrorKind.INVALID_REPLY


GITHUB_KEY = "gh" + "p_" + "Bb2" * 10
SPLIT_CALLS = (
    RawCall("look_up", {"name": KEY_SHAPE[:15]}),
    RawCall("look_up", {"name": KEY_SHAPE[15:]}),
)


def assert_missed(text: str) -> None:
    """Known limit: this credential gets through, here and in the shared rules."""
    assert redact_credentials(text) == text
    assert not credential_content(text.encode())
    assert contents(prepare(results_request("ok ", text))) == ["ok ", text]
    reply = send(raw(RawText(text), RawCall("look_up", {"name": text})))
    assert reply.message.text == text
    assert reply.message.calls[0].arguments == {"name": text}


# The tests named test_known_limit_... show credentials that get through. They hold the
# table in docs/ai-provider-contract.md. A better rule may change them on purpose.
@pytest.mark.parametrize("key", ALL_SHAPES)
@pytest.mark.parametrize("before", ["my", "7", "_", "\x1b[32m", "%3D"])
def test_known_limit_a_word_character_before_a_key(key: str, before: str) -> None:
    assert_missed(f"Key {before}{key}")


@pytest.mark.parametrize("key", ALL_SHAPES)
@pytest.mark.parametrize("after", ["_log", "suffix", "7", "\u00e9", "\u4e2d"])
def test_letters_after_a_key_are_hidden_with_it(key: str, after: str) -> None:
    text = f"Key {key}{after}"
    assert contents(prepare(results_request("ok ", text))) == ["ok ", "Key [redacted]"]
    error = refused(raw(RawCall("look_up", {"name": text})))
    assert error.kind is ErrorKind.INVALID_REPLY


@pytest.mark.parametrize(
    "text",
    [
        f"password_file={SECRET}",
        f"jwttoken={SECRET}",
        f"/token={SECRET}",
        f"-p {SECRET}",
        f"password is {SECRET}",
        f"https://user:a/{SECRET}@host.invalid",
        f"Cookie: session={SECRET}",
        f"PuTTY-User-Key-File-3: ssh-ed25519\nPrivate-Lines: 1\n{SECRET}",
        f"----BEGIN SSH2 PRIVATE KEY----\n{SECRET}",
        # These could be versions.
        "api_key=1.2.3",
        "dbpassword=123",
    ],
)
def test_known_limit_other_forms(text: str) -> None:
    assert_missed(text)


def test_known_limit_a_split_key_next_to_a_complete_one_is_not_listed() -> None:
    usage = AiUsage()
    reply = raw(RawCall("look_up", {"name": GITHUB_KEY}), *SPLIT_CALLS)
    assert refused(reply, usage=usage).kind is ErrorKind.INVALID_REPLY
    assert usage.records[0].possible_keys == ("reply call 1 arguments",)


def package_names() -> list[str]:
    """Realistic names that hold the start of a key inside a word."""
    names = []
    for name in (
        "task-proj-requirements-generator",
        "disk-ant-colony-optimization-tools",
        "my_github_pat_rotation_helper_tool",
        "task-proj-requirements-generator2",
        "risk-proj-estimation-toolkit-3000",
        "pygsk" + "_RenderingBenchmarkTools",
    ):
        words = name.split("-")
        capitals = "-".join([*words[:2], *(word.capitalize() for word in words[2:])])
        for base in (
            name,
            name.title(),
            name.upper(),
            capitals,
            name.replace("-", "_"),
            name.replace("-", "_").title(),
        ):
            names += [
                base + ending
                for ending in (
                    "",
                    "==1.2.3",
                    ">=2.0,<3",
                    "-2.0.tar.gz",
                    "-2.0.zip",
                    "@1.4.0",
                    "/1.0@user/stable",
                    " v2.1.0",
                    "-2.0-py3-none-any.whl",
                    "-2.0.0-cp312-cp312-manylinux_2_17_aarch64.whl",
                    "-1.0-SNAPSHOT.jar",
                    "-1.0.RELEASE.jar",
                    "-1.0.0-RC1.jar",
                    "-2-SNAPSHOT.jar",
                    "-2.0.0-Final.jar",
                    "-1.0-20261226.101010-3.jar",
                    "-v2-RC1.zip",
                    "-2B.jar",
                    "-0.1.0+Build5",
                    "[Extra2]==1.0",
                )
            ]
    return list(dict.fromkeys(names))


def test_package_names_are_never_taken_for_keys() -> None:
    names = package_names()
    assert len(names) >= 540
    request = replace(ask(MODEL), tools=(PICK, *ask(MODEL).tools))
    for name in names:
        texts = ["Looking ", f"Collecting {name}\n", "Done.", name, "PyYAML", "3.0"]
        assert contents(prepare(results_request(*texts))) == texts
        listed = RawCall("pick", {"names": [name, "PyYAML", "3.0"]})
        usage = AiUsage()
        reply = send(
            raw(RawCall("look_up", {"name": name}), listed),
            request=request,
            usage=usage,
        )
        assert reply.message.calls[0].arguments == {"name": name}
        assert usage.records[0].possible_keys == ()


def test_the_record_says_where_a_possible_key_was_but_not_what() -> None:
    usage = AiUsage()
    request = replace(
        results_request("ok\n", f"token={SECRET}"),
        system=f"password: {SECRET}",
    )
    request = replace(
        request, messages=(UserMessage(f"Use {KEY_SHAPE}"), *request.messages[1:])
    )
    # Only the second call is refused, and the first text is not to blame.
    reply = raw(
        RawText("Sure."),
        RawCall("look_up", {"name": "alpha"}),
        RawCall("look_up", {"name": KEY_SHAPE}),
    )
    error = refused(reply, request=request, usage=usage)
    record = usage.records[0]
    assert record.outcome == "invalid_reply"
    assert record.possible_keys == (
        "system",
        "message 1",
        "message 3 result 2",
        "reply call 2 arguments",
    )
    shown = json.dumps(usage.record()) + repr(record) + everything_shown(error)
    shown += str(asdict(prepare(request)))
    assert '"message 3 result 2"' in shown
    assert SECRET not in shown
    assert KEY_SHAPE not in shown


@pytest.mark.parametrize(
    ("reply", "places"),
    [
        # The two inputs from the review.
        (
            raw(RawText(GITHUB_KEY), RawCall("look_up", {"name": KEY_SHAPE})),
            ["reply text 1", "reply call 1 arguments"],
        ),
        (raw(RawText("Done."), model=GITHUB_KEY), ["reply model name"]),
        # Each field alone.
        (raw(model=f"token={SECRET}"), ["reply model name"]),
        (raw(RawText("Fine."), RawText(f"token={SECRET}")), ["reply text 2"]),
        (raw(RawCall(KEY_SHAPE, CALL)), ["reply call 1 name"]),
        (raw(RawCall("look_up", CALL, id=KEY_SHAPE)), ["reply call 1 ID"]),
        (
            raw(RawCall("look_up", CALL), RawCall("look_up", {"name": KEY_SHAPE})),
            ["reply call 2 arguments"],
        ),
        (raw(RawCall("look_up", {KEY_SHAPE: "a"})), ["reply call 1 arguments"]),
        (raw(*SPLIT_CALLS), ["reply arguments of all calls together"]),
        # Refused for another reason first.
        (raw(RawCall("look_up", f"broken {KEY_SHAPE}")), ["reply call 1 arguments"]),
        (raw(RawCall("unknown", {"x": KEY_SHAPE})), ["reply call 1 arguments"]),
        (raw(RawText(KEY_SHAPE), finish=Finish.TRUNCATED), ["reply text 1"]),
        (raw(RawText(KEY_SHAPE), finish=Finish.REFUSED), ["reply text 1"]),
        (raw(RawText(KEY_SHAPE), finish=Finish.MALFORMED), ["reply text 1"]),
        # Everything at once.
        (
            raw(
                RawCall(KEY_SHAPE, {"name": KEY_SHAPE}, id=GITHUB_KEY),
                RawText(f"password: {SECRET}\n"),
                RawCall("look_up", CALL),
                RawCall("look_up", f"[{KEY_SHAPE}", id=KEY_SHAPE),
                RawText("Fine.\n"),
                RawText(GITHUB_KEY),
                model=KEY_SHAPE,
            ),
            [
                "reply model name",
                "reply text 1",
                "reply text 3",
                "reply call 1 name",
                "reply call 1 ID",
                "reply call 1 arguments",
                "reply call 3 ID",
                "reply call 3 arguments",
            ],
        ),
    ],
)
def test_every_place_in_a_reply_is_listed_once(
    reply: RawReply, places: list[str]
) -> None:
    usage = AiUsage()
    with suppress(ProviderError):
        send(reply, usage=usage)
    assert list(usage.records[0].possible_keys) == places
    shown = json.dumps(usage.record()) + repr(usage.records)
    for secret in (KEY_SHAPE, GITHUB_KEY, SECRET, KEY_SHAPE[:15], KEY_SHAPE[15:]):
        assert secret not in shown


def test_every_place_in_a_request_is_listed_once() -> None:
    def record(request: Request) -> tuple[str, ...]:
        usage = AiUsage()
        complete(FakeProvider("fake", [raw()]), request, usage, allowed=ALLOWED)
        return usage.records[0].possible_keys

    clean = ask(
        MODEL,
        QUESTION,
        AssistantMessage((TextPart("One.\n"), TextPart("Two.\n"), *CALLS.parts)),
        ToolResults((ONE, TWO)),
        UserMessage("Go on."),
    )
    assert record(clean) == ()
    assistant, results = clean.messages[1], clean.messages[2]
    assert isinstance(assistant, AssistantMessage)
    assert isinstance(results, ToolResults)
    second_text = AssistantMessage(
        (assistant.parts[0], TextPart(KEY_SHAPE), *CALLS.parts)
    )
    second_result = ToolResults(
        (replace(ONE, content="found\n"), replace(TWO, content=KEY_SHAPE))
    )
    changes: list[tuple[int, Message, str]] = [
        (0, UserMessage(KEY_SHAPE), "message 1"),
        (1, second_text, "message 2 text 2"),
        (2, second_result, "message 3 result 2"),
        (3, UserMessage(f"token={SECRET}"), "message 4"),
    ]
    everything = list(clean.messages)
    for index, message, place in changes:
        messages = list(clean.messages)
        messages[index] = everything[index] = message
        assert record(replace(clean, messages=tuple(messages))) == (place,)
    assert record(replace(clean, system=KEY_SHAPE)) == ("system",)
    assert record(replace(clean, system=KEY_SHAPE, messages=tuple(everything))) == (
        "system",
        *(place for _, _, place in changes),
    )


def test_listing_places_never_fails_on_odd_replies() -> None:
    odd: list[object] = [None, 5, b"x", ["a"], {1: 2}, "\ud800", {"a": {"b"}}]
    deep = "[" * 5_000
    for value in (*odd, deep, "a" * (2 * MAX_TEXT)):
        reply = raw(RawText(value), RawCall(value, value, value), model=value)
        usage = AiUsage()
        assert refused(reply, usage=usage).kind is ErrorKind.MODEL_MISMATCH
        assert usage.records[0].possible_keys == ()
    many = raw(*[RawText("a" * MAX_REPLY_TEXT)] * 1_000)
    assert refused(many).kind is ErrorKind.INVALID_REPLY
    # Provider-only data is not checked, so that it is never altered.
    usage = AiUsage()
    send(raw(RawText("Done.", KEY_SHAPE), opaque=KEY_SHAPE), usage=usage)
    assert usage.records[0].possible_keys == ()


def test_other_refusals_name_no_possible_key() -> None:
    usage = AiUsage()
    refused(raw(RawCall("unknown", CALL)), usage=usage)
    send(raw(RawText("Done.")), usage=usage)
    assert [record.possible_keys for record in usage.records] == [(), ()]


HARMLESS = [
    "task-projection-learn-with-a-long-name-2.0",
    "disk-antenna",
    "tokenizers==0.13.3",
    "python-jose[cryptography]>=3.3",
    "sha256:" + "0123456789abcdef" * 4,
    "--hash=sha256:" + "fedcba9876543210" * 4,
    '{"versions": ["1.0", "1.0.1", "2.0rc1"], "next": null}',
    "https://files.example.invalid/packages/ab/cd/pkg-1.0-py3-none-any.whl",
    "C:\\new\\tokens\\file.whl",
    "ok",
]


def test_ordinary_text_split_over_results_and_arguments_stays() -> None:
    folder = Path(__file__).parent / "fixtures" / "classifier"
    logs = [
        path.read_bytes().decode(errors="replace")[:20_000]
        for path in sorted(folder.glob("real-*.log"))
    ]
    assert len(logs) >= 5
    texts = [*logs, *(json.dumps({"log": log}) for log in logs), " ".join(HARMLESS)]
    source = random.Random(19)
    for text in texts:
        for _ in range(6):
            cuts = sorted(source.randrange(len(text) + 1) for _ in range(9))
            pieces = [text[start:end] for start, end in pairwise([0, *cuts, len(text)])]
            assert contents(prepare(results_request(*pieces))) == pieces
    request = replace(ask(MODEL), tools=(PICK,))
    for _ in range(50):
        names = source.sample(HARMLESS, len(HARMLESS))
        assert contents(prepare(results_request(*names))) == names
        reply = send(raw(RawCall("pick", {"names": names})), request=request)
        assert reply.message.calls[0].arguments == {"names": names}


@pytest.mark.parametrize("text", ["1.2.3, ", "\\u005c", '"\\', "x:y=", "a"])
def test_the_largest_sizes_are_checked_in_time(text: str) -> None:
    # Far above the measured times, because test machines can be slow.
    start = time.perf_counter()
    largest = (text * MAX_TEXT)[:MAX_TEXT]
    assert contents(prepare(results_request(*[largest] * 10))) == [largest] * 10
    assert time.perf_counter() - start < 60
    # As many short pieces as the arguments of ten calls can hold.
    names = [text] * ((MAX_ARGUMENTS - 12) // (len(json.dumps(text)) + 1))
    request = replace(ask(MODEL), tools=(PICK,))
    start = time.perf_counter()
    reply = send(raw(*[RawCall("pick", {"names": names})] * 10), request=request)
    assert len(reply.message.calls) == 10
    assert time.perf_counter() - start < 30


def test_long_results_are_not_hidden_because_of_their_sum() -> None:
    long = "a" * (MAX_TEXT // 2 + 1)
    results = ToolResults((replace(ONE, content=long), replace(TWO, content=long)))
    request = ask(MODEL, QUESTION, CALLS, results)
    assert prepare(request) == request


def test_a_credential_that_is_left_after_hiding_hides_the_whole_text() -> None:
    text = f"--password --password basic {SECRET}"
    assert contents(prepare(results_request(text))) == ["[redacted]"]


def test_a_split_key_that_starts_inside_an_escape_is_found() -> None:
    # The letter before the key belongs to the same piece as the start of the escape.
    pieces = ["ok\\u00", "67" + KEY_SHAPE[1:15], KEY_SHAPE[15:]]
    assert contents(prepare(results_request(*pieces))) == ["[redacted]"] * 3
    request = replace(ask(MODEL), tools=(PICK,))
    reply = raw(RawCall("pick", {"names": pieces}))
    assert refused(reply, request=request).kind is ErrorKind.INVALID_REPLY


def test_a_key_split_over_argument_names_is_refused() -> None:
    names = {KEY_SHAPE[:15]: "!", KEY_SHAPE[15:]: "!"}
    with pytest.raises(PossibleKey) as caught:
        AssistantMessage((ToolCall("1", "look_up", json.dumps(names)),))
    assert caught.value.place == "arguments of all calls together"


@pytest.mark.parametrize("depth", [0, 5_000, 100_000])
@pytest.mark.parametrize(
    "text",
    [
        f"https://user:{SECRET}@example.invalid",
        f"-----BEGIN RSA PRIVATE KEY-----\n{SECRET}",
    ],
)
def test_a_credential_behind_deep_nesting_is_refused(text: str, depth: int) -> None:
    """The shared search stops at the nesting, so the text is searched as it is."""
    with pytest.raises(PossibleKey):
        Tool("look_up", "[" * depth + text)


@pytest.mark.parametrize("depth", [500, 1100, 5000, 100_000])
def test_deeply_nested_text_is_handled(depth: int) -> None:
    text = "[" * depth + "0" + "]" * depth
    escaped = "\\u005b" * (depth // 10) + "0" + "\\u005d" * (depth // 10)
    for harmless in (text, escaped, json.dumps(text)):
        request = ask(MODEL, UserMessage(harmless))
        assert prepare(request) == request
    for hidden in (
        KEY_SHAPE,
        f"password: {SECRET}",
        ESCAPED,
        f"\\u0070assword: {SECRET}",
    ):
        nested_secret = "[" * depth + json.dumps(hidden).replace("\\\\", "\\")
        message = prepare(ask(MODEL, UserMessage(nested_secret))).messages[0]
        assert isinstance(message, UserMessage)
        assert SECRET not in message.text
        assert KEY_SHAPE[1:] not in message.text
    # The same in a reply and in an older call.
    assert send(raw(RawText(text[:MAX_REPLY_TEXT])))
    try:
        ToolCall("1", "look_up", f'{{"name":{text}}}')
    except ValueError as error:
        assert "nested" in str(error) or "Expected" in str(error)


def test_the_cli_never_prints_local_values() -> None:
    # A refused tool definition would show its text there.
    assert app.pretty_exceptions_show_locals is False


def test_harmless_text_is_not_changed() -> None:
    log = (
        "Collecting tokenizers==0.13.3\\nERROR: No matching distribution found\n"
        "  Using cached C:\\\\new\\\\tokens\\\\file.whl (12 kB)\n"
    )
    for text in (
        log,
        json.dumps({"log": log, "js-tokens": "^4.0.0"}),
        "token>=1; python_version<'3.13'",
        "",
        "a \\u0041 b",
        "the token",
        "C:\\users\\u1234",
        "[1, 2]",
    ):
        request = ask(MODEL, UserMessage(text))
        assert prepare(request) == request


def test_text_that_grows_too_long_is_hidden_completely() -> None:
    text = "token=a " * (MAX_TEXT // 8)
    message = prepare(ask(MODEL, UserMessage(text))).messages[0]
    assert message == UserMessage("[redacted]")


@pytest.mark.parametrize("text", [f"token={SECRET}", KEY_SHAPE, ESCAPED])
def test_a_tool_definition_cannot_hold_a_credential(text: str) -> None:
    for build in (
        lambda: Tool("a", text),
        lambda: Parameter("a", "string", text),
        lambda: Parameter("a", "string", "", choices=("b", text)),
    ):
        with pytest.raises(ValueError, match="credential") as caught:
            build()
        assert text not in str(caught.value)
    with pytest.raises(ValueError, match="credential"):
        Tool(KEY_SHAPE, "")


def everything_shown(error: BaseException) -> str:
    """The traceback as a debugging tool would log it, with all local values."""
    report = traceback.TracebackException.from_exception(error, capture_locals=True)
    # This test's own frame holds the made-up reply.
    inner = [frame for frame in report.stack if frame.filename != __file__]
    return repr([frame.locals for frame in inner]) + str(error) + repr(error.args)


def test_raw_replies_hide_their_values() -> None:
    call = RawCall(SECRET, {"name": SECRET}, SECRET, SECRET.encode())
    reply = RawReply(
        SECRET, (call, RawText(SECRET, SECRET)), Finish.COMPLETE, USAGE, SECRET
    )
    odd = Usage(SECRET, 1, SECRET, 2)
    shown = f"{reply} {reply!r} {call} {odd} {asdict(reply)} {asdict(odd)}"
    assert SECRET not in shown
    # Also where an adapter should not put them.
    wrong = RawReply(
        1,
        cast(tuple[RawText], (SECRET, RawText("a"))),
        cast(Finish, SECRET),
        cast(Usage, {"input": SECRET}),
    )
    other = replace(wrong, parts=cast(tuple[RawText], [SECRET]))
    assert SECRET not in f"{wrong} {asdict(wrong)} {other} {asdict(other)}"
    # The rules can still read them, also after a change of another field.
    changed = replace(reply, finish=Finish.TRUNCATED)
    assert changed.read("model") == SECRET
    assert call.read("arguments") == {"name": SECRET}


@pytest.mark.parametrize(
    "reply",
    [
        raw(RawCall("look_up", {"name": KEY_SHAPE}), opaque=SECRET),
        raw(RawCall("look_up", f"broken {SECRET}")),
        raw(RawText(SECRET), model=SECRET),
        raw(RawText(SECRET), finish=Finish.TRUNCATED, usage=Usage(SECRET, SECRET)),
        ValueError(SECRET),
    ],
)
def test_a_traceback_with_local_values_shows_no_secret(
    reply: RawReply | Exception,
) -> None:
    shown = everything_shown(refused(reply))
    assert SECRET not in shown
    assert KEY_SHAPE not in shown


def test_a_refused_request_shows_no_secret() -> None:
    request = ask(ModelId("fake", "unlisted"), UserMessage(f"token={SECRET}"))
    with pytest.raises(ValueError, match="free models") as caught:
        complete(FakeProvider("fake", [raw()]), request, AiUsage(), allowed=ALLOWED)
    assert SECRET not in everything_shown(caught.value)


def test_strict_json_errors_do_not_hold_the_text() -> None:
    for text in (f'{{"a": "{SECRET}"', f'{{"{SECRET}": 1, "{SECRET}": 2}}', None):
        with pytest.raises(InvalidJson) as caught:
            read_json(cast(str, text))
        assert SECRET not in f"{vars(caught.value)} {caught.value!r}"
        assert caught.value.__context__ is None
    assert read_json(b'{"a": [1, 2.5, null]}') == {"a": [1, 2.5, None]}


def test_a_body_that_is_not_strict_json_is_an_invalid_reply() -> None:
    class Adapter:
        name = MODEL.provider

        def send(self, request: Request) -> RawReply:
            read_json(REPEATED)
            raise AssertionError

    with pytest.raises(ProviderError) as caught:
        complete(Adapter(), ask(MODEL), AiUsage(), allowed=ALLOWED)
    assert caught.value.kind is ErrorKind.INVALID_REPLY


class Stop(BaseException):
    def __init__(self) -> None:
        self.note = SECRET

    def __str__(self) -> str:
        return self.note


@pytest.mark.parametrize(
    ("stop", "kind"),
    [
        (KeyboardInterrupt(SECRET), KeyboardInterrupt),
        (SystemExit(SECRET), SystemExit),
        (SystemExit(3), SystemExit),
        (GeneratorExit(SECRET), GeneratorExit),
        (Stop(), Interrupted),
        (BaseExceptionGroup(SECRET, [KeyboardInterrupt(SECRET)]), Interrupted),
    ],
)
def test_an_interruption_is_recorded_and_shows_nothing(
    stop: BaseException, kind: type[BaseException]
) -> None:
    class Adapter:
        name = MODEL.provider

        def send(self, request: Request) -> RawReply:
            try:
                raise ValueError(SECRET)
            except ValueError as error:
                raise stop from error

    usage = AiUsage()
    with pytest.raises(kind) as caught:
        complete(Adapter(), ask(MODEL), usage, allowed=ALLOWED)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert SECRET not in everything_shown(caught.value)
    if isinstance(caught.value, SystemExit):
        assert caught.value.code == (3 if stop.args == (3,) else 1)
    record = usage.records[0]
    assert (record.outcome, record.estimated) == ("interrupted", True)
    assert record.counted_tokens == record.reserved_tokens


# Limits


def test_the_default_limits_are_the_recorded_decision() -> None:
    limits = AiLimits()
    assert (limits.max_requests, limits.max_tokens, limits.max_tool_calls) == (
        8,
        30_000,
        10,
    )
    assert AiUsage().limits == limits


@pytest.mark.parametrize(
    ("name", "most"),
    [("max_requests", 8), ("max_tokens", 30_000), ("max_tool_calls", 10)],
)
def test_a_caller_can_only_lower_the_limits(name: str, most: int) -> None:
    assert replace(AiLimits(), **{name: 1})
    assert replace(AiLimits(), **{name: most})
    with pytest.raises(ValueError, match="hard limit"):
        replace(AiLimits(), **{name: most + 1})


def test_the_reservation_covers_input_and_all_the_output() -> None:
    request, usage = ask(MODEL), AiUsage()
    expected = estimate_input_tokens(request) + request.max_output_tokens
    refused(ProviderError(ErrorKind.UNAVAILABLE), usage=usage)
    assert usage.records[0].reserved_tokens == expected == usage.tokens


def test_a_request_must_fit_the_token_limit() -> None:
    need = estimate_input_tokens(ask(MODEL)) + 512
    for limit, fits in ((need, True), (need - 1, False)):
        provider = FakeProvider(MODEL.provider, [raw()])
        usage = AiUsage(AiLimits(max_tokens=limit))
        if fits:
            complete(provider, ask(MODEL), usage, allowed=ALLOWED)
            continue
        with pytest.raises(LimitReached) as caught:
            complete(provider, ask(MODEL), usage, allowed=ALLOWED)
        assert caught.value.limit is Limit.TOKENS
        assert not provider.requests
        assert usage.requests == 0


def test_the_reservation_is_made_before_sending() -> None:
    usage = AiUsage()
    seen: list[tuple[int, int]] = []

    class Adapter:
        name = MODEL.provider

        def send(self, request: Request) -> RawReply:
            seen.append((usage.requests, usage.tokens))
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        complete(Adapter(), ask(MODEL), usage, allowed=ALLOWED)
    assert seen == [(1, estimate_input_tokens(ask(MODEL)) + 512)]
    # A stopped request stays counted in full.
    assert (usage.requests, usage.tokens) == seen[0]
    assert usage.records[0].outcome == "interrupted"


@pytest.mark.parametrize(
    "failure", [TimeoutError(), ProviderError(ErrorKind.RATE_LIMITED), OSError()]
)
def test_failed_requests_count_as_requests(failure: Exception) -> None:
    provider = FakeProvider(MODEL.provider, [failure])
    usage = AiUsage(AiLimits(max_requests=3))
    for _ in range(3):
        with pytest.raises(ProviderError):
            complete(provider, ask(MODEL), usage, allowed=ALLOWED)
    with pytest.raises(LimitReached) as caught:
        complete(provider, ask(MODEL), usage, allowed=ALLOWED)
    assert caught.value.limit is Limit.REQUESTS
    assert len(provider.requests) == usage.requests == 3


@pytest.mark.parametrize(
    "reported",
    [
        None,
        Usage(None, 45),
        Usage(120, None),
        Usage(0, 0),
        Usage(-1, 45),
        Usage(True, 45),
        Usage(120.0, 45),
        Usage("120", 45),
        Usage(120, MAX_REPORTED_TOKENS + 1),
        Usage(120, 45, -1),
        Usage(120, 45, 15, "165"),
        cast(Usage, {"input": 120, "output": 45}),
    ],
)
def test_unreported_usage_keeps_the_full_reservation(reported: Usage | None) -> None:
    usage = AiUsage()
    assert send(raw(usage=reported), usage=usage)
    record = usage.records[0]
    assert record.estimated
    assert record.counted_tokens == record.reserved_tokens == usage.tokens
    assert (record.input_tokens, record.output_tokens) == (None, None)
    assert usage.record()["tokens_estimated"] is True


@pytest.mark.parametrize(
    ("reported", "counted"),
    [
        (USAGE, 165),
        (Usage(120, 45), 165),
        (Usage(120, 0), 120),
        (Usage(120, 45, 15, 165), 165),
        # A larger total or more reasoning than output is never counted low.
        (Usage(120, 45, 15, 200), 200),
        (Usage(120, 45, 15, 10), 165),
        (Usage(120, 45, 60), 180),
        (Usage(120, MAX_REPORTED_TOKENS), 120 + MAX_REPORTED_TOKENS),
    ],
)
def test_reported_usage_replaces_the_reservation(reported: Usage, counted: int) -> None:
    usage = AiUsage()
    assert send(raw(usage=reported), usage=usage)
    assert (usage.tokens, usage.records[0].estimated) == (counted, False)


def test_usage_above_the_limit_stops_the_next_request() -> None:
    usage = AiUsage()
    assert send(raw(usage=Usage(120, 40_000)), usage=usage)
    with pytest.raises(LimitReached):
        send(raw(), usage=usage)
    assert usage.requests == 1


def test_the_tool_call_limit_covers_the_whole_job() -> None:
    usage = AiUsage(AiLimits(max_tool_calls=3))
    call = RawCall("look_up", CALL)
    assert send(raw(call, call), usage=usage)
    with pytest.raises(LimitReached) as caught:
        send(raw(call, call), usage=usage)
    assert caught.value.limit is Limit.TOOL_CALLS
    assert usage.tool_calls == 2
    assert usage.requests == 2
    assert usage.records[1].outcome == "max_tool_calls"
    assert not usage.records[1].estimated
    assert send(raw(call), usage=usage)
    assert usage.tool_calls == 3


FEW = replace(ask(MODEL), tools=(replace(LOOKUP, per_reply=2),))


def test_only_the_first_calls_of_a_limited_tool_are_used() -> None:
    usage = AiUsage(AiLimits(max_tool_calls=2))
    names = [{"name": f"kit{number}"} for number in range(18)]
    reply = send(
        raw(*(RawCall("look_up", name) for name in names)), request=FEW, usage=usage
    )
    assert [call.arguments for call in reply.message.calls] == names[:2]
    assert usage.tool_calls == 2
    assert usage.records[0].ignored == 16
    with pytest.raises(ValueError):
        replace(LOOKUP, per_reply=0)


def test_a_mistake_in_an_ignored_call_does_no_harm() -> None:
    good = [RawCall("look_up", CALL, id="1"), RawCall("look_up", CALL, id="2")]
    for bad in (
        RawCall("look_up", '{"extra": 1}'),
        RawCall("look_up", "{"),
        RawCall("look_up", CALL, id="1"),
        RawCall("look_up", CALL, id=["3"]),
    ):
        reply = send(raw(*good, bad), request=FEW)
        assert [call.id for call in reply.message.calls] == ["1", "2"]
        # Among the first two, the same mistake still counts.
        assert refused(raw(good[0], bad, good[1]), request=FEW)


def test_an_ignored_call_may_repeat_an_older_id() -> None:
    usage = AiUsage()
    old, new = RawCall("look_up", CALL, id="old"), RawCall("look_up", CALL)
    assert send(raw(old), request=FEW, usage=usage)
    assert len(send(raw(new, new, old), request=FEW, usage=usage).message.calls) == 2
    # A call that is used may not.
    assert refused(raw(new, old), request=FEW, usage=usage)


def test_a_credential_in_an_ignored_call_refuses_the_reply() -> None:
    good = RawCall("look_up", CALL)
    for last in (
        RawCall("look_up", {"name": KEY_SHAPE}),
        RawCall("look_up", CALL, id=KEY_SHAPE),
    ):
        usage = AiUsage()
        error = refused(raw(good, good, last), request=FEW, usage=usage)
        assert error.refusal is Refusal.CREDENTIAL
        assert usage.records[0].possible_keys and usage.tool_calls == 0
    # The start of it is in a call that would be used.
    split = [
        RawCall("look_up", {"name": part}) for part in (KEY_SHAPE[:15], KEY_SHAPE[15:])
    ]
    assert refused(raw(good, *split), request=FEW).refusal is Refusal.CREDENTIAL


def test_the_estimate_counts_everything_that_is_sent() -> None:
    base = ask(MODEL, QUESTION, text_part("a"), QUESTION)
    call = AssistantMessage((ToolCall("1", "look_up", CALL),), Opaque("fake", "r"))
    more = [
        replace(base, system="Answer briefly." + "x" * 100),
        replace(base, tools=(LOOKUP, replace(LOOKUP, name="again"))),
        ask(MODEL, UserMessage("x" * 200), text_part("a"), QUESTION),
        ask(MODEL, QUESTION, text_part("a" * 101), QUESTION),
        ask(MODEL, QUESTION, text_part("é" * 50 + "a"), QUESTION),
    ]
    assert all(
        estimate_input_tokens(item) >= estimate_input_tokens(base) + 50 for item in more
    )
    plain = ask(MODEL, *conversation(call))
    long = ToolResults((ToolResult("1", "look_up", "found" + "x" * 100),))
    signed = replace(call, opaque=Opaque("fake", "r" * 101))
    part = replace(call.calls[0], opaque=Opaque("fake", b"r" * 100))
    assert (
        estimate_input_tokens(ask(MODEL, *conversation(replace(call, parts=(part,)))))
        >= estimate_input_tokens(plain) + 50
    )
    assert (
        estimate_input_tokens(ask(MODEL, QUESTION, call, long))
        == estimate_input_tokens(ask(MODEL, *conversation(signed)))
        == estimate_input_tokens(plain) + 50
    )


def test_the_estimate_covers_versions_and_encoded_data() -> None:
    versions = ", ".join(f"{n}.{n % 7}.{n % 11}" for n in range(300))
    plain = estimate_input_tokens(ask(MODEL, UserMessage("")))
    # Every digit, dot and comma could be a token of its own.
    symbols = len(versions) - versions.count(" ")
    listed = estimate_input_tokens(ask(MODEL, UserMessage(versions)))
    assert listed - plain >= symbols
    # Three bytes travel as four base64 characters, here all of them slashes.
    signed = AssistantMessage((TextPart("a", Opaque("fake", b"\xff" * 300)),))
    bare = text_part("a")
    assert (
        estimate_input_tokens(ask(MODEL, QUESTION, signed, QUESTION))
        - estimate_input_tokens(ask(MODEL, QUESTION, bare, QUESTION))
        >= 400
    )


def test_every_item_adds_a_little_to_the_estimate() -> None:
    one = estimate_input_tokens(ask(MODEL, UserMessage("a")))
    two = estimate_input_tokens(ask(MODEL, UserMessage("a"), UserMessage("a")))
    assert two - one >= 16


@pytest.mark.parametrize(
    "build",
    [
        lambda: TextPart("a", cast(Opaque, b"x")),
        lambda: ToolCall("1", "look_up", CALL, opaque=cast(Opaque, "x")),
        lambda: AssistantMessage((TextPart("a"),), cast(Opaque, "x")),
        lambda: AssistantMessage((TextPart("a"), cast(TextPart, "b"))),
        lambda: ToolCall("1", "look_up", '{"name": 1e400}'),
        lambda: ToolCall("1", "look_up", REPEATED),
        lambda: ToolCall("1", "look_up", CALL, id_created=cast(bool, 1)),
        lambda: ToolResult("1", "look_up", "a", is_error=cast(bool, "false")),
        lambda: ToolResult("", "look_up", "a"),
        lambda: ToolResults(cast(tuple[ToolResult], [ToolResult("1", "a", "")])),
        lambda: ToolResults((cast(ToolResult, "a"),)),
    ],
)
def test_history_built_by_hand_is_checked(build: Callable[[], object]) -> None:
    with pytest.raises(ValueError, match="Expected"):
        build()


def test_the_estimate_is_above_the_recorded_live_counts() -> None:
    # The live probe of 11 December 2026 sent this question with one small tool.
    # Gemini counted 81 input tokens and Groq 145.
    tool = Tool(
        "get_package_info",
        "Look up a package by name and ecosystem.",
        (
            Parameter("name", "string", ""),
            Parameter("ecosystem", "string", ""),
        ),
    )
    text = "Call get_package_info for numpy on pypi, then summarize the tool result."
    request = Request(MODEL, "", (UserMessage(text),), 512, 30, (tool,))
    assert estimate_input_tokens(request) >= 145


def test_the_record_is_ready_for_a_report() -> None:
    usage = AiUsage()
    send(TWO_CALLS, usage=usage)
    refused(ProviderError(ErrorKind.RATE_LIMITED, retry_after=7.5), usage=usage)
    reserved = usage.records[0].reserved_tokens
    assert json.loads(json.dumps(usage.record())) == {
        "requests": 2,
        "tokens": 165 + reserved,
        "tokens_estimated": True,
        "tool_calls": 2,
        "limits": {"max_requests": 8, "max_tokens": 30000, "max_tool_calls": 10},
        "calls": [
            {
                "provider": "fake",
                "requested_model": "fake-model",
                "answered_model": "fake-model",
                "outcome": "accepted",
                "reserved_tokens": reserved,
                "counted_tokens": 165,
                "estimated": False,
                "input_tokens": 120,
                "output_tokens": 45,
                "reasoning_tokens": 15,
                "retry_after_seconds": None,
                "possible_keys": [],
            },
            {
                "provider": "fake",
                "requested_model": "fake-model",
                "answered_model": None,
                "outcome": "rate_limited",
                "reserved_tokens": reserved,
                "counted_tokens": reserved,
                "estimated": True,
                "input_tokens": None,
                "output_tokens": None,
                "reasoning_tokens": None,
                "retry_after_seconds": 7.5,
                "possible_keys": [],
            },
        ],
    }


# Errors


@pytest.mark.parametrize("kind", list(ErrorKind))
def test_an_error_keeps_its_kind_status_and_wait(kind: ErrorKind) -> None:
    usage = AiUsage()
    error = refused(ProviderError(kind, status=429, retry_after=86_400), usage=usage)
    assert (error.kind, error.status, error.retry_after) == (kind, 429, 86_400)
    assert usage.records[0].retry_after == 86_400
    assert usage.records[0].outcome == kind.value


def test_only_passing_problems_are_worth_one_retry() -> None:
    assert {
        "rate_limited",
        "timeout",
        "unavailable",
        "invalid_reply",
    } == RETRY_ONCE
    assert not ProviderError(ErrorKind.PAYMENT_REQUIRED).retry_once
    assert not ProviderError(ErrorKind.QUOTA_EXHAUSTED).retry_once


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, "invalid_request"),
        (401, "authentication"),
        (402, "payment_required"),
        (403, "authentication"),
        (404, "model_unavailable"),
        (408, "timeout"),
        (409, "invalid_request"),
        (413, "invalid_request"),
        (422, "invalid_request"),
        (424, "invalid_request"),
        (429, "rate_limited"),
        (498, "unavailable"),
        (499, "unknown"),
        (500, "unavailable"),
        (501, "invalid_request"),
        (502, "unavailable"),
        (503, "unavailable"),
        (504, "timeout"),
        (200, "unknown"),
        (302, "unknown"),
        (0, "unknown"),
        (600, "unknown"),
    ],
)
def test_statuses_map_to_kinds(status: int, kind: str) -> None:
    assert kind_for_status(status) == kind


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("2", 2),
        ("37s", 37),
        ("37.5s", 37.5),
        ("0", 0),
        ("86400", 86_400),
        ("-1", None),
        ("", None),
        ("s", None),
        ("nan", None),
        ("1e9", None),
        ("inf", None),
        ("2 ", None),
        ("2\n", None),
        ("٣", None),
        ("2m59.56s", None),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ("9" * 400, None),
        (None, None),
        (2, None),
    ],
)
def test_suggested_waits_are_read_strictly(text: object, seconds: float | None) -> None:
    assert parse_wait(text) == seconds


@pytest.mark.parametrize("value", [-1, math.nan, math.inf, 10**400, True, "7"])
def test_an_unusable_wait_is_dropped(value: float) -> None:
    error = ProviderError(ErrorKind.RATE_LIMITED, status=999, retry_after=value)
    assert (error.retry_after, error.status) == (None, None)


# Requests


CALLS = AssistantMessage(
    (ToolCall("1", "look_up", CALL), ToolCall("2", "look_up", CALL))
)
ONE = ToolResult("1", "look_up", "found")
TWO = ToolResult("2", "look_up", "found")


def test_all_results_follow_all_calls() -> None:
    assert ask(MODEL, QUESTION, CALLS, ToolResults((ONE, TWO)))
    assert ask(MODEL, QUESTION, CALLS, ToolResults((ONE, TWO)), QUESTION)


@pytest.mark.parametrize(
    "messages",
    [
        (QUESTION, CALLS),
        (QUESTION, CALLS, QUESTION),
        (QUESTION, CALLS, ToolResults((ONE,))),
        (QUESTION, CALLS, ToolResults((TWO, ONE))),
        (QUESTION, CALLS, ToolResults((ONE, TWO, TWO))),
        (QUESTION, CALLS, ToolResults((ONE,)), ToolResults((TWO,))),
        (QUESTION, CALLS, ToolResults((ONE, replace(TWO, name="other")))),
        (QUESTION, CALLS, ToolResults((ONE, TWO)), ToolResults((ONE, TWO))),
        (QUESTION, ToolResults((ONE,))),
        (QUESTION, ToolResults(())),
        (QUESTION, CALLS, ToolResults(())),
        (ToolResults((ONE,)),),
        (text_part("a"), QUESTION),
        (QUESTION, text_part("a")),
        (QUESTION, text_part("a"), text_part("b"), QUESTION),
        (QUESTION, "text"),
    ],
)
def test_a_broken_history_is_refused(messages: tuple[UserMessage, ...]) -> None:
    with pytest.raises(ValueError, match="Expected|tool|message"):
        ask(MODEL, *messages)


def test_an_empty_history_is_refused() -> None:
    with pytest.raises(ValueError, match="user message"):
        replace(ask(MODEL), messages=())


@pytest.mark.parametrize(
    "changes",
    [
        {"system": "\ud800"},
        {"system": None},
        {"system": "x" * (MAX_TEXT + 1)},
        {"max_output_tokens": 0},
        {"max_output_tokens": True},
        {"max_output_tokens": MAX_OUTPUT_TOKENS + 1},
        {"timeout_seconds": 0},
        {"timeout_seconds": -1},
        {"timeout_seconds": math.inf},
        {"timeout_seconds": math.nan},
        {"tools": [LOOKUP]},
        {"tools": (LOOKUP, LOOKUP)},
        {"tools": (), "tool_choice": "required"},
        {"tool_choice": "maybe"},
    ],
)
def test_a_wrong_request_is_refused(changes: dict[str, object]) -> None:
    arguments = {
        "model": MODEL,
        "system": "",
        "messages": (QUESTION,),
        "max_output_tokens": 10,
        "timeout_seconds": 1,
        "tools": (LOOKUP,),
        "tool_choice": "auto",
    } | changes
    with pytest.raises(ValueError):
        Request(**arguments)  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["", "1a", "a-b", "a b", "a" * 65, "é", "a\n"])
def test_tool_names_fit_both_providers(name: str) -> None:
    with pytest.raises(ValueError, match="short name"):
        Tool(name, "Description")
    with pytest.raises(ValueError, match="short name"):
        Parameter(name, "string", "Description")


def test_tool_definitions_are_checked() -> None:
    with pytest.raises(ValueError, match="choices"):
        Parameter("a", "integer", "", choices=("1",))
    with pytest.raises(ValueError, match="type"):
        Parameter("a", cast(ParameterType, "object"), "")
    with pytest.raises(ValueError, match="Duplicate"):
        Tool("a", "", (Parameter("x", "string", ""), Parameter("x", "string", "")))


@pytest.mark.parametrize("value", [0, -1, True, 1.5, math.nan])
def test_limits_must_be_positive_counts(value: int) -> None:
    for name in ("max_requests", "max_tokens", "max_tool_calls"):
        with pytest.raises(ValueError, match="positive"):
            replace(AiLimits(), **{name: value})


# Rules that must always hold


def test_random_replies_never_break_the_rules() -> None:
    """Whatever a provider returns, the job stays counted, typed and bounded."""
    rng = random.Random(19)
    odd: list[object] = [
        None, "", "alpha", b"alpha", 0, -1, True, 2.5, math.nan, math.inf, 10**30,
        "\ud800", KEY_SHAPE, SECRET, [], {}, {"name": "alpha"}, {"name": math.nan},
        {"name": "alpha", "limit": 3}, {None: 1}, CALL, "{", "[]", iter(()), object(),
        "look_up", nested(50),
    ]  # fmt: skip
    outcomes: set[str] = set()
    for _ in range(3000):
        parts = tuple(
            RawText(rng.choice(odd), rng.choice(odd))
            if rng.random() < 0.3
            else RawCall(
                rng.choice(["look_up", "look_up", rng.choice(odd)]),
                rng.choice([CALL, {"name": "alpha"}, rng.choice(odd)]),
                rng.choice([None, None, "id", rng.choice(odd)]),
                rng.choice([None, None, rng.choice(odd)]),
            )
            for _ in range(rng.randrange(4))
        )
        reply = RawReply(
            rng.choice([MODEL.name] * 5 + [rng.choice(odd)]),
            parts,
            rng.choice([Finish.COMPLETE] * 5 + list(Finish)),
            Usage(*(rng.choice([None, 5, 50, rng.choice(odd)]) for _ in range(4))),
            rng.choice([None, None, rng.choice(odd)]),
        )
        step = rng.choice([reply] * 9 + [ValueError(SECRET)])
        usage = AiUsage(AiLimits(max_requests=2, max_tokens=5000, max_tool_calls=2))
        for _ in range(3):
            before = (usage.requests, usage.tokens)
            try:
                message = send(step, usage=usage).message
            except LimitReached:
                outcomes.add("limit")
                assert usage.requests - before[0] <= 1
            except ProviderError as error:
                outcomes.add(error.kind)
                assert usage.requests == before[0] + 1
                assert error.__context__ is None
            else:
                outcomes.add("accepted")
                assert usage.requests == before[0] + 1
                assert len({call.id for call in message.calls}) == len(message.calls)
                for call in message.calls:
                    assert call.name == "look_up"
                    assert type(call.arguments["name"]) is str
                assert KEY_SHAPE not in str(message)
                assert ask(MODEL, *conversation(message)) if message.calls else True
            assert usage.requests <= 2
            assert usage.tokens >= before[1]
            assert KEY_SHAPE not in json.dumps(usage.record())
    assert {"accepted", "limit", "invalid_reply", "model_mismatch", "unknown"} <= (
        outcomes
    )


def test_the_contract_needs_no_provider_library() -> None:
    code = (
        "import sys, reproproof.ai_provider;"
        "print([name for name in ('google.genai', 'groq', 'httpx', 'dotenv')"
        " if name in sys.modules])"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"
