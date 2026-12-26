"""Tests for the OpenRouter adapter, with a fake service. No network.

The shapes follow the official docs of 26 December 2026. All keys and texts are made up.
"""

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from ai_wire import (
    DONE,
    GEMINI_KEY,
    GROQ_DONE,
    GROQ_KEY,
    REPEATED,
    Service,
    Step,
    answer,
    gemini_reply,
    groq_call,
    groq_error,
    groq_reply,
)
from provider_kit import (
    INPUT_TOKENS,
    OUTPUT_TOKENS,
    WAIT_SECONDS,
    Case,
    Scenario,
    Sent,
    SentCall,
    SentData,
    SentResult,
    SentText,
    ask,
    check_provider,
)
from test_ai_adapters import FakeConnection

from reproproof import ai_openrouter
from reproproof.ai_gemini import GeminiProvider
from reproproof.ai_gemini import request_body as gemini_body
from reproproof.ai_groq import FAILED, GroqProvider
from reproproof.ai_groq import request_body as groq_body
from reproproof.ai_http import Answer, Target, https_post
from reproproof.ai_keys import KeyFileError, load_keys, read_key_file
from reproproof.ai_openrouter import OpenRouterProvider
from reproproof.ai_openrouter import request_body as openrouter_body
from reproproof.ai_provider import (
    AiUsage,
    ApiKey,
    ErrorKind,
    Finish,
    KeyRing,
    ModelId,
    OwnKeyFound,
    ProviderError,
    RawReply,
    Request,
    RequestRecord,
    Usage,
    UserMessage,
    complete,
)
from reproproof.ai_settings import OPENROUTER, PROVIDERS

# The start is written apart, so that no search for keys finds this line.
OPENROUTER_KEY = "sk-" + "or-v1-" + "0a1b2c3d4e5f60718293a4b5c6d7e8f9" * 2
AnyAdapter = type[GeminiProvider | GroqProvider | OpenRouterProvider]
ALL_KEYS = KeyRing(
    {
        "gemini": ApiKey(GEMINI_KEY),
        "groq": ApiKey(GROQ_KEY),
        "openrouter": ApiKey(OPENROUTER_KEY),
    }
)
MODEL = OPENROUTER.model.name
DETAILS = [{"type": "reasoning.text", "text": "made-up plan", "index": 0}]
FREE: dict[str, object] = {
    "cost": 0,
    "is_byok": False,
    "cost_details": {"upstream_inference_cost": None},
}


def reply(
    message: dict[str, object] = GROQ_DONE,
    finish: str = "stop",
    model: str = MODEL,
    cost: dict[str, object] = FREE,
    **extra: object,
) -> dict[str, object]:
    value = groq_reply(message, finish, model)
    usage = value["usage"]
    assert isinstance(usage, dict)
    return value | {"provider": "Nvidia", "usage": usage | cost} | extra


SCRIPT: dict[Scenario, Step] = {
    Scenario.TEXT: answer(200, reply()),
    Scenario.TWO_CALLS: answer(
        200,
        reply(
            {
                "content": "Looking.",
                "reasoning": "made-up plan",
                "reasoning_details": DETAILS,
                "tool_calls": [
                    groq_call("c1", '{"name":"alpha","limit":2}'),
                    groq_call("c2", '{"name":"beta"}'),
                ],
            },
            "tool_calls",
        ),
    ),
    Scenario.BROKEN_ARGUMENTS: answer(
        200, reply({"tool_calls": [groq_call("c1", '{"name":')]}, "tool_calls")
    ),
    Scenario.REPEATED_ARGUMENT: answer(
        200, reply({"tool_calls": [groq_call("c1", REPEATED)]}, "tool_calls")
    ),
    Scenario.OTHER_MODEL: answer(200, reply(model=MODEL.replace(":", "-20261015:"))),
    Scenario.TRUNCATED: answer(200, reply(finish="length")),
    Scenario.RATE_LIMITED: groq_error(429, wait=True),
    Scenario.TIMEOUT: TimeoutError(),
    Scenario.SERVER_ERROR: groq_error(503),
    Scenario.BAD_KEY: groq_error(401),
    Scenario.PAYMENT_REQUIRED: groq_error(402),
    Scenario.DAILY_QUOTA: groq_error(
        429, wait=True, message="Rate limit exceeded: free-models-per-day"
    ),
    Scenario.REPORTED_BROKEN_CALL: answer(200, reply(finish="error")),
    Scenario.REFUSED: answer(200, reply({"content": "Sor"}, "content_filter")),
}
EXPECTED_DATA = json.dumps({"reasoning": "made-up plan", "reasoning_details": DETAILS})


def view(service: Service) -> Sent:
    body = json.loads(json.dumps(service.bodies[-1]))
    assert service.targets[-1] == Target(
        "openrouter.ai", "/api/v1/chat/completions", "Authorization", "Bearer "
    )
    first, *messages = body["messages"]
    assert first["role"] == "system"
    items: list[SentText | SentCall | SentData | SentResult] = []
    for message in messages:
        if message["role"] == "tool":
            content = message["content"]
            items.append(
                SentResult(
                    message["tool_call_id"],
                    message["name"],
                    content.removeprefix(FAILED),
                    content.startswith(FAILED),
                )
            )
            continue
        if message.get("content"):
            items.append(SentText(message["role"], message["content"]))
        for call in message.get("tool_calls", ()):
            found = call["function"]
            items.append(
                SentCall(call["id"], found["name"], json.loads(found["arguments"]))
            )
        kept = {
            n: message[n] for n in ("reasoning", "reasoning_details") if n in message
        }
        if kept:
            items.append(SentData(json.dumps(kept)))
    return Sent(
        body["model"],
        first["content"],
        body["max_tokens"],
        service.timeouts[-1],
        body["tool_choice"],
        [tuple(tool["function"].values()) for tool in body["tools"]],
        items,
    )


