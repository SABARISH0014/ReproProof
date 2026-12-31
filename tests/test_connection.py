"""Tests for opening a connection. The network, the clock and TLS are fake."""

import gzip
import json
import socket
import ssl
import threading
from collections.abc import Callable
from io import BufferedReader, BytesIO, RawIOBase
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ai_wire import DONE, GROQ_KEY, gemini_reply
from provider_kit import ask
from test_ai_agent import turn
from test_ai_command import CASE, ROOT, fix
from test_ai_failover import World, question
from test_ai_openrouter import ALL_KEYS
from test_repair import FakeDocker
from test_search_loop import pip_log

from reproproof import ai_http, connection
from reproproof.ai_failover import (
    AiJob,
    Ending,
    Mode,
    Status,
    providers_for,
    wrong_answer,
)
from reproproof.ai_http import (
    MAX_REPLY_BYTES,
    Answer,
    Target,
    https_post,
    noting_post,
    tls_context,
)
from reproproof.ai_provider import AiUsage, ApiKey, ErrorKind, ProviderError, complete
from reproproof.ai_settings import GEMINI
from reproproof.connection import ATTEMPT_SECONDS, Ipv4Fallbacks, open_tls
from reproproof.contracts import JobState
from reproproof.environment import CommandResult
from reproproof.job_output import Ipv4Fallback, JobReport
from reproproof.job_report_v1 import read_report
from reproproof.jobs import JobRequest, JobService
from reproproof.python_index import IndexErrorResponse, PyPIClient
from scripts.report_schema import validate_report_schema

V6, V4 = socket.AF_INET6, socket.AF_INET
DEAD, REFUSED, GOOD = "dead", "refused", "good"
SILENT_TLS, BROKEN_TLS, WRONG_NAME = "silent tls", "broken tls", "wrong name"
HOST = "api.example.invalid"
TARGET = Target(HOST, "/v1/x", "Authorization", "Bearer ")
SCHEMA = ROOT / "docs/reports/v2.schema.json"


def http_reply(body: bytes, media_type: str = "application/json") -> bytes:
    head = f"HTTP/1.1 200 OK\r\nContent-Type: {media_type}\r\n"
    return f"{head}Content-Length: {len(body)}\r\n\r\n".encode() + body


class Broken(RawIOBase):
    """Gives these bytes, and then the error or the end of the wait."""

    def __init__(self, data: bytes, end: BaseException | threading.Event) -> None:
        self.data, self.end = data, end

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        if self.data:
            count = min(len(buffer), len(self.data))
            buffer[:count], self.data = self.data[:count], self.data[count:]
            return count
        if isinstance(self.end, BaseException):
            raise self.end
        self.end.wait(10)
        return 0


class Net:
    """Addresses that answer, refuse or stay silent. Waiting only moves the clock."""

    def __init__(self, *addresses: tuple[int, str]) -> None:
        self.addresses = addresses
        self.time = 100.0
        # What was tried: the kind of address, its behaviour and when.
        self.tried: list[tuple[int, str, float]] = []
        self.sockets: list[Plain] = []
        self.ready: list[Tls] = []
        self.names: list[str] = []
        self.contexts: list[ssl.SSLContext] = []
        self.reply: Callable[[str], bytes | BaseException | Broken] = lambda host: (
            http_reply(b"{}")
        )
        self.on_connect: Callable[[], None] = lambda: None

    def getaddrinfo(self, host: str, port: int, *_: object) -> list[tuple[Any, ...]]:
        assert port == 443
        self.names.append(host)
        found = []
        for number, (family, behaviour) in enumerate(self.addresses):
            address = f"2001:db8::{number}" if family == V6 else f"192.0.2.{number}"
            found.append(
                (family, socket.SOCK_STREAM, 6, "", (address, port, behaviour))
            )
        return found

    def socket(self, family: int, kind: int, protocol: int) -> "Plain":
        assert (kind, protocol) == (socket.SOCK_STREAM, 6)
        self.sockets.append(Plain(self, family))
        return self.sockets[-1]

    def wrap(
        self, context: ssl.SSLContext, plain: "Plain", *, server_hostname: str
    ) -> "Tls":
        self.names.append(server_hostname)
        self.contexts.append(context)
        if plain.behaviour == SILENT_TLS:
            self.time += plain.seconds
            raise TimeoutError("handshake")
        if plain.behaviour == BROKEN_TLS:
            raise ssl.SSLError("handshake")
        if plain.behaviour == WRONG_NAME:
            raise ssl.SSLCertVerificationError("name")
        self.ready.append(Tls(self, server_hostname))
        return self.ready[-1]

    @property
    def sent(self) -> list[bytes]:
        return [item.data for item in self.ready if item.data]


