"""Tests for the Gemini and Groq adapters and for the sender. No network."""

import json
import socket
import ssl
import threading
from datetime import date
from email.message import Message as Headers
from http.client import (
    HTTPConnection,
    HTTPException,
    HTTPSConnection,
    RemoteDisconnected,
)
from io import BytesIO
from time import monotonic
from typing import cast

import pytest
from ai_wire import (
    CASES,
    DONE,
    GEMINI_KEY,
    GROQ_DONE,
    GROQ_KEY,
    GROQ_SCRIPT,
    KEYS,
    Service,
    answer,
    gemini_call,
    gemini_error,
    gemini_reply,
    groq_call,
    groq_error,
    groq_reply,
)
from provider_kit import INPUT_TOKENS, OUTPUT_TOKENS, Scenario, ask, check_provider

from reproproof import ai_http
from reproproof.ai_gemini import GeminiProvider
from reproproof.ai_groq import GroqProvider
from reproproof.ai_http import MAX_REPLY_BYTES, Answer, Target, https_post, tls_context
from reproproof.ai_provider import (
    FREE_MODELS,
    AiLimits,
    AiUsage,
    ApiKey,
    ErrorKind,
    KeyRing,
    Limit,
    LimitReached,
    ProviderError,
    RequestRecord,
    UserMessage,
    complete,
)
from reproproof.ai_settings import GEMINI, GEMINI_31, GROQ, PROVIDERS
from reproproof.connection import Connection

Reply = dict[str, object]


@pytest.mark.parametrize("name", CASES)
def test_the_adapter_keeps_the_contract(name: str) -> None:
    check_provider(CASES[name])


def failure(name: str, reply: Answer) -> tuple[ProviderError, RequestRecord]:
    usage, service = AiUsage(), Service(reply)
    provider = (
        GeminiProvider(KEYS, service)
        if name == "gemini"
        else (GroqProvider(KEYS, service))
    )
    with pytest.raises(ProviderError) as caught:
        complete(provider, ask(PROVIDERS[name].model), usage)
    assert len(service.bodies) == 1
    return caught.value, usage.records[0]


def check_refused(name: str, reply: object, kind: ErrorKind) -> None:
    error, record = failure(name, answer(200, reply))
    assert error.kind is kind
    assert record.outcome == kind.value
    if not isinstance(reply, dict):
        assert record.estimated
        return
    # The provider reported these numbers, so they count although the reply is refused.
    assert not record.estimated
    assert record.input_tokens == INPUT_TOKENS
    assert record.output_tokens == OUTPUT_TOKENS
    assert record.counted_tokens == INPUT_TOKENS + OUTPUT_TOKENS
    model = PROVIDERS[name].model.name
    assert record.answered == (None if kind is ErrorKind.MODEL_MISMATCH else model)


def changed(reply: Reply, **values: object) -> Reply:
    return {name: value for name, value in (reply | values).items() if value != "gone"}