def make(scenario: Scenario) -> Case | None:
    if scenario is Scenario.EMPTY_PART:
        return None
    service = Service(SCRIPT[scenario], SCRIPT[Scenario.TEXT])
    data = (("message", EXPECTED_DATA),) if scenario is Scenario.TWO_CALLS else ()
    return Case(
        OpenRouterProvider(ALL_KEYS, service),
        OPENROUTER.model,
        sent=lambda: len(service.bodies),
        last=lambda: view(service),
        attached=data,
        given_ids=("c1", "c2"),
        needs_ids=True,
    )


def test_the_adapter_keeps_the_contract() -> None:
    check_provider(make)


def failure(step: Answer) -> tuple[ProviderError, RequestRecord]:
    usage, service = AiUsage(), Service(step)
    with pytest.raises(ProviderError) as caught:
        complete(OpenRouterProvider(ALL_KEYS, service), ask(OPENROUTER.model), usage)
    assert len(service.bodies) == 1
    return caught.value, usage.records[0]


def test_requests_without_tools_or_system_leave_them_out() -> None:
    """The same as for Gemini and Groq in test_ai_adapters.py."""
    asked = ask(OPENROUTER.model)
    bare = Request(asked.model, "", asked.messages, 100, 5, tool_choice="none")
    service = Service(answer(200, reply()))
    complete(OpenRouterProvider(ALL_KEYS, service), bare, AiUsage())
    text = json.dumps(service.bodies[0])
    assert "tool" not in text
    assert "system" not in text


def test_every_request_can_only_reach_the_free_model() -> None:
    service = Service(answer(200, reply()))
    complete(OpenRouterProvider(ALL_KEYS, service), ask(OPENROUTER.model), AiUsage())
    (body,) = service.bodies
    assert set(body) == {
        "model",
        "messages",
        "tools",
        "tool_choice",
        "max_tokens",
        "provider",
        "plugins",
    }
    assert body["model"] == "nvidia/nemotron-3.5-super-vl:free"
    assert body["provider"] == {
        "only": ["nvidia"],
        "allow_fallbacks": False,
        "require_parameters": True,
        "max_price": {"prompt": 0, "completion": 0, "request": 0},
    }
    assert body["plugins"] == [
        {"id": "web", "enabled": False},
        {"id": "context-compression", "enabled": False},
        {"id": "response-healing", "enabled": False},
    ]
    assert service.keys == [OPENROUTER_KEY]


def spoil(value: object) -> None:
    """Change everything that can be changed inside a body."""
    if isinstance(value, dict):
        for item in value.values():
            spoil(item)
        value["added"] = True
    elif isinstance(value, list):
        for item in value:
            spoil(item)
        value.append("added")


@pytest.mark.parametrize("build", [gemini_body, groq_body, openrouter_body])
def test_a_changed_preview_cannot_change_the_next_request(
    build: Callable[[Request], dict[str, object]],
) -> None:
    asked = ask(OPENROUTER.model)
    first = build(asked)
    before = json.dumps(first)
    spoil(first)
    assert json.dumps(first) != before
    assert json.dumps(build(asked)) == before


@pytest.mark.parametrize("company", ["Different provider", "", "nvidia-2", 5, []])
def test_only_nvidia_may_answer(company: object) -> None:
    for value in (reply(provider=company), reply(provider=company, error={"code": 5})):
        error, record = failure(answer(200, value))
        assert (error.kind, error.retry_once) == (ErrorKind.MODEL_MISMATCH, False)
        assert record.counted_tokens == INPUT_TOKENS + OUTPUT_TOKENS
    details = {"code": 502, "metadata": {"provider_name": company}}
    for status in (502, 200):
        error, _ = failure(answer(status, {"error": details}))
        assert (error.kind, error.retry_once) == (ErrorKind.MODEL_MISMATCH, False)


def test_nothing_hides_a_demand_for_payment() -> None:
    other = {"metadata": {"provider_name": "Other"}}
    asks: dict[str, object] = {"code": 402, **other}
    first: dict[str, object] = {"error": {"code": 402}}
    values: list[tuple[int, object]] = [
        (402, {"error": asks}),
        (402, {"provider": "Other", "error": {"code": 502}}),
        (502, {"error": asks}),
        (200, {"error": asks}),
        (200, reply(choices=[], error=asks)),
        (200, reply(choices=[], provider="Other") | first),
        (200, reply(provider="Other", cost={"cost": 1})),
        (200, reply(cost={}, choices=[{"usage": {"cost": 1}}])),
        (200, reply() | {"cost": 1}),
    ]
    for code in (401, 404, 502):
        last = {"error": {"code": code}}
        values.append((200, reply(choices=[last]) | first))
        values.append((200, reply(choices=[first]) | last))
    for status, value in values:
        error, _ = failure(answer(status, value))
        assert (error.kind, error.retry_once) == (ErrorKind.PAYMENT_REQUIRED, False)


@pytest.mark.parametrize(
    "name",
    [
        "code",
        "status",
        "status_code",
        "statusCode",
        "http_status",
        "HTTP-Code",
        "error_code",
    ],
)
@pytest.mark.parametrize("code", [402, "402", " 402"])
def test_a_demand_for_payment_is_found_at_any_depth(name: str, code: object) -> None:
    details = {"code": 502, "metadata": {"upstream": [{"error": {name: code}}]}}
    for status in (502, 429, 200):
        error, _ = failure(answer(status, {"error": details}))
        assert (error.kind, error.retry_once) == (ErrorKind.PAYMENT_REQUIRED, False)
    error, _ = failure(answer(502, {name: code}))
    assert error.kind is ErrorKind.PAYMENT_REQUIRED


