"""Payment demands, a refusal of the caller and the request headers, with parallel jobs.

The other jobs run in real threads, but in a fixed order: each one is started, stopped and
finished at a named place of the job under test. Nothing depends on timing.
"""

import random
import socket
import string
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from http.client import HTTPSConnection
from io import BufferedReader, RawIOBase
from typing import Any, cast

import pytest
from ai_wire import GEMINI_KEY, GROQ_KEY
from test_ai_adapters import FakeConnection
from test_ai_failover import (
    ALL_KEYS,
    GOOD,
    ORDER,
    World,
    actions,
    daily,
    http,
    needed,
    own_key,
    question,
)
from test_ai_openrouter import OPENROUTER_KEY

from reproproof import ai_failover
from reproproof.ai_failover import AiJob, Ending, Mode, Status, providers_for
from reproproof.ai_http import Answer, Target, head_lines, https_post
from reproproof.ai_provider import (
    AiUsage,
    ApiKey,
    ErrorKind,
    HeldBack,
    KeyRing,
    ProviderError,
    Reply,
    Request,
    complete,
)
from reproproof.ai_settings import PROVIDERS

PAYMENT = Ending(Status.STOPPED, "payment_required")
HELD = Ending(Status.STOPPED, "held_back_by_caller")


class Wire(RawIOBase):
    """The bytes of a reply, and then an error, an end or a wait."""

    def __init__(self, data: bytes, then: BaseException | threading.Event | None):
        self.data, self.then = data, then

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: object) -> int:
        assert isinstance(buffer, memoryview)
        if self.data:
            size = min(len(buffer), len(self.data))
            buffer[:size], self.data = self.data[:size], self.data[size:]
            return size
        if isinstance(self.then, threading.Event):
            self.then.wait(10)
        elif self.then is not None:
            raise self.then
        return 0


class Memory(HTTPSConnection):
    """The real class builds the request and reads the reply, but only in memory."""

    def __init__(self, wire: Wire) -> None:
        super().__init__("made-up.example.invalid")
        self.wire, self.data = wire, b""

    def connect(self) -> None:
        self.sock = cast(socket.socket, self)  # type: ignore[assignment]

    def sendall(self, data: bytes) -> None:
        self.data += data

    def makefile(self, *_: object, **__: object) -> BufferedReader:
        return BufferedReader(self.wire)

    def close(self) -> None:
        return


class Network:
    """Sends every request over the real sender, and keeps the bytes."""

    def __init__(
        self, reply: bytes, then: BaseException | threading.Event | None = None
    ) -> None:
        self.reply, self.then = reply, then
        self.order: list[str] = []
        self.connections: list[Memory] = []

    def sender(
        self, target: Target, key: ApiKey, body: bytes, timeout: float
    ) -> Answer:
        self.order.append(target.host)

        def connect(host: str, timeout: float) -> HTTPSConnection:
            del timeout
            connection = Memory(Wire(self.reply, self.then))
            connection.host = host
            self.connections.append(connection)
            return connection

        return https_post(target, key, body, timeout, connect)

    def job(self, world: World, name: str, mode: Mode = Mode.SWITCHING) -> AiJob:
        names = (name,) if mode is Mode.FIXED else ORDER[ORDER.index(name) :]
        return AiJob(
            providers_for(ALL_KEYS, names, self.sender),
            world.breaker,
            mode=mode,
            seconds=600,
            now=lambda: world.time,
            sleep=world.sleep,
        )


def elsewhere(action: Callable[[], Any]) -> Any:
    """Run something in another thread from start to end, and return its result."""
    found: list[object] = []
    thread = threading.Thread(target=lambda: found.append(action()))
    thread.start()
    thread.join(10)
    assert not thread.is_alive()
    (result,) = found
    return result