@pytest.mark.parametrize(
    ("reply", "kind"),
    [
        (changed(gemini_reply(DONE), candidates=[]), ErrorKind.INVALID_REPLY),
        (
            changed(
                gemini_reply(DONE),
                candidates="gone",
                promptFeedback={"blockReason": "SAFETY"},
            ),
            ErrorKind.REFUSED,
        ),
        (changed(gemini_reply(DONE), candidates=[1]), ErrorKind.INVALID_REPLY),
        (
            changed(
                gemini_reply(DONE),
                candidates=[gemini_reply(DONE)["candidates"]] * 2,
            ),
            ErrorKind.INVALID_REPLY,
        ),
        (changed(gemini_reply(DONE), modelVersion="gone"), ErrorKind.MODEL_MISMATCH),
        (gemini_reply(DONE, finish="NEW_REASON"), ErrorKind.INVALID_REPLY),
        (gemini_reply(DONE, finish="UNEXPECTED_TOOL_CALL"), ErrorKind.INVALID_REPLY),
        (gemini_reply(DONE, finish="RECITATION"), ErrorKind.REFUSED),
        (gemini_reply(DONE, finish="ESCALATION"), ErrorKind.REFUSED),
        (gemini_reply(DONE, finish="PUP_LIMITED_DISABLED"), ErrorKind.REFUSED),
        (gemini_reply(DONE, finish="MODEL_ARMOR"), ErrorKind.REFUSED),
        (
            gemini_reply(DONE, finish="MISSING_THOUGHT_SIGNATURE"),
            ErrorKind.INVALID_REQUEST,
        ),
        (gemini_reply(DONE, finish="CONTINUATION"), ErrorKind.TRUNCATED),
        (gemini_reply(DONE, {"executableCode": {}}), ErrorKind.INVALID_REPLY),
        (gemini_reply(DONE | {"inlineData": {}}), ErrorKind.INVALID_REPLY),
        (
            gemini_reply(gemini_call(name="x") | {"inlineData": {}}),
            ErrorKind.INVALID_REPLY,
        ),
        (gemini_reply({"functionCall": 5}), ErrorKind.INVALID_REPLY),
        (gemini_reply({"text": 5}), ErrorKind.INVALID_REPLY),
        (gemini_reply(cast(Reply, 5)), ErrorKind.INVALID_REPLY),
        (
            gemini_reply({"functionCall": None}, finish="MISSING_THOUGHT_SIGNATURE"),
            ErrorKind.INVALID_REQUEST,
        ),
        (
            gemini_reply({"executableCode": {}}, finish="MISSING_THOUGHT_SIGNATURE"),
            ErrorKind.INVALID_REQUEST,
        ),
        *(
            (
                changed(
                    gemini_reply(DONE),
                    candidates=[{"content": content, "finishReason": finish}],
                ),
                ErrorKind.INVALID_REPLY,
            )
            for wrong in (False, 0, "")
            for content in (wrong, {"parts": wrong})
            for finish in ("SAFETY", "MAX_TOKENS")
        ),
        (gemini_reply(DONE | {"thoughtSignature": False}), ErrorKind.INVALID_REPLY),
        *(
            (
                gemini_reply({"text": "plan", "thought": thought}, DONE),
                ErrorKind.INVALID_REPLY,
            )
            for thought in ("true", 1, 0)
        ),
        (
            changed(
                gemini_reply(DONE),
                candidates=False,
                promptFeedback={"blockReason": "SAFETY"},
            ),
            ErrorKind.INVALID_REPLY,
        ),
        (
            changed(
                gemini_reply(DONE),
                candidates=[
                    {"content": None, "finishReason": "MISSING_THOUGHT_SIGNATURE"}
                ],
            ),
            ErrorKind.INVALID_REQUEST,
        ),
        (
            changed(
                gemini_reply(DONE),
                candidates=[{"content": {"parts": None}, "finishReason": "SAFETY"}],
            ),
            ErrorKind.REFUSED,
        ),
        (gemini_reply(), ErrorKind.INVALID_REPLY),
        ([gemini_reply(DONE)], ErrorKind.INVALID_REPLY),
        ("<html>", ErrorKind.INVALID_REPLY),
    ],
)
def test_odd_gemini_replies_are_refused(reply: object, kind: ErrorKind) -> None:
    check_refused("gemini", reply, kind)


@pytest.mark.parametrize(
    ("reply", "kind"),
    [
        (changed(groq_reply(GROQ_DONE), choices=[]), ErrorKind.INVALID_REPLY),
        (changed(groq_reply(GROQ_DONE), choices="gone"), ErrorKind.INVALID_REPLY),
        (changed(groq_reply(GROQ_DONE), model="gone"), ErrorKind.MODEL_MISMATCH),
        (groq_reply(GROQ_DONE, "new_reason"), ErrorKind.INVALID_REPLY),
        (groq_reply(GROQ_DONE, "function_call"), ErrorKind.INVALID_REPLY),
        (groq_reply({"content": None}), ErrorKind.INVALID_REPLY),
        (groq_reply({"content": 5}), ErrorKind.INVALID_REPLY),
        *(
            (groq_reply(GROQ_DONE | {name: False}), ErrorKind.INVALID_REPLY)
            for name in ("content", "tool_calls", "reasoning")
        ),
        (
            groq_reply(
                {"content": False, "tool_calls": [groq_call("a", '{"name":"x"}')]}
            ),
            ErrorKind.INVALID_REPLY,
        ),
        (
            changed(
                groq_reply(GROQ_DONE),
                choices=[{"message": None, "finish_reason": "stop"}],
            ),
            ErrorKind.INVALID_REPLY,
        ),
        (groq_reply({"tool_calls": [5]}), ErrorKind.INVALID_REPLY),
        (groq_reply({"tool_calls": {"a": 1}}), ErrorKind.INVALID_REPLY),
        (
            groq_reply(
                {"tool_calls": [groq_call("a", '{"name":"x"}') | {"type": "other"}]}
            ),
            ErrorKind.INVALID_REPLY,
        ),
        ("", ErrorKind.INVALID_REPLY),
    ],
)
def test_odd_groq_replies_are_refused(reply: object, kind: ErrorKind) -> None:
    check_refused("groq", reply, kind)