@pytest.mark.parametrize(
    ("inside", "kind"),
    [
        ({"error": {"code": 402}}, ErrorKind.PAYMENT_REQUIRED),
        ({"usage": {"cost": 1}}, ErrorKind.PAYMENT_REQUIRED),
        ([{"total_cost": 1}], ErrorKind.PAYMENT_REQUIRED),
        ({"isByok": True}, ErrorKind.PAYMENT_REQUIRED),
        ({"providerName": "Other"}, ErrorKind.MODEL_MISMATCH),
        ({"status": 404}, ErrorKind.MODEL_UNAVAILABLE),
        ({"status": 500, "cost": 0}, ErrorKind.UNAVAILABLE),
        ("{not JSON", ErrorKind.UNAVAILABLE),
    ],
)
def test_an_error_kept_as_json_text_is_read(inside: object, kind: ErrorKind) -> None:
    text = inside if isinstance(inside, str) else " " + json.dumps(inside)
    for raw in (text, json.dumps([text])):
        for details in ({"metadata": {"raw": raw}}, {"message": raw}):
            value = {"error": {"code": 502, **details}}
            for status in (502, 200):
                assert failure(answer(status, value))[0].kind is kind


@pytest.mark.parametrize(
    "extra",
    [
        {"errors": [{"code": 402}]},
        {"code": 402},
        {"metadata": {"error": {"code": 402}}},
        {"choices": [{"message": GROQ_DONE | {"error": {"code": 402}}}]},
    ],
)
def test_an_error_in_an_unusual_place_is_found(extra: dict[str, object]) -> None:
    error, _ = failure(answer(200, reply(choices=[]) | extra))
    assert (error.kind, error.retry_once) == (ErrorKind.PAYMENT_REQUIRED, False)


@pytest.mark.parametrize(
    "extra", [{"error": None}, {"errors": []}, {"errors": None}, {"status": "done"}]
)
def test_an_empty_error_is_no_error(extra: dict[str, object]) -> None:
    service = Service(answer(200, reply() | extra))
    provider = OpenRouterProvider(ALL_KEYS, service)
    found = complete(provider, ask(OPENROUTER.model), AiUsage())
    assert found.message.text == "Done."


SERIOUS: list[tuple[dict[str, object], ErrorKind]] = [
    ({"code": 402}, ErrorKind.PAYMENT_REQUIRED),
    ({"provider": "Other"}, ErrorKind.MODEL_MISMATCH),
    ({"code": 404}, ErrorKind.MODEL_UNAVAILABLE),
    ({"code": 401}, ErrorKind.AUTHENTICATION),
    ({"code": 429, "message": "limit per day"}, ErrorKind.QUOTA_EXHAUSTED),
    ({"code": 400}, ErrorKind.INVALID_REQUEST),
    ({"code": 499}, ErrorKind.UNKNOWN),
    ({"code": 502}, ErrorKind.UNAVAILABLE),
]


@pytest.mark.parametrize("first", range(len(SERIOUS)))
@pytest.mark.parametrize("second", range(len(SERIOUS)))
def test_the_most_serious_error_is_reported(first: int, second: int) -> None:
    one, two = SERIOUS[first][0], SERIOUS[second][0]
    kind = SERIOUS[min(first, second)][1]
    for value in (
        reply(error=one, choices=[{"error": two}]),
        reply(error=one | {"metadata": {"upstream": {"error": two}}}, choices=[]),
        {"error": one, "choices": [{"error": two}]},
    ):
        assert failure(answer(200, value))[0].kind is kind
        assert failure(answer(502, value))[0].kind is kind


@pytest.mark.parametrize("body", ["<html>", [], 5, {"error": "x"}, {}])
def test_an_unreadable_error_keeps_the_type_of_its_status(body: object) -> None:
    for status, kind in (
        (402, ErrorKind.PAYMENT_REQUIRED),
        (404, ErrorKind.MODEL_UNAVAILABLE),
        (502, ErrorKind.UNAVAILABLE),
    ):
        error, record = failure(answer(status, body))
        assert (error.kind, error.status) == (kind, status)
        assert record.estimated
    odd = Answer(402, {}, b"<html>")
    assert failure(odd)[0].kind is ErrorKind.PAYMENT_REQUIRED


def test_the_words_of_the_model_are_not_an_error() -> None:
    words = {"type": "x", "cost": 5, "provider": "Other", "error": {"code": 402}}
    text = json.dumps(words)
    message: dict[str, object] = {
        "content": text,
        "reasoning": text,
        "reasoning_details": [words],
    }
    service = Service(answer(200, reply(message)))
    provider = OpenRouterProvider(ALL_KEYS, service)
    found = complete(provider, ask(OPENROUTER.model), AiUsage())
    assert found.message.text == text


@pytest.mark.parametrize(
    ("attached", "kind", "counted"),
    [
        (RawReply(MODEL, (), Finish.COMPLETE, Usage(9, 1)), ErrorKind.UNKNOWN, 10),
        (
            RawReply(OPENROUTER_KEY, (), Finish.COMPLETE, Usage(9, 1)),
            ErrorKind.OWN_KEY,
            None,
        ),
        ("a private text", ErrorKind.UNKNOWN, None),
    ],
)
def test_a_reply_attached_to_an_error_is_only_counted(
    monkeypatch: pytest.MonkeyPatch,
    attached: RawReply,
    kind: ErrorKind,
    counted: int | None,
) -> None:
    def send(request: Request) -> RawReply:
        raise ProviderError(ErrorKind.UNKNOWN, reply=attached)

    provider, usage = OpenRouterProvider(ALL_KEYS, Service()), AiUsage()
    monkeypatch.setattr(provider, "send", send)
    with pytest.raises(ProviderError) as caught:
        complete(provider, ask(OPENROUTER.model), usage)
    assert (caught.value.kind, caught.value.reply) == (kind, None)
    (record,) = usage.records
    assert record.counted_tokens == (counted or record.reserved_tokens)
    assert OPENROUTER_KEY not in f"{record}"


