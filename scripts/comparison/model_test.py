"""Test whether the fixed model answers reliably, before the comparison is frozen.

20 requests with made-up tasks, one every 30 seconds and without a retry. The tasks have
the real prompt, tools and size, because the product itself writes them. An answer counts
if it is in time, from the right model and has a valid tool call. Whether a suggestion is
good is never checked, so nobody can choose a model because of its repairs.
"""

import json
import math
import signal
import threading
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep, time
from typing import Any, Self

from reproproof.ai_agent import AiAgent
from reproproof.ai_failover import AiJob, Breaker, Mode
from reproproof.ai_gemini import GeminiProvider
from reproproof.ai_groq import GroqProvider
from reproproof.ai_http import Sender
from reproproof.ai_provider import (
    MAX_REQUESTS,
    MAX_TOKENS,
    AiLimits,
    AiUsage,
    ErrorKind,
    KeyRing,
    LimitReached,
    LiveProvider,
    OwnKeyFound,
    ProviderError,
    RawReply,
    Request,
    complete,
)
from reproproof.ai_settings import GEMINI, GEMINI_31, GROQ, FreeLimits, ProviderSettings
from reproproof.classifier import classify
from reproproof.contracts import EnvironmentProfile, TargetSpec
from reproproof.environment import CommandResult, probe_target
from reproproof.python_index import INDEX_TIMEOUT, Distribution, Release
from reproproof.search_loop import RunResult, read_log, search_repair
from scripts.comparison.counter import RequestCounter
from scripts.comparison.private import Stop, parse, save

# The fixed order of the replacements. It never changes because of a result.
MODELS = (GEMINI, GEMINI_31, GROQ)
REQUESTS = 20
NEEDED = 19
EVERY_SECONDS = 30.0
ANSWER_SECONDS = 60.0
REPEAT_AFTER = 60 * 60.0
TESTS_FOR_EACH_MODEL = 2
# The pilot: 24 jobs that can use the AI.
PILOT_JOBS = 24
PILOT_DAYS = 2
LONGEST_WAIT_MINUTES = 1
ANSWERED, TOO_LATE = "answered", "too late"
# The user must decide about these. They say nothing about how reliable the model is.
HARD_STOPS = frozenset(
    {
        ErrorKind.PAYMENT_REQUIRED.value,
        ErrorKind.OWN_KEY.value,
        ErrorKind.AUTHENTICATION.value,
    }
)
# Only these can come from the connection. Any other one was an answer of the provider.
# A wrong certificate is "unknown".
MAYBE_NETWORK = frozenset(
    {
        ErrorKind.TIMEOUT.value,
        ErrorKind.UNAVAILABLE.value,
        ErrorKind.UNKNOWN.value,
        TOO_LATE,
    }
)
PASSED, FAILED, NOT_COUNTED = "passed", "failed", "not counted"
INTERRUPTED, STOPPED = "interrupted", "stopped"
# The program ended between a request and the saving of its answer, or before it could
# check whether bad answers came from the connection.
OPEN = "open request"


def limits_are_enough(limits: FreeLimits) -> bool:
    """Whether the free limits allow the pilot, by the rule that was fixed in advance."""
    requests, tokens = PILOT_JOBS * MAX_REQUESTS, PILOT_JOBS * MAX_TOKENS
    a_day, a_minute = limits.tokens_per_day, limits.tokens_per_minute
    minutes = max(
        math.ceil(MAX_REQUESTS / limits.requests_per_minute),
        1 if a_minute is None else math.ceil(MAX_TOKENS / a_minute),
    )
    return (
        limits.requests_per_day * PILOT_DAYS >= requests
        and (a_day is None or a_day * PILOT_DAYS >= tokens)
        # The first minute needs no waiting.
        and minutes - 1 <= LONGEST_WAIT_MINUTES
    )


# The made-up tasks

TARGET = TargetSpec(os="linux", cpu="arm64", runtime="python 3.12", abi="any")
IMAGE = "python@sha256:" + "0" * 64
FIRST = [
    "amber",
    "birch",
    "cobalt",
    "dune",
    "ember",
    "fjord",
    "garnet",
    "harbor",
    "indigo",
    "juniper",
]
SECOND = ("lattice-kit", "ledger-tools")
OBSERVED = {
    "machine": "aarch64",
    "uname": {
        "system": "Linux",
        "release": "test",
        "version": "test",
        "machine": "aarch64",
    },
    "implementation": "CPython",
    "version_info": [3, 12, 16, "final", 0],
    "pointer_bits": 64,
    "soabi": "cpython-312-aarch64-linux-gnu",
    "ext_suffix": ".cpython-312-aarch64-linux-gnu.so",
    "libc": {"name": "glibc", "version": "2.41"},
    "platform_tags": ["linux_aarch64"],
}