class Plain:
    """A connection without TLS. Nothing may ever be written to it."""

    def __init__(self, net: Net, family: int) -> None:
        self.net, self.family = net, family
        self.behaviour, self.seconds, self.closed = "", 0.0, False

    def settimeout(self, seconds: float) -> None:
        assert seconds > 0
        self.seconds = seconds

    def setsockopt(self, *_: int) -> None:
        return

    def connect(self, place: tuple[str, int, str]) -> None:
        self.behaviour = place[2]
        self.net.tried.append((self.family, self.behaviour, self.net.time))
        self.net.on_connect()
        if self.behaviour == DEAD:
            self.net.time += self.seconds
            raise TimeoutError("connect")
        if self.behaviour == REFUSED:
            raise ConnectionRefusedError("connect")

    def close(self) -> None:
        self.closed = True


class Tls:
    def __init__(self, net: Net, host: str) -> None:
        self.net, self.host, self.data = net, host, b""
        self.timeout: float | None = None

    def settimeout(self, seconds: float) -> None:
        self.timeout = seconds

    def sendall(self, data: bytes) -> None:
        self.data += data

    def makefile(self, *_: object, **__: object) -> BytesIO | BufferedReader:
        found = self.net.reply(self.host)
        if isinstance(found, BaseException):
            raise found
        if isinstance(found, Broken):
            return BufferedReader(found)
        return BytesIO(found)

    def close(self) -> None:
        return


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Net]:
    def start(*addresses: tuple[int, str]) -> Net:
        net = Net(*addresses)
        fake = SimpleNamespace(
            getaddrinfo=net.getaddrinfo,
            socket=net.socket,
            **{
                name: getattr(socket, name)
                for name in (
                    *("AF_INET", "AF_INET6", "SOCK_STREAM"),
                    *("IPPROTO_TCP", "TCP_NODELAY"),
                )
            },
        )
        monkeypatch.setattr(connection, "socket", fake)
        monkeypatch.setattr(connection, "monotonic", lambda: net.time)
        monkeypatch.setattr(
            ssl.SSLContext,
            "wrap_socket",
            lambda context, plain, **options: net.wrap(context, plain, **options),
        )
        return net

    return start


def opened(
    net: Net, timeout: float = 60
) -> tuple[Tls | type[BaseException], list[dict[str, object]]]:
    fallbacks = Ipv4Fallbacks()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    found: Any
    try:
        found = open_tls(HOST, 443, context, timeout, fallbacks.note)
    except OSError as error:
        found = type(error)
    assert all(item is context for item in net.contexts)
    return found, fallbacks.record()


def behaviours(net: Net) -> list[tuple[int, str]]:
    return [(family, behaviour) for family, behaviour, _ in net.tried]


# Which address is used


def test_ipv4_replaces_ipv6_that_does_not_answer(
    network: Callable[..., Net],
) -> None:
    net = network(*[(V6, DEAD)] * 8, *[(V4, GOOD)] * 8)
    found, record = opened(net)
    assert isinstance(found, Tls)
    # Only one dead address is waited for, not all eight.
    assert behaviours(net) == [(V6, DEAD), (V4, GOOD)]
    assert record == [{"host": HOST, "lost_seconds": ATTEMPT_SECONDS}]
    assert ATTEMPT_SECONDS == 5
    assert net.sockets[0].closed