def test_numbers_that_are_no_status_are_ignored() -> None:
    for code in (0, 5, 200, 399, 600, 1402, -402, 402.0, True, "0402", None):
        value = {"error": {"code": 502, "metadata": {"code": code}}}
        assert failure(answer(502, value))[0].kind is ErrorKind.UNAVAILABLE


def test_an_error_after_another_model_is_never_tried_again() -> None:
    for status in (200, 502):
        value = {"model": "other/model", "error": {"code": 502}}
        error, record = failure(answer(status, value))
        assert (error.kind, error.retry_once) == (ErrorKind.MODEL_MISMATCH, False)
        assert record.answered == "other/model"


@pytest.mark.parametrize("status", [502, 429, 402, 200])
def test_tokens_reported_with_an_error_are_counted(status: int) -> None:
    usage = {"prompt_tokens": 120, "completion_tokens": 0, "cost": 0.02}
    details = {"code": status if status != 200 else 502}
    for value in (
        {"error": details, "usage": usage},
        {"error": details | {"metadata": {"usage": usage}}},
        {
            "error": details
            | {"metadata": {"usage": usage, "tries": [{"usage": usage}]}}
        },
    ):
        error, record = failure(answer(status, value))
        assert error.kind is ErrorKind.PAYMENT_REQUIRED
        assert (record.counted_tokens, record.estimated) == (120, False)
        assert (record.input_tokens, record.output_tokens) == (120, 0)
        # Only `complete` needs the numbers, so its error does not hold them.
        assert error.reply is None
    free = usage | {"cost": 0}
    other = free | {"prompt_tokens": 5}
    for unusable in (
        {"error": details},
        {"error": details | {"a": {"usage": free}, "b": {"usage": other}}},
        {"error": details, "usage": {"prompt_tokens": 120}},
        {"error": details, "usage": {"prompt_tokens": 0, "completion_tokens": 0}},
    ):
        _, record = failure(answer(status, unusable))
        assert (record.counted_tokens, record.estimated) == (
            record.reserved_tokens,
            True,
        )


def test_another_company_is_found_in_every_error() -> None:
    top: dict[str, object] = {"provider": "Other", "error": {"code": 502}}
    named: dict[str, object] = {"metadata": {"provider_name": "Other"}}
    for status, value in (
        (502, top),
        (429, top),
        (200, top),
        (502, {"error": {"code": 502, "provider": "Other"}}),
        (502, {"error": {"code": 502, "metadata": {"tries": [{"provider": "Other"}]}}}),
        (200, reply(error=named)),
        (200, reply(choices=[{"error": named}])),
        (200, reply(choices=[{"provider": "Other"}])),
        (200, reply(error={"code": 404, **named})),
        (200, {"choices": [], "error": {"code": 429, **named}}),
    ):
        error, _ = failure(answer(status, value))
        assert (error.kind, error.retry_once) == (ErrorKind.MODEL_MISMATCH, False)


@pytest.mark.parametrize("company", ["Nvidia", "NVIDIA", "nvidia", None])
def test_the_name_of_nvidia_is_accepted(company: str | None) -> None:
    service = Service(answer(200, reply(provider=company)))
    provider = OpenRouterProvider(ALL_KEYS, service)
    found = complete(provider, ask(OPENROUTER.model), AiUsage())
    assert found.message.text == "Done."
    details = {"code": 502, "metadata": {"provider_name": company}}
    error, _ = failure(answer(502, {"error": details}))
    assert error.kind is ErrorKind.UNAVAILABLE


@pytest.mark.parametrize(
    ("details", "kind"),
    [
        ({"code": 402}, ErrorKind.PAYMENT_REQUIRED),
        ({"code": "402"}, ErrorKind.PAYMENT_REQUIRED),
        ({"code": 404}, ErrorKind.MODEL_UNAVAILABLE),
        (
            {"code": 400, "message": "x is not a valid model ID"},
            ErrorKind.MODEL_UNAVAILABLE,
        ),
        ({"code": 401}, ErrorKind.AUTHENTICATION),
        ({"code": 403}, ErrorKind.AUTHENTICATION),
        ({"code": 400}, ErrorKind.INVALID_REQUEST),
        ({"code": 429, "message": "free-models-per-day"}, ErrorKind.QUOTA_EXHAUSTED),
        ({"code": 499}, ErrorKind.UNKNOWN),
    ],
)
def test_a_lasting_error_with_usage_is_never_tried_again(
    details: dict[str, object], kind: ErrorKind
) -> None:
    inside = reply()
    choices = inside["choices"]
    assert isinstance(choices, list)
    choices[0]["error"] = details
    for value in (
        reply(choices=[], error=details),
        reply(error=details),
        inside,
    ):
        error, record = failure(answer(200, value))
        assert (error.kind, error.retry_once) == (kind, False)
        # A failure often names no model.
        error, _ = failure(answer(200, value | {"model": None}))
        assert (error.kind, error.retry_once) == (kind, False)
        # The numbers of the reply still count.
        assert record.counted_tokens == INPUT_TOKENS + OUTPUT_TOKENS