@pytest.mark.parametrize(
    ("name", "reply", "kind", "wait"),
    [
        (
            "gemini",
            gemini_error(400, {"reason": "API_KEY_INVALID"}),
            ErrorKind.AUTHENTICATION,
            None,
        ),
        ("gemini", gemini_error(400), ErrorKind.INVALID_REQUEST, None),
        ("gemini", gemini_error(429), ErrorKind.RATE_LIMITED, None),
        (
            "gemini",
            gemini_error(
                429,
                {"violations": [5, {"quotaId": "GenerateRequestsPerMinutePerProject"}]},
                {"retryDelay": 5},
                {"retryDelay": "3s"},
            ),
            ErrorKind.RATE_LIMITED,
            3.0,
        ),
        (
            "gemini",
            answer(429, {"error": {"code": "quota_exceeded"}}, {"retry-after": "9"}),
            ErrorKind.QUOTA_EXHAUSTED,
            9.0,
        ),
        ("gemini", answer(500, "<html>"), ErrorKind.UNAVAILABLE, None),
        ("gemini", answer(429, {"error": [1]}), ErrorKind.RATE_LIMITED, None),
        ("groq", groq_error(400), ErrorKind.INVALID_REQUEST, None),
        (
            "groq",
            groq_error(400, code="tool_use_failed"),
            ErrorKind.INVALID_REPLY,
            None,
        ),
        (
            "groq",
            groq_error(400, failed_generation="x"),
            ErrorKind.INVALID_REPLY,
            None,
        ),
        ("groq", groq_error(413), ErrorKind.INVALID_REQUEST, None),
        (
            "groq",
            groq_error(429, message="tokens per minute (TPM): Limit 8000"),
            ErrorKind.RATE_LIMITED,
            None,
        ),
        (
            "groq",
            answer(429, "{}", {"x-ratelimit-remaining-requests": "0"}),
            ErrorKind.QUOTA_EXHAUSTED,
            None,
        ),
        ("groq", answer(302, ""), ErrorKind.UNKNOWN, None),
        ("groq", answer(206, groq_reply(GROQ_DONE)), ErrorKind.UNKNOWN, None),
    ],
)
def test_errors_get_the_right_kind(
    name: str, reply: Answer, kind: ErrorKind, wait: float | None
) -> None:
    error, record = failure(name, reply)
    assert (error.kind, error.retry_after, error.status) == (kind, wait, reply.status)
    # Without numbers from the provider, the whole reservation stays counted.
    assert record.estimated
    assert record.counted_tokens == record.reserved_tokens


@pytest.mark.parametrize(("empty", "thought"), [(None, None), ("", False)])
def test_empty_extra_fields_do_not_refuse_a_normal_reply(
    empty: str | None, thought: bool | None
) -> None:
    part = DONE | {"thoughtSignature": empty, "thought": thought}
    gemini = GeminiProvider(KEYS, Service(answer(200, gemini_reply(part))))
    groq_body = groq_reply(GROQ_DONE | {"reasoning": empty, "tool_calls": None})
    groq = GroqProvider(KEYS, Service(answer(200, groq_body)))
    first = complete(gemini, ask(GEMINI.model), AiUsage()).message
    second = complete(groq, ask(GROQ.model), AiUsage()).message
    assert first.text == second.text == "Done."
    assert first.parts[0].opaque is None
    assert second.opaque is None