def test_ipv6_replaces_ipv4_without_a_note(network: Callable[..., Net]) -> None:
    net = network((V4, DEAD), (V4, DEAD), (V6, GOOD))
    found, record = opened(net)
    assert isinstance(found, Tls) and record == []
    assert behaviours(net) == [(V4, DEAD), (V6, GOOD)]


def test_working_ipv6_is_used_first_and_needs_no_note(
    network: Callable[..., Net],
) -> None:
    net = network((V6, GOOD), (V4, GOOD))
    found, record = opened(net)
    assert isinstance(found, Tls) and record == []
    assert behaviours(net) == [(V6, GOOD)]


def test_the_kinds_take_turns_and_the_rest_follows(
    network: Callable[..., Net],
) -> None:
    net = network((V6, REFUSED), (V6, DEAD), (V6, DEAD), (V4, DEAD), (V6, GOOD))
    found, record = opened(net)
    assert isinstance(found, Tls)
    # IPv6 worked in the end, so nothing was replaced.
    assert behaviours(net) == [
        *((V6, REFUSED), (V4, DEAD), (V6, DEAD), (V6, DEAD), (V6, GOOD))
    ]
    assert record == []


def test_only_the_seconds_of_ipv6_are_noted(network: Callable[..., Net]) -> None:
    net = network((V6, DEAD), (V6, DEAD), (V4, DEAD), (V4, GOOD))
    assert opened(net)[1] == [{"host": HOST, "lost_seconds": 10}]
    assert net.time == 115
    net = network((V6, REFUSED), (V4, GOOD))
    assert opened(net)[1] == [{"host": HOST, "lost_seconds": 0}]


def test_parts_of_a_second_are_kept(network: Callable[..., Net]) -> None:
    net = network((V6, REFUSED), (V4, GOOD))
    waits = iter((0.25, 0.0))

    def slow() -> None:
        net.time += next(waits)

    net.on_connect = slow
    assert opened(net)[1] == [{"host": HOST, "lost_seconds": 0.25}]


def test_ipv4_alone_is_no_replacement(network: Callable[..., Net]) -> None:
    assert opened(network((V4, DEAD), (V4, GOOD)))[1] == []


@pytest.mark.parametrize(
    ("timeout", "starts"), [(60, 12), (15, 3), (12, 3), (4, 1), (5, 1)]
)
def test_dead_addresses_never_use_more_than_the_total_time(
    network: Callable[..., Net], timeout: float, starts: int
) -> None:
    net = network(*[(V6, DEAD)] * 8, *[(V4, DEAD)] * 8)
    assert opened(net, timeout) == (TimeoutError, [])
    assert net.time == 100 + timeout and len(net.tried) == starts
    assert all(item.closed for item in net.sockets)


def test_the_last_reason_is_kept_if_every_address_fails(
    network: Callable[..., Net],
) -> None:
    net = network((V6, DEAD), (V4, REFUSED))
    assert opened(net) == (ConnectionRefusedError, [])
    assert opened(network()) == (OSError, [])


# TLS


@pytest.mark.parametrize(("problem", "lost"), [(SILENT_TLS, 5), (BROKEN_TLS, 0)])
def test_an_address_without_tls_is_like_a_dead_one(
    network: Callable[..., Net], problem: str, lost: float
) -> None:
    net = network((V6, problem), (V4, GOOD))
    found, record = opened(net)
    assert isinstance(found, Tls)
    # The connection and TLS share the 5 seconds.
    assert record == [{"host": HOST, "lost_seconds": lost}] and net.time == 100 + lost
    assert net.names == [HOST] * 3 and net.sockets[0].closed


def test_the_handshake_gets_only_what_the_connection_left(
    network: Callable[..., Net],
) -> None:
    net = network((V6, SILENT_TLS), (V4, GOOD))
    waits = iter((3.0, 0.0))

    def slow() -> None:
        net.time += next(waits)

    net.on_connect = slow
    assert opened(net)[1] == [{"host": HOST, "lost_seconds": 5}]
    net = network((V6, GOOD), (V4, GOOD))
    late = iter((5.0, 0.0))

    def too_slow() -> None:
        net.time += next(late)

    net.on_connect = too_slow
    assert opened(net)[1] == [{"host": HOST, "lost_seconds": 5}]
    assert len(net.contexts) == 1