@pytest.mark.parametrize(
    "details",
    [
        {"metadata": {"usage": {"cost": 0.02}}},
        {"metadata": {"usage": "free"}},
        {"metadata": {"attempts": [{"cost": 0.02}]}},
        {"metadata": {"is_byok": True}},
        {"usage": {"cost_details": {"upstream_inference_cost": 1}}},
        {"cost": 0.02},
        {"cost": []},
        {"metadata": {"upstream_inference_cost": 0.02}},
        {"metadata": {"upstream": {"error": {"total_cost": "0.02"}}}},
        {"metadata": {"cost_details": {"input": [0, 0.02]}}},
    ],
)
def test_a_cost_anywhere_in_an_error_is_found(details: dict[str, object]) -> None:
    error_502 = {"code": 502, "message": "x"} | details
    inside = reply()
    choices = inside["choices"]
    assert isinstance(choices, list)
    choices[0]["error"] = error_502
    for step in (
        answer(502, {"error": error_502}),
        answer(200, {"error": error_502}),
        answer(200, reply(choices=[], error=error_502)),
        answer(200, inside),
        answer(502, {"error": error_502 | {"metadata": details}}),
    ):
        error, _ = failure(step)
        assert (error.kind, error.retry_once) == (ErrorKind.PAYMENT_REQUIRED, False)
    free = {"code": 502, "metadata": {"is_byok": False, "usage": FREE}}
    assert failure(answer(502, {"error": free}))[0].kind is ErrorKind.UNAVAILABLE


@pytest.mark.parametrize(
    "name",
    [
        "nvidia/nemotron-3.5-super-vl",
        "nvidia/nemotron-3.5-super-vl-20261015:free",
        "nvidia/nemotron-3.5-lightning:free",
        "openrouter/free",
    ],
)
def test_no_other_model_can_ask_or_answer(name: str) -> None:
    model = ModelId("openrouter", name)
    service = Service(answer(200, reply()))
    provider = OpenRouterProvider(ALL_KEYS, service)
    with pytest.raises(ValueError, match="not on the list"):
        complete(provider, ask(model), AiUsage())
    with pytest.raises(ValueError, match="another model"):
        provider.send(ask(model))
    assert service.bodies == []
    error, record = failure(answer(200, reply(model=name)))
    assert error.kind is ErrorKind.MODEL_MISMATCH
    assert not error.retry_once
    assert record.answered == name


@pytest.mark.parametrize(
    "cost",
    [
        {"cost": 0.000001},
        {"cost": 1},
        {"cost": -1},
        {"cost": "0"},
        {"cost": "{}"},
        {"cost": " [0]"},
        {"cost_details": {"upstream_inference_cost": "[]"}},
        {"cost": False},
        {"is_byok": True},
        {"is_byok": 0},
        {"cost_details": {"upstream_inference_cost": 0.1}},
        {"cost_details": {"upstream_inference_prompt_cost": 0.1}},
        {"cost_details": 5},
    ],
)
def test_a_reply_with_a_cost_is_refused(cost: dict[str, object]) -> None:
    for model, finish in ((MODEL, "stop"), ("other/model", "error")):
        error, record = failure(
            answer(200, reply(cost=cost, model=model, finish=finish))
        )
        assert error.kind is ErrorKind.PAYMENT_REQUIRED
        assert not error.retry_once
        assert record.counted_tokens == INPUT_TOKENS + OUTPUT_TOKENS
    # Also when there is no answer at all.
    broken = reply(cost=cost, choices=[], error={"code": 503})
    assert failure(answer(200, broken))[0].kind is ErrorKind.PAYMENT_REQUIRED


@pytest.mark.parametrize(
    "cost",
    [{}, FREE, {"cost": 0.0}, {"cost": None, "is_byok": None, "cost_details": None}],
)
def test_a_reply_without_a_cost_is_accepted(cost: dict[str, object]) -> None:
    service = Service(answer(200, reply(cost=cost)))
    found = complete(
        OpenRouterProvider(ALL_KEYS, service), ask(OPENROUTER.model), AiUsage()
    )
    assert found.message.text == "Done."


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ({"error": {"code": 429, "message": "x"}}, ErrorKind.RATE_LIMITED),
        ({"error": {"code": 502, "message": "x"}}, ErrorKind.UNAVAILABLE),
        ({"error": {"code": 402}, "choices": []}, ErrorKind.PAYMENT_REQUIRED),
        ({"error": {"code": 404}}, ErrorKind.MODEL_UNAVAILABLE),
        ({"error": {"code": "502"}}, ErrorKind.UNAVAILABLE),
        ({"error": {"code": "soon"}}, ErrorKind.INVALID_REPLY),
        ({"error": "x"}, ErrorKind.INVALID_REPLY),
        (reply(error="x"), ErrorKind.INVALID_REPLY),
        ({}, ErrorKind.MODEL_MISMATCH),
        (reply(error={"code": 502}), ErrorKind.UNAVAILABLE),
        (reply(choices=[]), ErrorKind.INVALID_REPLY),
        (reply(choices=None), ErrorKind.INVALID_REPLY),
        (reply(choices=[], error={"code": 503}), ErrorKind.UNAVAILABLE),
        (reply(choices=[1]), ErrorKind.INVALID_REPLY),
        (reply(finish="new"), ErrorKind.INVALID_REPLY),
        (reply(GROQ_DONE | {"reasoning": 5}), ErrorKind.INVALID_REPLY),
        (reply(GROQ_DONE | {"reasoning_details": "x"}), ErrorKind.INVALID_REPLY),
        ([], ErrorKind.INVALID_REPLY),
        ("<html>", ErrorKind.INVALID_REPLY),
    ],
)
def test_odd_replies_are_refused(value: object, kind: ErrorKind) -> None:
    error, record = failure(answer(200, value))
    assert error.kind is kind
    reported = isinstance(value, dict) and "usage" in value
    assert record.estimated is not reported
    if reported:
        assert record.counted_tokens == INPUT_TOKENS + OUTPUT_TOKENS
        assert record.answered == MODEL