@contextmanager
def on_its_way(world: World, name: str) -> Iterator[Callable[[], object]]:
    """Another job has sent its request, and gets the reply when this is called."""
    sent, come = threading.Event(), threading.Event()
    found: list[object] = []

    def pause() -> None:
        sent.set()
        assert come.wait(10)

    world.meanwhile = pause
    job = world.job(name)
    thread = threading.Thread(target=lambda: found.append(job.ask(question())))
    thread.start()
    assert sent.wait(10)

    def finish() -> object:
        come.set()
        thread.join(10)
        assert not thread.is_alive()
        return found[0]

    yield finish
    finish()


def other(world: World, **scripts: object) -> World:
    """The services as another job sees them, with the same circuit breaker."""
    found = World(**scripts)  # type: ignore[arg-type]
    found.breaker = world.breaker
    return found


# 1. A payment demand stops everything as soon as its status arrives

START = b"HTTP/1.1 402 Payment Required\r\n"
BODY = START + b"Content-Length: 50\r\n\r\n"
REST: dict[str, tuple[bytes, BaseException | None]] = {
    "headers never come": (START, TimeoutError()),
    "closed after the status": (START, None),
    "headers cut off": (START + b"Content-Le", ConnectionResetError()),
    "headers unreadable": (START + b"\x00" * 70_000 + b"\r\n\r\n", None),
    "body never comes": (BODY, TimeoutError()),
    "body cut off": (BODY + b'{"error": {"co', None),
    "connection lost in the body": (BODY + b"{", ConnectionResetError()),
    "body unreadable": (BODY + b"\xff" * 50, None),
    "body complete": (BODY + b'{"error":{"code":402}}' + b" " * 28, None),
    "body names another error": (BODY + b'{"error":{"code":429}}' + b" " * 28, None),
}


@pytest.mark.parametrize("mode", list(Mode))
@pytest.mark.parametrize("rest", REST)
@pytest.mark.parametrize("name", ORDER)
def test_a_payment_demand_counts_without_the_rest(
    name: str, rest: str, mode: Mode
) -> None:
    world, network = World(), Network(*REST[rest])
    job = network.job(world, name, mode)
    assert job.ask(question()) == PAYMENT
    assert network.order == [PROVIDERS[name].host]
    assert world.slept == []
    assert actions(job) == [(name, "payment_required", "stop")]
    # The whole reservation stays counted.
    assert job.usage.requests == 1
    assert job.usage.tokens == needed(name, question())
    assert world.breaker.payment() == name
    # The job itself, and every later one, sends nothing more.
    assert job.ask(question()) == PAYMENT
    for later in ORDER:
        assert network.job(world, later).ask(question()) == PAYMENT
    assert len(network.order) == 1


@pytest.mark.parametrize("data", [START, BODY])
def test_the_demand_does_not_wait_for_the_rest(data: bytes) -> None:
    never = threading.Event()
    world, network = World(), Network(data, never)
    # The rest of the reply is still missing when the other job is already stopped.
    assert network.job(world, "gemini").ask(question()) == PAYMENT
    assert network.job(world, "groq").ask(question()) == PAYMENT
    assert not never.is_set()
    assert len(network.order) == 1
    never.set()


def test_nothing_is_read_after_a_demand_and_the_thread_ends() -> None:
    class Unreadable(FakeConnection):
        def read1(self, size: int) -> bytes:
            raise AssertionError(size)

    before = set(threading.enumerate())
    target = Target("api.example.invalid", "/x", "Authorization", "Bearer ")
    connections = [
        Unreadable(402, headers={"Retry-After": "1"}).open,
        lambda host, timeout: Memory(Wire(BODY, None)),
    ]
    for connect in connections:
        found = https_post(target, ApiKey(GROQ_KEY), b"{}", 5, connect)
        assert found == Answer(402, {}, b"")
    for thread in set(threading.enumerate()) - before:
        thread.join(5)
        assert not thread.is_alive()


def test_the_thread_of_a_late_demand_ends_too() -> None:
    come = threading.Event()

    class Late(Wire):
        def readinto(self, buffer: object) -> int:
            come.wait(10)
            return super().readinto(buffer)

    before = set(threading.enumerate())
    target = Target("api.example.invalid", "/x", "Authorization", "Bearer ")
    with pytest.raises(ProviderError) as caught:
        https_post(
            target,
            ApiKey(GROQ_KEY),
            b"{}",
            0.05,
            lambda host, timeout: Memory(Late(BODY, None)),
        )
    # Known limit: this demand comes after our own timeout, so it is not seen.
    assert caught.value.kind is ErrorKind.TIMEOUT
    left = set(threading.enumerate()) - before
    come.set()
    for thread in left:
        thread.join(5)
        assert not thread.is_alive()