def test_gemini_counts_are_read_with_care() -> None:
    def record(**usage: object) -> RequestRecord:
        counted = AiUsage()
        service = Service(answer(200, changed(gemini_reply(DONE), usageMetadata=usage)))
        complete(GeminiProvider(KEYS, service), ask(GEMINI.model), counted)
        return counted.records[0]

    # A zero is left out of the reply.
    only_thinking = record(promptTokenCount=10, thoughtsTokenCount=5)
    assert (only_thinking.counted_tokens, only_thinking.reasoning_tokens) == (15, 5)
    with_tools = record(
        promptTokenCount=10, toolUsePromptTokenCount=3, candidatesTokenCount=4
    )
    assert (with_tools.input_tokens, with_tools.counted_tokens) == (13, 17)
    for odd in ({}, {"promptTokenCount": "10"}, {"promptTokenCount": -1}):
        assert record(**odd).estimated
    assert record(promptTokenCount=10, thoughtsTokenCount="5").estimated


def test_gemini_thinking_is_not_shown_but_its_data_goes_back() -> None:
    service = Service(
        answer(
            200,
            gemini_reply(
                {"text": "secret plan", "thought": True, "thoughtSignature": "dGg="},
                {"text": "more plan", "thought": True},
                DONE,
            ),
        )
    )
    provider = GeminiProvider(KEYS, service)
    first = complete(provider, ask(GEMINI.model), AiUsage()).message
    assert first.text == "Done."
    complete(
        provider,
        ask(GEMINI.model, UserMessage("a"), first, UserMessage("b")),
        AiUsage(),
    )
    contents = cast(list[dict[str, object]], service.bodies[1]["contents"])
    assert contents[1]["parts"] == [{"text": "", "thoughtSignature": "dGg="}, DONE]


def test_gemini_metadata_of_a_part_is_ignored() -> None:
    metadata: dict[str, object] = {"partMetadata": {"mode": "plain"}}
    call = gemini_call(name="alpha") | metadata
    service = Service(answer(200, gemini_reply(DONE | metadata, call)))
    message = complete(
        GeminiProvider(KEYS, service), ask(GEMINI.model), AiUsage()
    ).message
    assert message.text == "Done."
    assert [found.arguments for found in message.calls] == [{"name": "alpha"}]


def test_requests_without_tools_or_system_leave_them_out() -> None:
    for name in ("gemini", "groq"):
        request = ask(PROVIDERS[name].model)
        request = type(request)(
            request.model, "", request.messages, 100, 5, tool_choice="none"
        )
        reply = gemini_reply(DONE) if name == "gemini" else groq_reply(GROQ_DONE)
        service = Service(answer(200, reply))
        adapter = GeminiProvider if name == "gemini" else GroqProvider
        complete(adapter(KEYS, service), request, AiUsage())
        text = json.dumps(service.bodies[0])
        assert "tool" not in text
        assert "system" not in text


# The settings


def test_the_settings_hold_the_free_models_and_their_limits() -> None:
    # Normal use never asks the replacement of the research comparison.
    normal = {settings.model for settings in PROVIDERS.values()}
    assert normal == FREE_MODELS - {GEMINI_31.model} and len(normal) == 3
    for settings in (*PROVIDERS.values(), GEMINI_31):
        limits = settings.limits
        assert limits.checked >= date(2026, 12, 11)
        assert limits.source
        assert min(limits.requests_per_minute, limits.requests_per_day) > 0


def test_a_request_above_the_limit_of_one_minute_is_not_sent() -> None:
    service = Service(GROQ_SCRIPT[Scenario.TEXT])
    usage = AiUsage(AiLimits())
    large = ask(GROQ.model, UserMessage("a " * 7_600))
    with pytest.raises(LimitReached) as caught:
        complete(GroqProvider(KEYS, service), large, usage)
    assert caught.value.limit is Limit.MINUTE_TOKENS
    assert (service.bodies, usage.requests) == ([], 0)
    # The same size fits into the limit of a minute at Gemini.
    gemini = Service(answer(200, gemini_reply(DONE)))
    request = ask(GEMINI.model, *large.messages)
    assert complete(GeminiProvider(KEYS, gemini), request, usage).message.text
    # Exactly the limit is allowed.
    provider = GroqProvider(KEYS, service)
    complete(provider, ask(GROQ.model), usage)
    provider.tokens_per_minute = usage.records[-1].reserved_tokens
    complete(provider, ask(GROQ.model), usage)
    provider.tokens_per_minute -= 1
    with pytest.raises(LimitReached):
        complete(provider, ask(GROQ.model), usage)