@pytest.mark.parametrize("usage", [[{"cost": 1}], [], "free", 0, False])
def test_usage_that_cannot_be_read_counts_as_a_cost(usage: object) -> None:
    value = reply() | {"usage": usage}
    assert failure(answer(200, value))[0].kind is ErrorKind.PAYMENT_REQUIRED


def test_an_error_with_a_cost_is_never_tried_again() -> None:
    for status in (429, 502):
        value = {"error": {"code": status, "message": "x"}, "usage": {"cost": 1}}
        error, _ = failure(answer(status, value))
        assert (error.kind, error.retry_once) == (ErrorKind.PAYMENT_REQUIRED, False)
        value["usage"] = {"cost": 0}
        assert failure(answer(status, value))[0].kind is not ErrorKind.PAYMENT_REQUIRED


def test_an_unknown_model_name_is_a_missing_model() -> None:
    message = f"{MODEL} is not a valid model ID"
    unknown = {"error": {"code": 400, "message": message}}
    for status in (400, 200):
        error, _ = failure(answer(status, unknown))
        assert (error.kind, error.retry_once) == (ErrorKind.MODEL_UNAVAILABLE, False)
    assert failure(groq_error(400))[0].kind is ErrorKind.INVALID_REQUEST


def test_an_error_inside_the_answer_is_refused() -> None:
    value = reply()
    choices = value["choices"]
    assert isinstance(choices, list)
    choices[0]["error"] = {"code": 502, "message": "x"}
    assert failure(answer(200, value))[0].kind is ErrorKind.UNAVAILABLE


def test_a_withdrawn_model_is_reported_and_not_replaced() -> None:
    error, record = failure(groq_error(404, code=404))
    assert (error.kind, error.retry_once) == (ErrorKind.MODEL_UNAVAILABLE, False)
    assert record.outcome == "model_unavailable"


@pytest.mark.parametrize(
    ("headers", "message", "kind", "wait"),
    [
        ({"x-ratelimit-reset": "1000030000"}, "x", ErrorKind.RATE_LIMITED, 30.0),
        ({"x-ratelimit-reset": "1007200000"}, "x", ErrorKind.QUOTA_EXHAUSTED, 7_200.0),
        ({"x-ratelimit-reset": "999990000"}, "x", ErrorKind.RATE_LIMITED, 0.0),
        ({"x-ratelimit-reset": "soon"}, "x", ErrorKind.RATE_LIMITED, None),
        ({}, "free-models-per-day", ErrorKind.QUOTA_EXHAUSTED, None),
        (
            {
                "retry-after": "Sun, 27 Dec 2026 00:00:00 GMT",
                "x-ratelimit-reset": "1007200000",
            },
            "x",
            ErrorKind.QUOTA_EXHAUSTED,
            7_200.0,
        ),
        ({}, "free-models-per-min", ErrorKind.RATE_LIMITED, None),
        (
            {"retry-after": "7.5", "x-ratelimit-reset": "1007200000"},
            "x",
            ErrorKind.RATE_LIMITED,
            WAIT_SECONDS,
        ),
    ],
)
def test_the_reset_time_tells_a_minute_from_a_day(
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
    message: str,
    kind: ErrorKind,
    wait: float | None,
) -> None:
    monkeypatch.setattr(ai_openrouter, "time", lambda: 1_000_000.0)
    error, _ = failure(answer(429, {"error": {"message": message}}, headers))
    assert (error.kind, error.retry_after) == (kind, wait)


def test_the_reset_time_is_kept_and_account_names_are_not() -> None:
    connection = FakeConnection(
        status=429,
        body=b"{}",
        headers={
            "X-RateLimit-Limit": "50",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "1798329600000",
            "X-Account": "made-up",
        },
    )
    target = Target("openrouter.ai", "/x", "Authorization", "Bearer ")
    key = ApiKey(OPENROUTER_KEY)
    found = https_post(target, key, b"{}", 5, connect=connection.open)
    assert found.headers == {
        "x-ratelimit-limit": "50",
        "x-ratelimit-remaining": "0",
        "x-ratelimit-reset": "1798329600000",
    }


def test_a_large_request_is_not_stopped_by_a_limit_of_a_minute() -> None:
    """OpenRouter names no such limit. Groq would refuse this one."""
    service = Service(answer(200, reply()))
    large = ask(OPENROUTER.model, UserMessage("a " * 7_600))
    complete(OpenRouterProvider(ALL_KEYS, service), large, AiUsage())
    assert len(service.bodies) == 1


def test_no_loaded_key_is_sent_or_kept() -> None:
    for key in (GEMINI_KEY, GROQ_KEY, OPENROUTER_KEY):
        service = Service(answer(200, reply()))
        provider = OpenRouterProvider(ALL_KEYS, service)
        with pytest.raises(OwnKeyFound):
            complete(
                provider, ask(OPENROUTER.model, UserMessage(f"x {key}")), AiUsage()
            )
        assert service.bodies == []
        details = [{"type": "reasoning.text", "text": key}]
        error, record = failure(
            answer(200, reply(GROQ_DONE | {"reasoning_details": details}))
        )
        assert error.kind is ErrorKind.OWN_KEY
        assert key not in f"{error} {record}"


