"""Rules for replies that hold for all three AI providers, with fake services."""

import gc
import json
from collections.abc import Callable
from types import FunctionType, ModuleType

import pytest
from ai_wire import gemini_reply, groq_call, groq_reply
from provider_kit import ask
from test_ai_openrouter import ALL_KEYS, reply

from reproproof.ai_gemini import GeminiProvider
from reproproof.ai_groq import GroqProvider
from reproproof.ai_http import Answer, Sender
from reproproof.ai_openrouter import (
    MAX_JSON_LETTERS,
    MAX_JSON_TEXTS,
    MAX_TEXT_ROUNDS,
    OpenRouterProvider,
)
from reproproof.ai_provider import (
    AiLimits,
    AiUsage,
    ErrorKind,
    Finish,
    KeyRing,
    LimitReached,
    ProviderError,
    RawCall,
    RawReply,
    RawText,
    Request,
    RequestRecord,
    Usage,
    complete,
)
from reproproof.ai_settings import PROVIDERS

Adapter = GeminiProvider | GroqProvider | OpenRouterProvider
ADAPTERS: dict[str, Callable[[KeyRing, Sender], Adapter]] = {
    "gemini": GeminiProvider,
    "groq": GroqProvider,
    "openrouter": OpenRouterProvider,
}
# Written backwards, so that the text itself is only in the reply.
BACKWARDS = "yalpxe taerg yrev eht"


def wire(name: str, text: str) -> dict[str, object]:
    if name == "gemini":
        return gemini_reply({"text": text})
    message: dict[str, object] = {"content": text}
    return groq_reply(message) if name == "groq" else reply(message)


def send_with(name: str, value: object, status: int = 200) -> Adapter:
    body = json.dumps(value).encode()
    return ADAPTERS[name](ALL_KEYS, lambda *_: Answer(status, {}, body))


def refused(provider: Adapter) -> tuple[ProviderError, RequestRecord]:
    usage = AiUsage()
    with pytest.raises(ProviderError) as caught:
        complete(provider, ask(PROVIDERS[provider.name].model), usage)
    return caught.value, usage.records[0]


# JSON inside texts


def wrapped(value: object, rounds: int) -> object:
    for _ in range(rounds):
        value = json.dumps(value)
    return value


def raw_error(raw: object, status: int) -> ProviderError:
    value = {"error": {"code": 502, "metadata": {"raw": raw}}}
    return refused(send_with("openrouter", value, status))[0]


@pytest.mark.parametrize("status", [502, 200])
@pytest.mark.parametrize("rounds", range(MAX_TEXT_ROUNDS + 4))
def test_json_encoded_several_times(rounds: int, status: int) -> None:
    for inside, kind in (
        ({"http_status": "402", "total_cost": 0.5}, ErrorKind.PAYMENT_REQUIRED),
        ({"code": 402}, ErrorKind.PAYMENT_REQUIRED),
        ({"provider_name": "Other"}, ErrorKind.MODEL_MISMATCH),
        ({"code": 500}, ErrorKind.UNAVAILABLE),
    ):
        error = raw_error(wrapped(inside, rounds), status)
        if rounds <= MAX_TEXT_ROUNDS:
            assert error.kind is kind
        else:
            # Something was left unread, so nothing suggests another try.
            assert (error.kind, error.retry_once) == (ErrorKind.UNKNOWN, False)


def test_a_single_field_can_be_encoded_again() -> None:
    assert raw_error({"code": wrapped("402", 2)}, 502).kind is (
        ErrorKind.PAYMENT_REQUIRED
    )
    assert raw_error({"cost": wrapped({}, 2)}, 502).kind is ErrorKind.PAYMENT_REQUIRED
    # The words of a message that is JSON are still read.
    for code, words, kind in (
        (400, "x is not a valid model ID", ErrorKind.MODEL_UNAVAILABLE),
        (429, "free-models-per-day", ErrorKind.QUOTA_EXHAUSTED),
    ):
        message = json.dumps({"detail": words})
        assert raw_error({"code": code, "message": message}, 502).kind is kind