def test_a_demand_that_nobody_waits_for_does_not_hold_the_thread() -> None:
    """As above, but the reply is certainly being read when our time is over."""
    reading, come = threading.Event(), threading.Event()

    class Late(Wire):
        def readinto(self, buffer: object) -> int:
            reading.set()
            come.wait(10)
            return super().readinto(buffer)

    before = set(threading.enumerate())
    target = Target("api.example.invalid", "/x", "Authorization", "Bearer ")
    with pytest.raises(ProviderError):
        https_post(
            target,
            ApiKey(GROQ_KEY),
            b"{}",
            2,
            lambda host, timeout: Memory(Late(BODY, None)),
        )
    assert reading.is_set()
    left = set(threading.enumerate()) - before
    come.set()
    assert left
    for thread in left:
        thread.join(5)
        assert not thread.is_alive()


def test_an_interim_answer_is_no_demand() -> None:
    reply = b"HTTP/1.1 100 Continue\r\n\r\n" + BODY
    world, network = World(), Network(reply, TimeoutError())
    assert network.job(world, "gemini").ask(question()) == PAYMENT
    ready = b"HTTP/1.1 503 Busy\r\nContent-Length: 3\r\n\r\n402"
    network = Network(ready)
    job = network.job(World(), "openrouter", Mode.FIXED)
    assert job.ask(question()) == Ending(Status.UNAVAILABLE, "openrouter: unavailable")


@pytest.mark.parametrize("mode", list(Mode))
@pytest.mark.parametrize("demanding", ORDER)
@pytest.mark.parametrize("name", ORDER)
@pytest.mark.parametrize("place", ["before", "prepared", "waiting"])
def test_no_parallel_job_sends_after_a_payment_demand(
    monkeypatch: pytest.MonkeyPatch, name: str, demanding: str, mode: Mode, place: str
) -> None:
    world = World(**{name: [http(name, 503), GOOD[name]]})
    network = Network(BODY, TimeoutError())

    def demand() -> None:
        assert (
            elsewhere(lambda: network.job(world, demanding).ask(question())) == PAYMENT
        )

    job = world.job(name, mode=mode)
    asked = 0
    if place == "before":
        demand()
    elif place == "prepared":
        real, done = ai_failover.complete, threading.Event()

        def prepared(provider: object, request: Request, usage: AiUsage) -> Reply:
            if not done.is_set():
                done.set()
                demand()
            return real(provider, request, usage)  # type: ignore[arg-type]

        monkeypatch.setattr(ai_failover, "complete", prepared)
    else:
        asked = 1

        def wait(seconds: float) -> None:
            world.time += seconds
            demand()

        job._sleep = wait
    ending = job.ask(question())
    assert world.order == [name] * asked
    assert job.usage.requests == asked
    assert len(network.order) == 1
    if mode is Mode.SWITCHING:
        assert ending == PAYMENT
        assert actions(job)[-1] == (demanding, "payment_required", "stop")
    else:
        assert isinstance(ending, Ending)
        assert ending.status is Status.UNAVAILABLE
        assert f"{demanding}: payment_required" in ending.reason
        assert job.comparison == "unavailable"
        assert not job.switched


# 2. The final reason stays the payment demand