@dataclass(frozen=True)
class Task:
    package: str
    pin: str
    versions: tuple[str, ...]

    @property
    def manifest(self) -> str:
        return f"{self.package}=={self.pin}\npytest==9.2.0\n"

    @property
    def log(self) -> bytes:
        listed = ", ".join(self.versions)
        wanted = f"{self.package}=={self.pin}"
        return (
            "ERROR: Could not find a version that satisfies the requirement "
            f"{wanted} (from versions: {listed})\n"
            f"ERROR: No matching distribution found for {wanted}\n"
        ).encode()

    def releases(
        self, package: str, *, timeout: float = INDEX_TIMEOUT
    ) -> tuple[Release, ...]:
        """Answer as the package index would. The pin has a file for another CPU only."""
        name = package.replace("-", "_")
        tag = "cp312-cp312-manylinux_2_17_"
        return (
            Release(self.pin, (Distribution(f"{name}-{self.pin}-{tag}x86_64.whl"),)),
            *(
                Release(item, (Distribution(f"{name}-{item}-{tag}aarch64.whl"),))
                for item in self.versions
            ),
        )


def tasks() -> list[Task]:
    """Return 20 different tasks. Each has more versions than the shared list shows."""
    names = [f"{first}-{second}" for second in SECOND for first in FIRST]
    return [
        Task(
            name,
            f"{major}.4.0",
            tuple(
                f"{major + step}.{minor}.{patch}"
                for step in (0, 1)
                for minor in (3, 5, 6, 7, 8)
                for patch in (0, 1, 2)
            ),
        )
        for major, name in enumerate(names, 1)
    ]