def test_an_adapter_needs_its_own_key() -> None:
    with pytest.raises(ValueError, match="No key"):
        GroqProvider(KeyRing({"gemini": ApiKey(GEMINI_KEY)}))


# The sender

TARGET = Target("api.example.invalid", "/v1/x", "Authorization", "Bearer ")


class FakeConnection:
    """Records what a real connection would send."""

    def __init__(
        self,
        status: int = 200,
        body: bytes = b"{}",
        headers: dict[str, str] | None = None,
        error: BaseException | None = None,
        wait: threading.Event | None = None,
        slow: threading.Event | None = None,
    ) -> None:
        self.slow, self.done = slow, threading.Event()
        self.status, self.body, self.error, self.wait = status, body, error, wait
        self.reply_headers = headers or {}
        self.sent: list[tuple[str, str]] = []
        self.sent_body = b""
        self.requests: list[tuple[str, str]] = []
        self.hosts: list[str] = []
        self.debug: int | None = None
        self.closed = False
        # The announced length. None means that the reply does not say it.
        self.length: int | None = None

    def open(self, host: str, timeout: float) -> HTTPSConnection:
        self.hosts.append(host)
        return cast(HTTPSConnection, self)

    def set_debuglevel(self, level: int) -> None:
        self.debug = level

    def connect(self) -> None:
        if self.slow is not None:
            self.slow.wait(10)

    def putrequest(self, method: str, path: str, **_: object) -> None:
        self.requests.append((method, path))

    def putheader(self, name: str, value: str) -> None:
        self.sent.append((name, value))

    def endheaders(self, body: bytes) -> None:
        self.sent_body = body

    def getresponse(self) -> "FakeConnection":
        if self.wait is not None:
            self.wait.wait(10)
        if self.error is not None:
            raise self.error
        self._stream = BytesIO(self.body)
        return self

    def read1(self, size: int) -> bytes:
        return self._stream.read(size)

    def getheaders(self) -> list[tuple[str, str]]:
        return list(self.reply_headers.items())

    def close(self) -> None:
        self.closed = True
        self.done.set()


def post(connection: FakeConnection, timeout: float = 5) -> Answer:
    return https_post(
        TARGET, ApiKey(GROQ_KEY), b'{"a":1}', timeout, connect=connection.open
    )


def test_the_key_goes_only_into_its_header() -> None:
    connection = FakeConnection(
        body=b"[1]",
        headers={"Retry-After": "3", "X-Organization": "secret", "Set-Cookie": "x"},
    )
    result = post(connection)
    assert (result.status, result.body) == (200, b"[1]")
    assert dict(result.headers) == {"retry-after": "3"}
    assert "3" not in repr(result)
    with_key = [name for name, value in connection.sent if GROQ_KEY in value]
    assert with_key == ["Authorization"]
    assert ("Content-Length", "7") in connection.sent
    assert connection.requests == [("POST", "/v1/x")]
    assert connection.hosts == ["api.example.invalid"]
    assert connection.sent_body == b'{"a":1}'
    assert connection.debug == 0
    assert connection.closed


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_refused_and_the_key_goes_nowhere_else(status: int) -> None:
    connection = FakeConnection(
        status, headers={"Location": "https://other.example.invalid/steal"}
    )
    provider = GroqProvider(
        KEYS,
        lambda target, key, body, timeout: https_post(
            target, key, body, timeout, connect=connection.open
        ),
    )
    usage = AiUsage()
    with pytest.raises(ProviderError) as caught:
        complete(provider, ask(GROQ.model), usage)
    assert (caught.value.kind, caught.value.status) == (ErrorKind.UNKNOWN, status)
    assert connection.hosts == ["api.groq.com"]
    assert connection.requests == [("POST", "/openai/v1/chat/completions")]
    assert usage.requests == 1