def test_rounds_are_counted_across_objects() -> None:
    value: object = {"code": 402}
    for _ in range(MAX_TEXT_ROUNDS):
        value = {"raw": json.dumps(value)}
    assert raw_error(value, 502).kind is ErrorKind.PAYMENT_REQUIRED
    value = [json.dumps({"raw": value})]
    assert raw_error(value, 502).kind is ErrorKind.UNKNOWN


@pytest.mark.parametrize("status", [502, 200])
def test_the_limits_of_size_and_number(status: int) -> None:
    letters = "x" * (MAX_JSON_LETTERS - len('{"a":""}'))
    many = ["{"] * MAX_JSON_TEXTS
    for good, bad in (
        (f'{{"a":"{letters}"}}', f'{{"a":"{letters}x"}}'),
        (many, [*many, "{"]),
        (["{" * 1_000] * 262, ["{" * 1_000] * 263),
    ):
        assert raw_error(good, status).kind is ErrorKind.UNAVAILABLE
        error = raw_error(bad, status)
        assert (error.kind, error.retry_once) == (ErrorKind.UNKNOWN, False)
    # What was found before the limit still comes first.
    value = {"error": {"code": 402, "metadata": {"raw": [*many, "{"]}}}
    error, _ = refused(send_with("openrouter", value, status))
    assert error.kind is ErrorKind.PAYMENT_REQUIRED


def test_long_words_of_the_model_reach_no_limit() -> None:
    text = json.dumps(["{"] * 2 * MAX_JSON_TEXTS)
    message: dict[str, object] = {
        "content": text,
        "reasoning": wrapped({"code": 402}, MAX_TEXT_ROUNDS + 1),
        "reasoning_details": ["{"] * 2 * MAX_JSON_TEXTS,
    }
    value = reply(message)
    found = complete(
        send_with("openrouter", value), ask(PROVIDERS["openrouter"].model), AiUsage()
    )
    assert found.message.text == text


# Own keys in the token numbers


@pytest.mark.parametrize("key_of", ADAPTERS)
@pytest.mark.parametrize("name", ADAPTERS)
def test_a_key_in_the_token_numbers_is_found(
    monkeypatch: pytest.MonkeyPatch, name: str, key_of: str
) -> None:
    key = ALL_KEYS.key(key_of).reveal()
    model = PROVIDERS[name].model
    good = RawText("Done.")

    def check(provider: Adapter) -> None:
        error, record = refused(provider)
        assert (error.kind, error.retry_once) == (ErrorKind.OWN_KEY, False)
        assert key not in f"{error} {record} {record.record()}"
        assert (record.answered, record.estimated) == (None, True)

    fields = ("input", "output", "reasoning", "total")
    numbers: dict[str, object] = {"input": 5, "output": 5}
    usages = [Usage(**(numbers | {field: key})) for field in fields]
    usages += [Usage(5, {"a": [f"x{key}x"]}), key]  # type: ignore[list-item]
    for usage in usages:
        whole = RawReply(model.name, (good,), Finish.COMPLETE, usage)

        def succeed(request: Request, whole: RawReply = whole) -> RawReply:
            return whole

        def fail(request: Request, whole: RawReply = whole) -> RawReply:
            raise ProviderError(ErrorKind.UNAVAILABLE, reply=whole)

        for send in (succeed, fail):
            provider = ADAPTERS[name](ALL_KEYS, lambda *_: Answer(200, {}, b""))
            monkeypatch.setattr(provider, "send", send)
            check(provider)
    # In a real reply, the search of the whole body comes first.
    field = "usageMetadata" if name == "gemini" else "usage"
    for status in (200, 502):
        value = wire(name, "Done.") | {field: {"total_tokens": key}}
        check(send_with(name, value, status))


# Nothing of a refused reply is kept by the error