@pytest.mark.parametrize("news", [own_key, daily])
def test_later_news_does_not_replace_a_payment_demand(
    monkeypatch: pytest.MonkeyPatch, news: Callable[[str], object]
) -> None:
    world = World(gemini=[http("gemini", 503, "61")])
    with on_its_way(other(world, gemini=[news("gemini")]), "gemini") as arrive:
        network = Network(BODY, TimeoutError())
        world.meanwhile = lambda: elsewhere(
            lambda: network.job(world, "groq").ask(question())
        )
        job = world.job()
        real = job._ask

        def then_the_news(request: Request) -> Reply | Ending:
            # The job knows its ending, and the other reply comes just before the end.
            ending = real(request)
            arrive()
            return ending

        monkeypatch.setattr(job, "_ask", then_the_news)
        assert job.ask(question()) == PAYMENT
    block = world.breaker.block("gemini")
    assert block is not None
    assert block.seconds is None
    assert actions(job) == [
        ("gemini", "unavailable", "stop"),
        ("groq", "payment_required", "stop"),
    ]
    assert job.record()["reason"] == "payment_required"


def test_a_payment_demand_replaces_an_own_key() -> None:
    world = World(gemini=[own_key("gemini")])
    world.meanwhile = lambda: elsewhere(
        lambda: other(world, groq=[http("groq", 402)]).job("groq").ask(question())
    )
    job = world.job()
    assert job.ask(question()) == PAYMENT
    assert world.order == ["gemini"]


# 3. A refusal of the caller


@pytest.mark.parametrize("mode", list(Mode))
@pytest.mark.parametrize(
    ("news", "ending"),
    [
        (None, HELD),
        (daily, HELD),
        (lambda name: http(name, 401), HELD),
        (own_key, HELD),
        (lambda name: http(name, 402), PAYMENT),
    ],
)
def test_no_news_overrides_a_refusal_of_the_caller(
    news: Callable[[str], object] | None, ending: Ending, mode: Mode
) -> None:
    world = World()
    asked: list[float] = []

    def guard() -> float:
        asked.append(world.time)
        if len(asked) > 1:
            return 5.0
        if news is not None:
            busy = other(world, gemini=[news("gemini")])
            elsewhere(lambda: busy.job("gemini").ask(question()))
        return 0.0

    names = ORDER if mode is Mode.SWITCHING else ("gemini",)
    job = world.job(*names, mode=mode)
    found = job.ask(replace(question(), guard=guard))
    if ending == PAYMENT and mode is Mode.FIXED:
        ending = Ending(Status.UNAVAILABLE, "gemini: payment_required")
    assert found == ending
    assert len(asked) == 1
    assert world.order == []
    assert (job.usage.requests, job.usage.tokens) == (0, 0)
    assert job.record()["tried_providers"] == []


def test_a_refusal_of_the_caller_changes_nothing_for_others() -> None:
    world = World()

    def refuse() -> float:
        raise HeldBack

    job = world.job()
    assert job.ask(replace(question(), guard=refuse)) == HELD
    assert job.record()["reason"] == "held_back_by_caller"
    assert job.steps == ()
    assert [world.breaker.block(name) for name in ORDER] == [None] * 3
    assert world.breaker.payment() is None
    assert isinstance(elsewhere(lambda: world.job().ask(question())), Reply)
    assert world.order == ["gemini"]


# 4. No key anywhere in the headers, and no normal request refused

OK = b"HTTP/1.1 503 Busy\r\nContent-Length: 0\r\n\r\n"
KEYS = {"gemini": GEMINI_KEY, "groq": GROQ_KEY, "openrouter": OPENROUTER_KEY}


@pytest.mark.parametrize("letters", [1, 9, 100, 539, 1_000, 5_000])
@pytest.mark.parametrize("name", ORDER)
def test_the_searched_lines_are_exactly_what_is_sent(name: str, letters: int) -> None:
    network = Network(OK)
    (provider,) = providers_for(ALL_KEYS, (name,), network.sender)
    request = replace(question("x" * letters), model=PROVIDERS[name].model)
    with pytest.raises(ProviderError) as caught:
        complete(provider, request, AiUsage())
    # It was sent, and the made-up service answered.
    assert caught.value.kind is ErrorKind.UNAVAILABLE
    (connection,) = network.connections
    head, _, body = connection.data.partition(b"\r\n\r\n")
    target = provider._target  # type: ignore[attr-defined]
    expected = head_lines(target, len(body))
    expected[-1] += KEYS[name]
    assert sorted(head.decode().split("\r\n")) == sorted(expected)
    assert connection.data.count(KEYS[name].encode()) == 1