def test_certificates_and_host_names_are_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.setenv("SSLKEYLOGFILE", f"{tmp_path}/secrets.txt")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:1")
    connection = ai_http._connect("api.groq.com", 5)
    assert type(connection) is Connection and isinstance(connection, HTTPSConnection)
    assert (connection.host, connection.port) == ("api.groq.com", 443)
    context = tls_context()
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2
    assert context.keylog_filename is None
    used = connection._context  # type: ignore[attr-defined]
    assert (used.verify_mode, used.check_hostname) == (ssl.CERT_REQUIRED, True)
    # Nothing here uses the standard library's helper that follows redirects.
    assert issubclass(HTTPSConnection, HTTPConnection)


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (ssl.SSLCertVerificationError(GROQ_KEY), ErrorKind.UNKNOWN),
        (socket.gaierror(GROQ_KEY), ErrorKind.UNAVAILABLE),
        (RemoteDisconnected(GROQ_KEY), ErrorKind.UNAVAILABLE),
        (HTTPException(GROQ_KEY), ErrorKind.UNAVAILABLE),
        (TimeoutError(GROQ_KEY), ErrorKind.TIMEOUT),
        (ValueError(GROQ_KEY), ErrorKind.UNKNOWN),
    ],
)
def test_a_failed_connection_shows_nothing(error: Exception, kind: ErrorKind) -> None:
    connection = FakeConnection(error=error)
    with pytest.raises(ProviderError) as caught:
        post(connection)
    assert caught.value.kind is kind
    assert caught.value.__context__ is None
    assert not KEYS.found_in(f"{caught.value!r} {vars(caught.value)}")
    assert connection.closed


def test_slow_and_huge_replies_end() -> None:
    release, started = threading.Event(), monotonic()
    with pytest.raises(ProviderError) as caught:
        post(FakeConnection(wait=release), timeout=0.05)
    assert monotonic() - started < 5
    release.set()
    assert caught.value.kind is ErrorKind.TIMEOUT
    fits = b" " * MAX_REPLY_BYTES
    assert post(FakeConnection(body=fits)).body == fits
    assert post(FakeConnection(body=fits + b" ")).lost is ErrorKind.UNAVAILABLE


def test_nothing_is_sent_after_the_time_is_over() -> None:
    release = threading.Event()
    connection = FakeConnection(slow=release)
    with pytest.raises(ProviderError) as caught:
        post(connection, timeout=0.05)
    assert caught.value.kind is ErrorKind.TIMEOUT
    release.set()
    assert connection.done.wait(5)
    assert connection.requests == []
    assert connection.sent == []


def test_real_connections_accept_what_is_sent() -> None:
    """The real class builds the request, but writes it into memory."""

    class Memory(HTTPSConnection):
        data = b""

        def connect(self) -> None:
            self.sock = cast(socket.socket, self)  # type: ignore[assignment]

        def sendall(self, data: bytes) -> None:
            self.data += data

        def makefile(self, *_: object, **__: object) -> BytesIO:
            return BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

        def close(self) -> None:
            return

    made: list[Memory] = []

    def connect(host: str, timeout: float) -> HTTPSConnection:
        made.append(Memory(host, 443, timeout=timeout, context=tls_context()))
        return made[-1]

    assert (
        https_post(TARGET, ApiKey(GROQ_KEY), b'{"a":1}', 5, connect=connect).body
        == b"{}"
    )
    (connection,) = made
    head, _, body = connection.data.partition(b"\r\n\r\n")
    assert body == b'{"a":1}'
    line, *headers = head.decode().split("\r\n")
    assert line == "POST /v1/x HTTP/1.1"
    parsed = Headers()
    for header in headers:
        name, _, value = header.partition(": ")
        parsed[name] = value
    assert parsed["Host"] == "api.example.invalid"
    assert parsed.get_all("Authorization") == [f"Bearer {GROQ_KEY}"]
    assert parsed.get_all("Content-Length") == ["7"]
    assert head.count(GROQ_KEY.encode()) == 1


def test_a_gemini_call_with_an_id_goes_back_with_it() -> None:
    call = gemini_call(name="a")
    service = Service(answer(200, gemini_reply(call)))
    complete(GeminiProvider(KEYS, service), ask(GEMINI.model), AiUsage())
    # The key is never part of the address.
    assert all("key" not in target.path.lower() for target in service.targets)
    assert service.keys == [GEMINI_KEY]