@pytest.mark.parametrize("first", [V6, V4])
def test_a_wrong_certificate_ends_it_at_once(
    network: Callable[..., Net], first: int
) -> None:
    net = network((first, WRONG_NAME), (V4, GOOD), (V6, GOOD))
    assert opened(net) == (ssl.SSLCertVerificationError, [])
    assert len(net.tried) == 1 and net.sockets[0].closed


# The AI sender


def post(net: Net, note: Any = None, timeout: float = 60) -> Answer:
    if note is None:
        return https_post(TARGET, ApiKey(GROQ_KEY), b'{"a":1}', timeout)
    return noting_post(note, TARGET, ApiKey(GROQ_KEY), b'{"a":1}', timeout)


def test_an_ai_request_goes_out_once_and_only_over_tls(
    network: Callable[..., Net], monkeypatch: pytest.MonkeyPatch
) -> None:
    ours = tls_context()
    monkeypatch.setattr(ai_http, "tls_context", lambda: ours)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:1")
    net, fallbacks = network((V6, DEAD), (V4, GOOD)), Ipv4Fallbacks()
    # A plain connection has no way to send, so a write before TLS fails the test.
    assert not hasattr(Plain, "sendall") and not hasattr(Plain, "send")
    assert post(net, fallbacks.note).body == b"{}"
    (sent,) = net.sent
    assert sent.startswith(b"POST /v1/x HTTP/1.1\r\n") and sent.count(b"POST") == 1
    assert sent.count(GROQ_KEY.encode()) == 1 and sent.endswith(b'{"a":1}')
    assert net.names == [HOST, HOST]
    # Another one could write the session secrets to a file (SSLKEYLOGFILE).
    (context,) = net.contexts
    assert context is ours
    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2
    # For each later step, as before.
    assert net.ready[0].timeout == 60
    assert fallbacks.record() == [{"host": HOST, "lost_seconds": 5}]
    # Without a record the way is the same.
    assert post(network((V6, DEAD), (V4, GOOD))).body == b"{}"


@pytest.mark.parametrize(
    ("problem", "kind"),
    [
        (ConnectionResetError(), ErrorKind.UNAVAILABLE),
        (TimeoutError(), ErrorKind.TIMEOUT),
    ],
)
def test_a_request_that_was_sent_is_never_sent_again(
    network: Callable[..., Net], problem: OSError, kind: ErrorKind
) -> None:
    net = network((V6, GOOD), (V4, GOOD), (V6, GOOD), (V4, GOOD))
    net.reply = lambda host: problem
    with pytest.raises(ProviderError) as caught:
        post(net)
    assert caught.value.kind is kind
    assert len(net.tried) == 1 and len(net.sent) == 1


@pytest.mark.parametrize(
    ("addresses", "kind"),
    [
        (((V6, DEAD), (V4, DEAD)) * 8, ErrorKind.TIMEOUT),
        (((V6, REFUSED), (V4, REFUSED)), ErrorKind.UNAVAILABLE),
        (((V6, WRONG_NAME), (V4, GOOD)), ErrorKind.UNKNOWN),
    ],
)
def test_a_failed_connection_sends_nothing(
    network: Callable[..., Net], addresses: Any, kind: ErrorKind
) -> None:
    net = network(*addresses)
    with pytest.raises(ProviderError) as caught:
        post(net)
    assert caught.value.kind is kind and net.sent == []


def test_nothing_is_sent_if_the_caller_has_given_up(
    network: Callable[..., Net],
) -> None:
    net, go = network((V6, REFUSED), (V4, GOOD)), threading.Event()
    before = set(threading.enumerate())

    def wait() -> None:
        go.wait(10)

    net.on_connect = wait
    with pytest.raises(ProviderError) as caught:
        post(net, timeout=0.05)
    assert caught.value.kind is ErrorKind.TIMEOUT
    left = set(threading.enumerate()) - before
    go.set()
    for thread in left:
        thread.join(5)
        assert not thread.is_alive()
    assert net.ready and net.sent == []