def _profile() -> EnvironmentProfile:
    """Return the facts of the pinned image, as a probe reports them."""

    def docker(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        output = {"image": b"null", "version": b"linux/arm64"}.get(
            argv[1], json.dumps(OBSERVED).encode()
        )
        return CommandResult(0, output)

    return probe_target(docker, IMAGE, TARGET)


class _Caught(LiveProvider):
    """Keep the first question of the product, and send nothing."""

    def __init__(self, settings: ProviderSettings, keys: KeyRing) -> None:
        self.name = settings.model.provider
        self.own_keys = keys
        self.tokens_per_minute = settings.limits.tokens_per_minute
        self.request: Request | None = None

    def send(self, request: Request) -> RawReply:
        self.request = request
        # This ends the search at once, without a retry.
        raise ProviderError(ErrorKind.REFUSED)


def question(task: Task, settings: ProviderSettings, keys: KeyRing) -> Request:
    """Let the product write its first question about this task."""
    caught = _Caught(settings, keys)
    evidence = read_log(classify(task.log, "python"), task.log)
    profile = _profile()
    job = AiJob(
        [caught],
        Breaker(),
        mode=Mode.FIXED,
        model=settings.model,
        seconds=ANSWER_SECONDS * 10,
    )

    def never(*_: object, **__: object) -> RunResult:
        raise AssertionError("The model test runs no install")

    search_repair(
        task.manifest,
        evidence,
        target=TARGET,
        profile=profile,
        allowed_edits=("requirements.txt",),
        run=never,
        propose=AiAgent(
            job,
            task,
            TARGET,
            read_log=lambda _: task.log,
            own_keys=keys,
            profile=profile,
        ),
        has_oracle=True,
    )
    if caught.request is None:
        raise RuntimeError("The product asked no question")
    return replace(caught.request, guard=None, timeout_seconds=ANSWER_SECONDS)


# One test


def provider(settings: ProviderSettings, keys: KeyRing, send: Sender) -> LiveProvider:
    if settings.model.provider == GEMINI.model.provider:
        return GeminiProvider(keys, send, settings)
    return GroqProvider(keys, send)


def ask(
    asked: LiveProvider, request: Request, now: Callable[[], float]
) -> dict[str, object]:
    """Send one request and say whether the answer counts. No text is kept."""
    usage, begun = AiUsage(AiLimits(max_requests=1)), now()
    try:
        reply = complete(asked, request, usage)
    except ProviderError as error:
        outcome = error.kind.value
    except OwnKeyFound:
        outcome = ErrorKind.OWN_KEY.value
    except LimitReached as reached:
        outcome = reached.limit.value
    else:
        outcome = ANSWERED if reply.message.calls else "no tool call"
    seconds = now() - begun
    if outcome == ANSWERED and seconds > ANSWER_SECONDS:
        outcome = TOO_LATE
    return {
        "counts": outcome == ANSWERED,
        "outcome": outcome,
        "seconds": round(seconds, 3),
        "usage": usage.records[-1].record() if usage.records else None,
    }


class _Hold:
    """Let Ctrl-C wait until the current request and its answer are saved.

    Otherwise a payment demand could get lost between the answer and the file.
    """

    def __init__(self) -> None:
        self.pressed = False
        self._also: Callable[[], None] | None = None
        # Python allows this only in the main thread. Ctrl-C arrives only there, too.
        self._usable = threading.current_thread() is threading.main_thread()
        self._before: Any = None

    def _note(self, *_: object) -> None:
        self.pressed = True
        if self._also is not None:
            self._also()

    @contextmanager
    def passing_on(self, also: Callable[[], None]) -> Iterator[None]:
        """Also call this at Ctrl-C. One that was pressed before stops at once."""
        self._also = also
        try:
            if self.pressed:
                raise KeyboardInterrupt
            yield
        finally:
            self._also = None

    def __enter__(self) -> Self:
        if self._usable:
            self._before = signal.signal(signal.SIGINT, self._note)
        return self

    def __exit__(self, *_: object) -> None:
        if self._usable:
            signal.signal(signal.SIGINT, self._before)

    @contextmanager
    def open(self) -> Iterator[None]:
        """Let Ctrl-C work at once again, also one that was pressed before."""
        if self.pressed:
            raise KeyboardInterrupt
        self.__exit__()
        try:
            yield
        finally:
            self.__enter__()


@dataclass
class ModelTest:
    settings: ProviderSettings
    keys: KeyRing
    counter: RequestCounter
    send: Sender
    # Whether the connection to the provider works, by the check before a batch.
    network_works: Callable[[], bool]
    folder: Path
    say: Callable[[str], None] = print
    now: Callable[[], float] = monotonic
    clock: Callable[[], float] = time
    pause: Callable[[float], None] = sleep

    def _save(
        self,
        answers: list[dict[str, object]],
        result: str | None,
        asking: int | None = None,
    ) -> None:
        save(
            self.folder / "result.json",
            {
                "model": self.settings.model.name,
                "result": result,
                # The request whose answer is not saved yet.
                "asking": asking,
                "saved_utc": datetime.now(UTC).isoformat(),
                "saved": self.clock(),
                "requests": REQUESTS,
                "needed": NEEDED,
                "answers": answers,
            },
        )

    def run(self) -> str:
        """Run the test and return its result. Every answer is saved at once."""
        self.say("Ctrl-C stops the test after the current request")
        with _Hold() as hold:
            return self._run(hold)

    def _run(self, hold: _Hold) -> str:
        requests = [question(task, self.settings, self.keys) for task in tasks()]
        asked = provider(self.settings, self.keys, self.counter.counting(self.send))
        answers: list[dict[str, object]] = []
        # Saved before the first request, so that a stopped test cannot disappear.
        self._save(answers, None)
        interrupted = False
        try:
            for number, request in enumerate(requests, 1):
                # If the power fails now, nobody knows what the provider answered.
                self._save(answers, None, number)
                begun = self.now()
                answers.append({"number": number, **ask(asked, request, self.now)})
                self._save(answers, None)
                if self.counter.failed:
                    self._save(answers, STOPPED)
                    raise Stop("A request could not be counted, so it was not sent")
                self.say(f"Request {number} of {REQUESTS} is finished")
                if answers[-1]["outcome"] in HARD_STOPS:
                    self._save(answers, STOPPED)
                    return STOPPED
                if number < REQUESTS:
                    with hold.open():
                        self.pause(max(0.0, EVERY_SECONDS - (self.now() - begun)))
        except KeyboardInterrupt:
            interrupted = True
        result = self._result(answers, interrupted)
        self._save(answers, result)
        return result

    def _result(self, answers: list[dict[str, object]], interrupted: bool) -> str:
        if any(item["outcome"] in HARD_STOPS for item in answers):
            # The user must decide about it, whatever else happened.
            return STOPPED
        bad = [item["outcome"] for item in answers if not item["counts"]]
        if len(bad) > REQUESTS - NEEDED:
            # Stopping early must not hide a test that could not pass any more.
            works = self.network_works()
            surely = sum(item not in MAYBE_NETWORK for item in bad)
            # Enough bad answers that did arrive are the fault of the model.
            enough = surely > REQUESTS - NEEDED
            return FAILED if works or enough else NOT_COUNTED
        return INTERRUPTED if interrupted else PASSED


# Which model comes next


@dataclass(frozen=True)
class Standing:
    """What the saved tests say. Without a model the comparison waits."""

    settings: ProviderSettings | None
    passed: bool = False
    # Before this time, the test of this model may not be repeated.
    not_before: float = 0.0
    # The last test of this model ended with a problem that the user must decide about.
    stopped: bool = False
    # Its last answer or the reason of its bad answers is not known. The user decides.
    open: bool = False


def _result(value: dict[str, Any]) -> str:
    """Work the result out again, and refuse a file that disagrees with its answers."""
    answers, result = value["answers"], value["result"]
    if (value["requests"], value["needed"]) != (REQUESTS, NEEDED):
        raise ValueError("Another rule")
    if [item["number"] for item in answers] != list(range(1, len(answers) + 1)):
        raise ValueError("An answer is missing")
    if any(
        item["counts"] is not (item["outcome"] == ANSWERED)
        or (item["counts"] and not item["seconds"] <= ANSWER_SECONDS)
        for item in answers
    ):
        raise ValueError("An answer does not agree with itself")
    if value["asking"] is not None:
        if result is not None or value["asking"] != len(answers) + 1:
            raise ValueError("The open request does not fit")
        return OPEN
    bad = sum(not item["counts"] for item in answers)
    if any(item["outcome"] in HARD_STOPS for item in answers):
        possible = {STOPPED}
    elif bad > REQUESTS - NEEDED:
        possible = {FAILED, NOT_COUNTED, STOPPED}
    elif len(answers) == REQUESTS:
        possible = {PASSED, INTERRUPTED, STOPPED}
    else:
        possible = {INTERRUPTED, STOPPED}
    if result is None:
        # The program or the computer stopped. The same rule as for Ctrl-C, but nobody
        # could check the network. If that decides, the user is asked.
        if possible == {STOPPED}:
            return STOPPED
        if FAILED not in possible:
            return INTERRUPTED
        surely = sum(
            not item["counts"] and item["outcome"] not in MAYBE_NETWORK
            for item in answers
        )
        return FAILED if surely > REQUESTS - NEEDED else OPEN
    if result not in possible:
        raise ValueError("The result does not follow from the answers")
    return str(result)


def saved_tests(parent: Path) -> list[dict[str, object]]:
    """Read every test, oldest first."""
    found: list[dict[str, object]] = []
    for path in sorted(parent.glob("*/result.json")):
        try:
            value = parse(path.read_bytes())
            saved = float(value["saved"])
            if not math.isfinite(saved):
                raise ValueError("Not a time")
            found.append(
                {"model": str(value["model"]), "result": _result(value), "saved": saved}
            )
        except (OSError, ValueError, KeyError, TypeError):
            raise Stop("A saved model test cannot be read or was changed") from None
    return found


def standing(
    tests: Sequence[dict[str, object]], given_up: Collection[str] = ()
) -> Standing:
    """Apply the fixed order and the fixed rule to the saved tests.

    `given_up` names the models that the user gave up after the start of the jobs.
    """
    for settings in MODELS:
        if not limits_are_enough(settings.limits) or settings.model.name in given_up:
            continue
        own = [item for item in tests if item["model"] == settings.model.name]
        if any(item["result"] == PASSED for item in own):
            return Standing(settings, passed=True)
        failed = [item["saved"] for item in own if item["result"] == FAILED]
        if len(failed) < TESTS_FOR_EACH_MODEL:
            last = failed[-1] if failed else None
            return Standing(
                settings,
                not_before=last + REPEAT_AFTER if isinstance(last, float) else 0.0,
                stopped=bool(own) and own[-1]["result"] == STOPPED,
                open=bool(own) and own[-1]["result"] == OPEN,
            )
    return Standing(None)