# The key file

THREE = {
    "GOOGLE_API_KEY": GEMINI_KEY,
    "GROQ_API_KEY": GROQ_KEY,
    "OPENROUTER_API_KEY": OPENROUTER_KEY,
}


def load(folder: Path, values: dict[str, str]) -> KeyRing:
    path = folder / "keys.txt"
    path.write_text("".join(f"{name}={value}\n" for name, value in values.items()))
    return load_keys(path, PROVIDERS)


def test_all_three_keys_are_loaded(tmp_path: Path) -> None:
    keys = load(tmp_path, THREE)
    found = [keys.key(name).reveal() for name in ("gemini", "groq", "openrouter")]
    assert found == list(THREE.values())


TWO = {name: key for name, key in THREE.items() if key != OPENROUTER_KEY}


def test_gemini_and_groq_work_without_an_openrouter_key(tmp_path: Path) -> None:
    path = tmp_path / "keys.txt"
    path.write_text("".join(f"{name}={value}\n" for name, value in TWO.items()))
    keys = load_keys(path)
    assert keys.providers == ("gemini", "groq")
    steps: dict[str, tuple[AnyAdapter, dict[str, object]]] = {
        "gemini": (GeminiProvider, gemini_reply(DONE)),
        "groq": (GroqProvider, groq_reply(GROQ_DONE)),
    }
    for name, (adapter, value) in steps.items():
        provider = adapter(keys, Service(answer(200, value)))
        found = complete(provider, ask(PROVIDERS[name].model), AiUsage())
        assert found.message.text == "Done."
    with pytest.raises(ValueError, match="No key is loaded"):
        OpenRouterProvider(keys, Service())
    with pytest.raises(KeyFileError, match="OPENROUTER_API_KEY is missing"):
        load_keys(path, ["openrouter"])


@pytest.mark.parametrize("name", TWO)
def test_the_two_first_keys_are_always_needed(tmp_path: Path, name: str) -> None:
    path = tmp_path / "keys.txt"
    path.write_text("".join(f"{n}={v}\n" for n, v in THREE.items() if n != name))
    for needed in ((), ("openrouter",)):
        with pytest.raises(KeyFileError, match=f"{name} is missing"):
            load_keys(path, needed)


def test_a_present_openrouter_key_is_found_in_every_request(tmp_path: Path) -> None:
    path = tmp_path / "keys.txt"
    path.write_text("".join(f"{name}={value}\n" for name, value in THREE.items()))
    # Nobody asked for OpenRouter here.
    keys = load_keys(path)
    sent: list[object] = []

    def send(*parts: object) -> Answer:
        sent.append(parts)
        return answer(200, {})

    adapters: list[AnyAdapter] = [GeminiProvider, GroqProvider, OpenRouterProvider]
    for adapter, settings in zip(adapters, PROVIDERS.values(), strict=True):
        provider, model = adapter(keys, send), settings.model
        asked = ask(model, UserMessage(f"x{OPENROUTER_KEY}x"))
        with pytest.raises(OwnKeyFound):
            complete(provider, asked, AiUsage())
        with pytest.raises(ProviderError) as caught:
            provider.send(asked)
        assert caught.value.kind is ErrorKind.OWN_KEY
    assert sent == []


@pytest.mark.parametrize("value", ["", "''", "short", "a" * 73, "sk-" + "or-v1-"])
def test_a_present_but_bad_openrouter_key_stops(tmp_path: Path, value: str) -> None:
    path = tmp_path / "keys.txt"
    text = "".join(f"{n}={v}\n" for n, v in TWO.items())
    path.write_text(text + f"OPENROUTER_API_KEY={value}\n")
    with pytest.raises(KeyFileError) as caught:
        load_keys(path)
    assert str(caught.value) == "OPENROUTER_API_KEY is empty, too short or not a key"


@pytest.mark.parametrize(
    "line",
    [
        f"OPENROUTER_API_KEY {OPENROUTER_KEY}",
        f"OPENROUTER_API_KEY: {OPENROUTER_KEY}",
        "OPENROUTER_API_KEY",
        f"openrouter_api_key={OPENROUTER_KEY}",
        f"OPEN_ROUTER_API_KEY={OPENROUTER_KEY}",
        f"OPENROUTER_KEY={OPENROUTER_KEY}",
        f"OPENROUTR_API_KEY={OPENROUTER_KEY}",
        f"set OPENROUTER_API_KEY={OPENROUTER_KEY}",
        "OPENROTUER_API_KEY=",
    ],
)
def test_a_misspelled_line_stops(tmp_path: Path, line: str) -> None:
    path = tmp_path / "keys.txt"
    path.write_text("".join(f"{n}={v}\n" for n, v in TWO.items()) + f"\n{line}\n")
    with pytest.raises(KeyFileError) as caught:
        load_keys(path)
    assert str(caught.value) == (
        "Line 4 of the key file is not read. Write OPENROUTER_API_KEY=... if it "
        "holds that key, or remove the line"
    )


def test_a_key_under_another_name_stops_and_is_not_shown(tmp_path: Path) -> None:
    path = tmp_path / "keys.txt"
    for key in (OPENROUTER_KEY, GROQ_KEY, GEMINI_KEY):
        path.write_text("".join(f"{n}={v}\n" for n, v in TWO.items()) + f"MINE={key}\n")
        with pytest.raises(KeyFileError) as caught:
            load_keys(path)
        assert str(caught.value) == (
            "Line 3 of the key file is not read. "
            "It holds a provider key under another name"
        )