def test_real_key_formats_are_never_refused_for_the_headers() -> None:
    chance = random.Random(22)

    def some(letters: str, count: int) -> str:
        return "".join(chance.choice(letters) for _ in range(count))

    mixed = string.ascii_letters + string.digits
    targets = [
        provider._target  # type: ignore[attr-defined]
        for provider in providers_for(ALL_KEYS)
    ]
    for _ in range(40):
        keys = KeyRing(
            {
                "gemini": ApiKey("AI" + "za" + some(mixed + "-_", 35)),
                "groq": ApiKey("gs" + "k_" + some(mixed, 52)),
                "openrouter": ApiKey("sk-" + "or-v1-" + some("0123456789abcdef", 64)),
            }
        )
        for target in targets:
            for length in (1, 539, 1_024, 99_999, 4_000_000, chance.randrange(10**6)):
                assert not any(keys.found_in(x) for x in head_lines(target, length))


@pytest.mark.parametrize("name", ORDER)
def test_a_key_like_a_header_is_refused_and_only_its_place_is_named(name: str) -> None:
    request = replace(question(), model=PROVIDERS[name].model)
    first = Network(OK)
    (provider,) = providers_for(ALL_KEYS, (name,), first.sender)
    with pytest.raises(ProviderError):
        complete(provider, request, AiUsage())
    length = len(first.connections[0].data.partition(b"\r\n\r\n")[2])
    host = PROVIDERS[name].host
    for value in (
        # Only the length itself makes this one match.
        f"entLength{length}xQ7Zv0Bm",
        f"Host:{host}+xQ7Zv0Bm",
        "Content-Type:application/json",
        "User-Agent:ReproProof+xQ7Zv0Bm",
    ):
        network = Network(OK)
        keys = KeyRing({name: ApiKey(value)})
        (provider,) = providers_for(keys, sender=network.sender)
        usage = AiUsage()
        with pytest.raises(ProviderError) as caught:
            complete(provider, request, usage)
        assert network.order == []
        assert str(caught.value) == "AI provider error: own_key in the request headers"
        assert usage.records[0].possible_keys == ("request headers",)
        assert not keys.found_in(f"{caught.value!r} {vars(caught.value)}")
        assert not keys.found_in(repr(usage.record()))


def test_a_key_in_our_own_field_names_is_found_in_the_body() -> None:
    network = Network(OK)
    keys = KeyRing({"gemini": ApiKey("functionDeclarations")})
    (provider,) = providers_for(keys, sender=network.sender)
    usage = AiUsage()
    with pytest.raises(ProviderError) as caught:
        complete(provider, question(), usage)
    assert network.order == []
    assert str(caught.value) == "AI provider error: own_key in the request body"
    assert usage.records[0].possible_keys == ("request body",)


# Recorded only: other errors without the rest are read as before


@pytest.mark.parametrize("status", [401, 403, 404])
@pytest.mark.parametrize("name", ORDER)
@pytest.mark.parametrize(
    ("rest", "then", "problem"),
    [
        (b"", TimeoutError(), "timeout"),
        (b"Content-Length: 50\r\n\r\n", TimeoutError(), "timeout"),
        (b"Content-Length: 50\r\n\r\n", ConnectionResetError(), "unavailable"),
        # A body that ends too early is read as far as it came, so the status counts.
        (b"Content-Length: 50\r\n\r\n{", None, None),
    ],
)
def test_other_errors_without_the_rest(
    name: str, status: int, rest: bytes, then: BaseException | None, problem: str | None
) -> None:
    network = Network(b"HTTP/1.1 %d Error\r\n" % status + rest, then)
    job = network.job(World(), name, Mode.FIXED)
    job.ask(question())
    kind = "model_unavailable" if status == 404 else "authentication"
    if problem is None:
        assert actions(job) == [(name, kind, "give_up")]
    else:
        assert actions(job) == [(name, problem, "retry"), (name, problem, "give_up")]