# The package index


def index_reply(host: str) -> bytes:
    versions = ("5.9.7", "5.9.8", "6.0.0", "6.1.0")
    names = [f"psutil-{item}-py3-none-any.whl" for item in versions]
    data = {
        "meta": {"api-version": "1.0"},
        "name": "psutil",
        "files": [{"filename": name} for name in names],
    }
    kind = "application/vnd.pypi.simple.v1+json"
    return http_reply(json.dumps(data).encode(), kind)


def test_the_index_client_uses_the_same_way(
    network: Callable[..., Net], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:1")
    net, fallbacks = network((V6, DEAD), (V4, GOOD)), Ipv4Fallbacks()
    net.reply = index_reply
    found = PyPIClient(fallbacks.note).releases("psutil")
    assert [item.version for item in found] == ["5.9.7", "5.9.8", "6.0.0", "6.1.0"]
    assert net.names == ["pypi.org", "pypi.org"] and net.time == 105
    (sent,) = net.sent
    assert sent.startswith(b"GET /simple/psutil/ HTTP/1.1\r\n")
    (context,) = net.contexts
    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname
    assert fallbacks.record() == [{"host": "pypi.org", "lost_seconds": 5}]


@pytest.mark.parametrize(
    "addresses", [((V6, DEAD), (V4, DEAD)) * 4, ((V6, WRONG_NAME), (V4, GOOD))]
)
def test_an_index_that_cannot_be_reached_is_a_failed_request(
    network: Callable[..., Net], addresses: Any
) -> None:
    net = network(*addresses)
    with pytest.raises(IndexErrorResponse, match="request failed") as caught:
        PyPIClient().releases("psutil")
    assert caught.value.temporary and net.sent == [] and net.time <= 115


def test_an_index_redirect_is_still_refused(network: Callable[..., Net]) -> None:
    net = network((V6, DEAD), (V4, GOOD))
    place = "Location: https://other.example.invalid/x"
    head = f"HTTP/1.1 302 Found\r\n{place}\r\nContent-Length: 0\r\n\r\n"
    net.reply = lambda host: head.encode()
    with pytest.raises(IndexErrorResponse, match="redirects"):
        PyPIClient().releases("psutil")
    assert net.names == ["pypi.org", "pypi.org"]


# The report


def run_job(
    tmp_path: Path,
    net: Net,
    strategy: str = "hybrid",
    meanwhile: Callable[[JobService, str], None] | None = None,
) -> tuple[JobReport, FakeDocker]:
    """Run a whole job with the real clients. Only the network and Docker are fake."""
    passed = CommandResult(0)
    results: dict[str, CommandResult | OSError] = {
        item: CommandResult(1, stderr=pip_log("psutil", item))
        for item in ("5.9.7", "5.9.8", "6.0.0", "6.1.0")
    }
    docker = FakeDocker(candidate_results=results, oracle_results=(passed, passed))
    service = JobService(executor=docker, own_keys=ALL_KEYS)
    output = tmp_path / "output"
    job = service.submit(JobRequest(output, case=CASE, strategy=strategy))
    if meanwhile is not None:
        net.on_connect = lambda: meanwhile(service, job)
    service.run(job)
    raw = (output / "report.json").read_bytes()
    validate_report_schema(raw, SCHEMA)
    for path in output.iterdir():
        text = path.read_bytes()
        assert b"2001:db8" not in text and b"192.0.2" not in text
    report = read_report(raw)
    assert isinstance(report, JobReport)
    return report, docker


def replies(*suggested: str) -> Callable[[str], bytes]:
    waiting = list(suggested)

    def reply(host: str) -> bytes:
        if host == "pypi.org":
            return index_reply(host)
        step = turn(fix(waiting.pop(0)) if waiting else DONE)
        assert isinstance(step, Answer)
        return http_reply(step.body)

    return reply


@pytest.mark.parametrize("strategy", ["rule", "ai", "hybrid"])
def test_the_report_names_the_host_and_the_seconds(
    network: Callable[..., Net], tmp_path: Path, strategy: str
) -> None:
    net = network((V6, DEAD), (V4, GOOD))
    net.reply = replies("6.0.0", "6.1.0")
    report, _ = run_job(tmp_path, net, strategy)
    assert report.ipv4_fallbacks is not None
    hosts = [item.host for item in report.ipv4_fallbacks]
    assert hosts[0] == "pypi.org" and hosts.count("pypi.org") == 1
    asked = 0 if report.ai is None else report.ai.requests
    assert hosts.count("generativelanguage.googleapis.com") == asked == len(hosts) - 1
    assert (asked > 0) is (strategy == "ai")
    assert {item.lost_seconds for item in report.ipv4_fallbacks} == {5}


def test_the_report_of_a_working_network_has_an_empty_list(
    network: Callable[..., Net], tmp_path: Path
) -> None:
    net = network((V6, GOOD), (V4, GOOD))
    net.reply = replies()
    assert run_job(tmp_path, net, "rule")[0].ipv4_fallbacks == ()


def test_a_cancelled_job_keeps_what_was_noted_and_asks_no_more(
    network: Callable[..., Net], tmp_path: Path
) -> None:
    net = network((V6, DEAD), (V4, GOOD))
    net.reply = replies("6.0.0")

    def stop(service: JobService, job: str) -> None:
        if net.names[-1] != "pypi.org":
            service.cancel(job)

    report, docker = run_job(tmp_path, net, "ai", stop)
    assert report.state is JobState.CANCELLED
    assert report.ai is not None and report.ai.requests == 1 == len(net.sent) - 1
    assert report.ipv4_fallbacks is not None and len(report.ipv4_fallbacks) == 2
    assert docker.installs == ["5.9.7"]


def test_every_job_has_a_record_of_its_own(
    network: Callable[..., Net], tmp_path: Path
) -> None:
    net = network((V6, DEAD), (V4, GOOD))
    net.reply = replies()
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    results: dict[str, CommandResult | OSError] = {
        "5.9.7": CommandResult(1, stderr=pip_log("psutil", "5.9.7"))
    }
    service = JobService(executor=FakeDocker(candidate_results=results))
    for name in ("one", "two"):
        request = JobRequest(tmp_path / name / "output", case=CASE)
        report = service.run(service.submit(request))
        assert report.ipv4_fallbacks is not None and len(report.ipv4_fallbacks) == 1


@pytest.mark.parametrize("host", ["192.0.2.1", "2001:db8::1", "[2001:db8::1]", "x", ""])
def test_the_report_refuses_an_address(host: str) -> None:
    with pytest.raises(ValueError, match="host"):
        Ipv4Fallback(host=host, lost_seconds=1)


def test_older_reports_stay_valid_and_only_an_optional_field_was_added(
    network: Callable[..., Net], tmp_path: Path
) -> None:
    net = network((V6, DEAD), (V4, GOOD))
    net.reply = replies()
    run_job(tmp_path, net, "rule")
    file = tmp_path / "output/report.json"
    old = json.loads(file.read_bytes())
    del old["ipv4_fallbacks"]
    raw = json.dumps(old).encode()
    validate_report_schema(raw, SCHEMA)
    assert JobReport.model_validate_json(raw).ipv4_fallbacks is None
    schema = json.loads(SCHEMA.read_bytes())
    assert "ipv4_fallbacks" not in schema["required"]
    assert schema["properties"]["ipv4_fallbacks"]["default"] is None
    assert "ipv4_fallbacks" not in json.dumps(schema["allOf"])


# Replies that the connection cuts off

BODY = json.dumps(gemini_reply(DONE)).encode()
PACKED = gzip.compress(BODY)


def raw(body: bytes, *head: str, status: str = "200 OK") -> bytes:
    return "\r\n".join([f"HTTP/1.1 {status}", *head, "", ""]).encode() + body


def length(body: bytes) -> str:
    return f"Content-Length: {len(body)}"


@pytest.mark.parametrize("body", [BODY, PACKED, b""], ids=["plain", "packed", "empty"])
@pytest.mark.parametrize("announced", [True, False])
def test_a_whole_reply_is_returned_as_it_came(
    network: Callable[..., Net], body: bytes, announced: bool
) -> None:
    net = network((V4, GOOD))
    packed = ["Content-Encoding: gzip"] if body is PACKED else []
    net.reply = lambda host: raw(body, *packed, *([length(body)] if announced else []))
    assert post(net) == Answer(200, {}, body, lost=None)


@pytest.mark.parametrize("body", [BODY, PACKED], ids=["plain", "packed"])
@pytest.mark.parametrize("missing", [1, 50, None])
def test_a_reply_that_is_cut_off_is_an_outage(
    network: Callable[..., Net], body: bytes, missing: int | None
) -> None:
    net = network((V4, GOOD))
    packed = ["Content-Encoding: gzip"] if body is PACKED else []
    rest = b"" if missing is None else body[:-missing]
    net.reply = lambda host: raw(rest, *packed, length(body))
    assert post(net).lost is ErrorKind.UNAVAILABLE and len(net.sent) == 1


def test_bytes_count_and_not_letters(network: Callable[..., Net]) -> None:
    """A text of 4 letters can have 8 bytes. One lost letter must still be seen."""
    text = "\u00e4\u00f6\u00fc\u00df".encode()
    net = network((V4, GOOD))
    net.reply = lambda host: raw(text, length(text))
    assert post(net).lost is None
    net.reply = lambda host: raw(text[:-2], length(text))
    assert post(net).lost is ErrorKind.UNAVAILABLE


def test_a_cut_error_keeps_the_meaning_of_its_status(
    network: Callable[..., Net],
) -> None:
    """Decided on Day 22 for 401, 403 and 404. Only a success needs its whole body."""
    net = network((V4, GOOD))
    net.reply = lambda host: raw(b"{", "Content-Length: 50", status="401 No")
    found = post(net)
    assert found.status == 401 and found.lost is None


def job_with(net: Net, *found: bytes | Broken, provider: str = "gemini") -> Any:
    waiting = list(found)
    net.reply = lambda host: waiting.pop(0)
    world = World()
    return AiJob(
        providers_for(ALL_KEYS, (provider,)),
        world.breaker,
        mode=Mode.FIXED,
        seconds=600,
        now=lambda: world.time,
        sleep=world.sleep,
    )


def test_two_cut_replies_are_an_outage_and_never_truncated(
    network: Callable[..., Net],
) -> None:
    cut = raw(BODY[:-9], length(BODY))
    job = job_with(network((V4, GOOD)), cut, cut)
    ending = job.ask(question())
    assert ending == Ending(Status.UNAVAILABLE, "gemini: unavailable")
    assert not wrong_answer(ending.reason) and job.comparison == "unavailable"
    # The retry is one of the 8 requests.
    assert job.usage.requests == 2
    assert [step.problem for step in job.steps] == ["unavailable", "unavailable"]


@pytest.mark.parametrize("provider", ["gemini", "groq", "openrouter"])
def test_a_cut_reply_is_an_outage_for_every_provider(
    network: Callable[..., Net], provider: str
) -> None:
    cut = raw(b'{"choices": [', "Content-Length: 500")
    job = job_with(network((V4, GOOD)), cut, cut, provider=provider)
    ending = Ending(Status.UNAVAILABLE, f"{provider}: unavailable")
    assert job.ask(question()) == ending


def test_an_own_key_in_a_cut_reply_still_stops_the_job(
    network: Callable[..., Net],
) -> None:
    body = json.dumps(gemini_reply({"text": f"see {GROQ_KEY}"})).encode()
    job = job_with(network((V4, GOOD)), raw(body[:-1], length(body)))
    assert job.ask(question()) == Ending(Status.STOPPED, "own_key")
    assert job.usage.requests == 1


PART = json.dumps({"error": f"see {GROQ_KEY}"}).encode()


@pytest.mark.parametrize("provider", ["gemini", "groq", "openrouter"])
@pytest.mark.parametrize("status", ["200 OK", "500 No"])
@pytest.mark.parametrize(
    "error", [ConnectionResetError(), TimeoutError(), ValueError()]
)
def test_an_own_key_stops_the_job_however_the_reply_ends(
    network: Callable[..., Net], provider: str, status: str, error: Exception
) -> None:
    part = raw(PART, "Content-Length: 500", status=status)
    job = job_with(network((V4, GOOD)), Broken(part, error), provider=provider)
    assert job.ask(question()) == Ending(Status.STOPPED, "own_key")
    assert job.usage.requests == 1


def test_an_own_key_in_other_lost_replies(network: Callable[..., Net]) -> None:
    chunk = b"%x\r\n%s\r\n" % (len(PART), PART)
    in_header = raw(b"", f"Retry-After: {GROQ_KEY}", "Content-Length: 500")
    for reply in (
        raw(chunk, "Transfer-Encoding: chunked"),
        raw(PART + b" " * MAX_REPLY_BYTES),
        Broken(in_header, ConnectionResetError()),
    ):
        job = job_with(network((V4, GOOD)), reply)
        assert job.ask(question()) == Ending(Status.STOPPED, "own_key")


def test_the_part_that_came_before_the_time_was_over(
    network: Callable[..., Net],
) -> None:
    net, go = network((V4, GOOD)), threading.Event()
    net.reply = lambda host: Broken(raw(PART, "Content-Length: 500"), go)
    found = post(net, timeout=0.5)
    go.set()
    assert (found.lost, found.body) == (ErrorKind.TIMEOUT, PART)


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (ConnectionResetError(), ErrorKind.UNAVAILABLE),
        (TimeoutError(), ErrorKind.TIMEOUT),
    ],
)
def test_a_part_without_a_key_is_the_same_outage_as_before(
    network: Callable[..., Net], error: Exception, kind: ErrorKind
) -> None:
    # Even a part that looks complete is not used.
    lost = [Broken(raw(BODY, "Content-Length: 5000"), error) for _ in range(2)]
    job = job_with(network((V4, GOOD)), *lost)
    assert job.ask(question()) == Ending(Status.UNAVAILABLE, f"gemini: {kind.value}")
    assert job.usage.requests == 2