@pytest.mark.parametrize("key", [GEMINI_KEY, GROQ_KEY, OPENROUTER_KEY])
@pytest.mark.parametrize("start", ["# OPENROUTER_API_KEY=", "#", "  # old: ", None])
def test_a_key_in_a_comment_stops_and_is_not_shown(
    tmp_path: Path, start: str | None, key: str
) -> None:
    lines = [f"{name}={value}" for name, value in TWO.items()]
    if start is None:
        # After a value. A comment with the same key changes nothing.
        lines[0] += f" # {key[:-1]}x"
    else:
        lines.insert(0, start + key)
    path = tmp_path / "keys.txt"
    path.write_text("\n".join(lines))
    with pytest.raises(KeyFileError) as caught:
        load_keys(path)
    assert str(caught.value) == (
        "Line 1 of the key file has a key in a comment. "
        "Remove it, because it is not searched for"
    )


@pytest.mark.parametrize("name", THREE)
@pytest.mark.parametrize("between", ["#", ",", ";", ":", "|", "", "_", "=", "&", "\t#"])
@pytest.mark.parametrize("quote", ["", '"'])
def test_two_keys_on_one_line_never_become_one(
    tmp_path: Path, name: str, between: str, quote: str
) -> None:
    for other, value in THREE.items():
        if other == name:
            continue
        joined = f"{quote}{THREE[name]}{between}{value}{quote}"
        with pytest.raises(KeyFileError) as caught:
            load(tmp_path, THREE | {name: joined})
        assert str(caught.value) == f"{name} is empty, too short or not a key"


@pytest.mark.parametrize("name", ["GROQ_API_KEY", "OPENROUTER_API_KEY"])
@pytest.mark.parametrize("between", ["", *"#,;:|& =./+~-_"])
def test_a_second_key_in_an_unknown_form_is_refused(
    tmp_path: Path, name: str, between: str
) -> None:
    unknown = "AQ." + "Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0"
    with pytest.raises(KeyFileError, match=f"{name} is empty, too short or not"):
        load(tmp_path, THREE | {name: f"{THREE[name]}{between}{unknown}"})


NEWER = "AQ." + "Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0"


@pytest.mark.parametrize("between", ["", *"#,;:|& =./+~-_"])
@pytest.mark.parametrize("quote", ["", '"'])
@pytest.mark.parametrize("first", [GEMINI_KEY, NEWER])
@pytest.mark.parametrize("second", [GEMINI_KEY, NEWER])
def test_the_google_line_takes_no_second_google_key(
    tmp_path: Path, first: str, second: str, between: str, quote: str
) -> None:
    joined = f"{quote}{first}{between}{second}{quote}"
    with pytest.raises(KeyFileError) as caught:
        load(tmp_path, THREE | {"GOOGLE_API_KEY": joined})
    assert str(caught.value) == "GOOGLE_API_KEY is empty, too short or not a key"


@pytest.mark.parametrize("between", [*"#,;:|& "])
def test_a_newer_google_key_takes_nothing_after_a_separator(
    tmp_path: Path, between: str
) -> None:
    joined = f"{NEWER}{between}Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0"
    with pytest.raises(KeyFileError, match="GOOGLE_API_KEY is empty, too short or"):
        load(tmp_path, THREE | {"GOOGLE_API_KEY": joined})


@pytest.mark.parametrize("between", [*"=./+~"])
def test_an_older_google_key_has_only_plain_signs(tmp_path: Path, between: str) -> None:
    joined = f"{GEMINI_KEY}{between}Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0"
    with pytest.raises(KeyFileError, match="GOOGLE_API_KEY is empty, too short or"):
        load(tmp_path, THREE | {"GOOGLE_API_KEY": joined})


def test_a_newer_google_key_is_accepted(tmp_path: Path) -> None:
    newer = "AQ." + "Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0"
    keys = load(tmp_path, THREE | {"GOOGLE_API_KEY": newer})
    assert keys.key("gemini").reveal() == newer
    # On another line it is the key of another provider.
    with pytest.raises(KeyFileError, match="GROQ_API_KEY holds the key of another"):
        load(tmp_path, THREE | {"GROQ_API_KEY": newer})


def test_other_lines_are_counted_and_comments_are_not(tmp_path: Path) -> None:
    path = tmp_path / "keys.txt"
    text = "# OPENROUTER_API_KEY=later\n\nGEMINI_MODEL=x\nGROQ_MODEL=y\nnonsense\n"
    path.write_text(text + "".join(f"{n}={v}\n" for n, v in TWO.items()))
    file = read_key_file(path)
    assert file.unread == (3, 4, 5)
    assert file.keys.providers == ("gemini", "groq")
    assert "GEMINI_MODEL" not in repr(file)


@pytest.mark.parametrize("name", THREE)
def test_the_key_of_a_used_provider_is_needed(tmp_path: Path, name: str) -> None:
    some = {other: value for other, value in THREE.items() if other != name}
    with pytest.raises(KeyFileError) as caught:
        load(tmp_path, some)
    assert str(caught.value) == f"{name} is missing in the key file"


@pytest.mark.parametrize("line", THREE)
@pytest.mark.parametrize("given", THREE)
def test_no_key_is_accepted_on_another_line(
    tmp_path: Path, line: str, given: str
) -> None:
    if line == given:
        return
    with pytest.raises(KeyFileError) as caught:
        load(tmp_path, THREE | {line: THREE[given]})
    assert str(caught.value) == f"{line} holds the key of another provider"


def test_another_sk_key_is_not_an_openrouter_key(tmp_path: Path) -> None:
    other = "sk-" + "Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0"
    with pytest.raises(KeyFileError, match="OPENROUTER_API_KEY holds the key of"):
        load(tmp_path, THREE | {"OPENROUTER_API_KEY": other})