def reachable_texts(error: BaseException) -> list[str]:
    """Return every text that can be reached from an error, also by its traceback."""
    seen: set[int] = set()
    texts = []
    left: list[object] = [error]
    while left:
        item = left.pop()
        if id(item) in seen or isinstance(item, ModuleType | type):
            continue
        seen.add(id(item))
        if isinstance(item, str | bytes):
            texts.append(item if isinstance(item, str) else item.decode("latin-1"))
        elif isinstance(item, FunctionType):
            left += [item.__closure__, item.__defaults__]
        else:
            left += gc.get_referents(item)
    return texts


def test_the_search_for_texts_works() -> None:
    def fail() -> None:
        kept = [RawText("".join(reversed(BACKWARDS)))]
        raise ValueError(len(kept))

    with pytest.raises(ValueError, match="1") as caught:
        fail()
    found = reachable_texts(caught.value)
    assert any(text[::-1] == BACKWARDS for text in found)


def secret_answer(name: str, change: str) -> Answer:
    text = "".join(reversed(BACKWARDS))
    value = wire(name, text)
    if change == "model":
        value["modelVersion" if name == "gemini" else "model"] = "other/model"
    elif change == "error":
        value = {"error": {"code": 502, "message": text}}
    elif change == "calls":
        arguments = {"name": text}
        if name == "gemini":
            call: dict[str, object] = {
                "functionCall": {"name": "look_up", "args": arguments}
            }
            value = gemini_reply(call, call)
        else:
            calls = [groq_call(f"c{n}", json.dumps(arguments)) for n in (1, 2)]
            message: dict[str, object] = {"tool_calls": calls}
            value = (groq_reply if name == "groq" else reply)(message, "tool_calls")
    elif change == "ending":
        for choice in value.get("choices", value.get("candidates")):  # type: ignore[attr-defined]
            choice["finishReason" if name == "gemini" else "finish_reason"] = "new"
    return Answer(502 if change == "error" else 200, {}, json.dumps(value).encode())


@pytest.mark.parametrize("change", ["model", "error", "calls", "ending"])
@pytest.mark.parametrize("name", ADAPTERS)
def test_no_error_keeps_the_text_of_the_reply(name: str, change: str) -> None:
    provider = ADAPTERS[name](ALL_KEYS, lambda *_: secret_answer(name, change))
    usage = AiUsage(AiLimits(max_tool_calls=1))
    with pytest.raises((ProviderError, LimitReached)) as caught:
        complete(provider, ask(PROVIDERS[name].model), usage)
    error = caught.value
    assert error.__context__ is None
    assert error.__cause__ is None
    assert not any(BACKWARDS in text[::-1] for text in reachable_texts(error))
    # The record still says what happened.
    (record,) = usage.records
    expected = {
        "model": "model_mismatch",
        "error": "unavailable",
        "calls": "max_tool_calls",
        "ending": "invalid_reply",
    }
    assert record.outcome == expected[change]
    assert record.estimated is (change == "error")
    answered = {"model": "other/model", "error": None}
    assert record.answered == answered.get(change, PROVIDERS[name].model.name)


@pytest.mark.parametrize("name", ADAPTERS)
def test_no_error_keeps_an_attached_reply(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    model = PROVIDERS[name].model

    def send(request: Request) -> RawReply:
        text = "".join(reversed(BACKWARDS))
        parts = (RawText(text), RawCall("x", {"name": text}))
        whole = RawReply(model.name, parts, Finish.COMPLETE, Usage(120, 0), text)
        try:
            raise ValueError(text)
        except ValueError as error:
            raise ProviderError(ErrorKind.UNKNOWN, reply=whole) from error

    provider = ADAPTERS[name](ALL_KEYS, lambda *_: Answer(200, {}, b""))
    monkeypatch.setattr(provider, "send", send)
    error, record = refused(provider)
    assert not any(BACKWARDS in text[::-1] for text in reachable_texts(error))
    assert (error.kind, error.reply) == (ErrorKind.UNKNOWN, None)
    assert (record.counted_tokens, record.estimated) == (120, False)
    assert (record.answered, record.outcome) == (model.name, "unknown")