def test_a_lost_reply_is_no_answer_of_the_service(network: Callable[..., Net]) -> None:
    """With a status, the end of the job's own time would be called an outage."""
    net = network((V4, GOOD))
    net.reply = lambda host: Broken(raw(BODY, "Content-Length: 5000"), TimeoutError())
    (provider,) = providers_for(ALL_KEYS, ("gemini",))
    with pytest.raises(ProviderError) as caught:
        complete(provider, ask(GEMINI.model), AiUsage())
    assert (caught.value.kind, caught.value.status) == (ErrorKind.TIMEOUT, None)


def test_a_retry_after_a_cut_can_still_answer(network: Callable[..., Net]) -> None:
    net = network((V4, GOOD))
    job = job_with(net, raw(BODY[:-9], length(BODY)), raw(BODY, length(BODY)))
    assert job.ask(question()).answered == GEMINI.model.name
    assert job.usage.requests == 2 and job.comparison == "counted"
    # The model did nothing wrong, so it is told nothing about its form.
    first, second = (item.partition(b"\r\n\r\n")[2] for item in net.sent)
    assert first == second


def test_only_the_model_itself_can_be_truncated(network: Callable[..., Net]) -> None:
    full = json.dumps(gemini_reply(DONE, finish="MAX_TOKENS")).encode()
    job = job_with(network((V4, GOOD)), raw(full, length(full)))
    assert job.ask(question()) == Ending(Status.STOPPED, "truncated")
    assert wrong_answer("truncated")
    # The same reply, but cut by the connection, says nothing about the model.
    cut = raw(full[:-1], length(full))
    job = job_with(network((V4, GOOD)), cut, cut)
    assert job.ask(question()).reason == "gemini: unavailable"
