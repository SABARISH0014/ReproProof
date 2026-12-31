"""Tests for the model of the comparison: its setting, the counter and the model test.

All services, keys, clocks and package names are fake.
"""

import json
import os
import signal
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from ai_wire import (
    GEMINI_KEY,
    GROQ_KEY,
    Service,
    Step,
    answer,
    gemini_reply,
)
from test_ai_agent import fix, listing, turn
from test_ai_failover import http, other_model, own_key, question
from test_ai_openrouter import ALL_KEYS, OPENROUTER_KEY

from reproproof.ai_agent import OFFERED, OUTPUT_TOKENS, SYSTEM
from reproproof.ai_failover import AiJob, Breaker, Mode, providers_for
from reproproof.ai_gemini import GeminiProvider
from reproproof.ai_http import Answer, Target
from reproproof.ai_provider import (
    ApiKey,
    ErrorKind,
    Interrupted,
    ModelId,
    ProviderError,
    Reply,
)
from reproproof.ai_settings import GEMINI, GEMINI_31, GROQ, PROVIDERS, FreeLimits
from reproproof.environment import CommandResult
from scripts import run_comparison
from scripts.comparison import model_test, private
from scripts.comparison.check import Checker, Computer, Line
from scripts.comparison.counter import RequestCounter
from scripts.comparison.model_test import (
    FAILED,
    INTERRUPTED,
    NOT_COUNTED,
    OPEN,
    PASSED,
    STOPPED,
    ModelTest,
    Standing,
    saved_tests,
    standing,
    tasks,
)
from scripts.comparison.private import Stop
from scripts.measure_harder_cases import MeasuringStopped

GOOD = turn(fix("1.5.0", "alpha"))
MODEL = ModelId("gemini", "made-up")


# Written out, so that a wrong length in the code is noticed.
DAY = 86_400.0


class Clock:
    def __init__(self) -> None:
        self.time = 1_000_000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.time += seconds


# The setting of the replacement model


def replaced(model: str = GEMINI_31.model.name) -> Step:
    return answer(200, gemini_reply({"text": "Done."}, model=model))


def fixed_job(service: Service, **options: Any) -> AiJob:
    settings: dict[str, Any] = {
        "mode": Mode.FIXED,
        "model": GEMINI_31.model,
        "seconds": 60,
        **options,
    }
    return AiJob([GeminiProvider(ALL_KEYS, service, GEMINI_31)], Breaker(), **settings)


def test_a_fixed_job_can_use_the_replacement_model() -> None:
    service = Service(replaced())
    job = fixed_job(service)
    reply = job.ask(question())
    assert isinstance(reply, Reply)
    assert (reply.requested, reply.answered) == (GEMINI_31.model, GEMINI_31.model.name)
    (target,) = service.targets
    assert target.path == "/v1beta/models/gemini-3.1-flash-lite:generateContent"


def test_only_a_fixed_job_can_name_its_model() -> None:
    service = Service(replaced())
    for options in ({"mode": Mode.SWITCHING}, {"model": GROQ.model}):
        with pytest.raises(ValueError, match="one fixed model"):
            fixed_job(service, **options)
    with pytest.raises(ValueError, match="another provider"):
        GeminiProvider(ALL_KEYS, service, GROQ)


def test_an_answer_of_the_usual_model_is_refused_there() -> None:
    job = fixed_job(Service(replaced(GEMINI.model.name)))
    assert not isinstance(job.ask(question()), Reply)
    assert job.ending is not None and job.ending.reason == "model_mismatch"


def test_normal_use_sends_the_same_bytes_as_before() -> None:
    """The adapter with its default, the settings and a switching job stay the same."""
    assert "gemini-3.1-flash-lite" not in str(PROVIDERS)
    sent: list[tuple[Target, bytes]] = []

    def send(target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
        sent.append((target, body))
        found = replaced(GEMINI.model.name)
        assert isinstance(found, Answer)
        return found

    (usual,) = providers_for(ALL_KEYS, ("gemini",), send)
    for mode in Mode:
        AiJob([usual], Breaker(), mode=mode, seconds=60).ask(question())
    assert sent[0] == sent[1]
    target, body = sent[0]
    assert target == Target(
        "generativelanguage.googleapis.com",
        "/v1beta/models/gemini-3.5-flash-lite:generateContent",
        "x-goog-api-key",
    )
    assert (
        body
        == json.dumps(
            {
                "contents": [{"role": "user", "parts": [{"text": "Look up alpha."}]}],
                "generationConfig": {"maxOutputTokens": 512},
                "systemInstruction": {"parts": [{"text": "You help."}]},
                "tools": json.loads(body)["tools"],
                "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
            }
        ).encode()
    )


# The counter


def counter(home: Path, clock: Clock, model: ModelId = MODEL) -> RequestCounter:
    return RequestCounter(home, model, now=clock)


def test_a_request_is_saved_before_it_is_sent(tmp_path: Path) -> None:
    clock = Clock()
    mine = counter(tmp_path, clock)
    seen = []

    def crash(target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
        seen.append(counter(tmp_path, clock).used())
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        mine.counting(crash)(Target("h", "/", "k"), ApiKey(GEMINI_KEY), b"", 1)
    assert seen == [1] and counter(tmp_path, clock).used() == 1


def test_a_request_that_cannot_be_saved_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.comparison import counter as module

    mine, sent = counter(tmp_path, Clock()), []

    def full(path: Path, value: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(module, "save", full)

    def send(*arguments: object) -> Answer:
        sent.append(arguments)
        return Answer(200, {}, b"")

    with pytest.raises(OSError):
        mine.counting(send)(Target("h", "/", "k"), ApiKey(GEMINI_KEY), b"", 1)
    assert not sent and mine.failed


def test_the_last_24_hours_count_and_not_the_calendar_day(tmp_path: Path) -> None:
    clock = Clock()
    mine = counter(tmp_path, clock)
    mine.raise_to(3)
    clock.time += DAY - 1
    assert mine.used() == 3
    clock.time += 1
    assert mine.used() == 0
    # A clock that was set back must not free anything.
    mine.raise_to(2)
    clock.time -= 10 * DAY
    assert mine.used() == 5


def test_the_higher_number_is_used(tmp_path: Path) -> None:
    clock = Clock()
    mine = counter(tmp_path, clock)
    mine.raise_to(5)
    mine.raise_to(3)
    assert mine.used() == 5
    mine.raise_to(9)
    assert mine.used() == counter(tmp_path, clock).used() == 9
    with pytest.raises(ValueError):
        mine.raise_to(-1)


def send_some(mine: RequestCounter, number: int) -> None:
    send = mine.counting(lambda *_: Answer(200, {}, b""))
    for _ in range(number):
        send(Target("h", "/", "k"), ApiKey(GEMINI_KEY), b"", 1)


def test_a_lower_typed_number_is_not_forgotten_with_our_old_requests(
    tmp_path: Path,
) -> None:
    clock = Clock()
    mine = counter(tmp_path, clock)
    send_some(mine, 50)
    clock.time += 23 * 3_600
    mine.raise_to(30)
    assert mine.used() == 50
    clock.time += 3_600
    assert mine.used() == counter(tmp_path, clock).used() == 30
    clock.time += 23 * 3_600
    assert mine.used() == 0


def test_a_typed_number_never_moves_a_request_to_an_earlier_time(
    tmp_path: Path,
) -> None:
    clock = Clock()
    mine = counter(tmp_path, clock)
    send_some(mine, 1)
    clock.time -= 10 * DAY
    mine.raise_to(1)
    clock.time += 10 * DAY
    assert mine.used() == 1


def test_exactly_eight_requests_left_are_enough(tmp_path: Path) -> None:
    clock = Clock()
    mine = counter(tmp_path, clock)
    limits = {"a_day": 50, "a_minute": 15}
    send_some(mine, 40)
    clock.time += 100
    send_some(mine, 2)
    clock.time += 100
    assert mine.seconds_until(8, **limits) == 0
    send_some(mine, 1)
    clock.time += 100
    # One of the 40 oldest must be over, 300 seconds after they were counted.
    wait = mine.seconds_until(8, **limits)
    assert wait == DAY - 300
    clock.time += wait
    assert mine.seconds_until(8, **limits) == 0


def test_at_most_seven_requests_in_the_last_minute(tmp_path: Path) -> None:
    clock = Clock()
    mine = counter(tmp_path, clock)
    limits = {"a_day": 500, "a_minute": 15}
    send_some(mine, 7)
    assert mine.seconds_until(8, **limits) == 0
    clock.time += 10
    send_some(mine, 1)
    assert mine.seconds_until(8, **limits) == 50
    clock.time += 50
    assert mine.seconds_until(8, **limits) == 0
    with pytest.raises(Stop):
        mine.seconds_until(16, **limits)


def test_every_model_has_a_count_of_its_own(tmp_path: Path) -> None:
    clock = Clock()
    for number, settings in enumerate((GEMINI, GEMINI_31, GROQ), 1):
        counter(tmp_path, clock, settings.model).raise_to(number)
    for number, settings in enumerate((GEMINI, GEMINI_31, GROQ), 1):
        assert counter(tmp_path, clock, settings.model).used() == number


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        '{"model": "x", "times": []}',
        "{}",
        '{"model": "made-up", "times": [NaN]}',
        '{"model": "made-up", "times": [1], "times": []}',
    ],
)
def test_a_damaged_count_stops_and_is_never_zero(tmp_path: Path, text: str) -> None:
    counter(tmp_path, Clock()).raise_to(1)
    (path,) = (tmp_path / "requests").iterdir()
    path.write_text(text)
    with pytest.raises(Stop):
        counter(tmp_path, Clock())


# The made-up tasks


def test_the_questions_have_the_real_prompt_tools_and_size() -> None:
    known = {
        path.parent.name.split("-")[1] for path in Path("benchmarks").rglob("case.json")
    }
    questions = [model_test.question(task, GEMINI_31, ALL_KEYS) for task in tasks()]
    assert len(questions) == len({item.messages for item in questions}) == 20
    for item in questions:
        assert (item.system, item.tools) == (SYSTEM, OFFERED)
        assert (item.max_output_tokens, item.timeout_seconds) == (OUTPUT_TOKENS, 60)
        assert item.model == GEMINI_31.model
        (message,) = item.messages
        facts = json.loads(message.text)  # type: ignore[union-attr]
        (package,) = facts["packages"]
        assert not known & set(package["name"].split("-"))
        (shown,) = facts["versions"]
        assert len(shown["with_wheel"]) == 18


# The model test


class Test:
    """One model test with a fake service, network and clock."""

    __test__ = False

    def __init__(self, tmp_path: Path, *script: Step, network: bool = True) -> None:
        self.clock = Clock()
        self.service = Service(*script)
        self.started: list[float] = []
        self.takes = 1.0
        self.checked = 0
        self.network = network
        self.said: list[str] = []
        self.parent = tmp_path / "tests"
        self.counter = counter(tmp_path, self.clock, GEMINI.model)
        self.test = ModelTest(
            GEMINI,
            ALL_KEYS,
            self.counter,
            self.send,
            self.works,
            self.parent / "one",
            say=self.said.append,
            now=self.clock,
            clock=self.clock,
            pause=self.clock.sleep,
        )

    def send(self, target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
        self.started.append(self.clock.time)
        self.clock.time += self.takes
        return self.service(target, key, body, timeout)

    def works(self) -> bool:
        self.checked += 1
        return self.network

    @property
    def saved(self) -> Any:
        return json.loads((self.parent / "one" / "result.json").read_bytes())


BAD: list[Step] = [
    http("gemini", 429),
    http("gemini", 503),
    TimeoutError(),
    turn({"text": "Nothing helps."}),
    turn(fix("1.5.0") | {"functionCall": {"name": "other", "args": {}}}),
    other_model("gemini"),
    http("gemini", 404),
    http("gemini", 400),
]


@pytest.mark.parametrize("bad", BAD)
def test_nineteen_of_twenty_pass_and_eighteen_do_not(tmp_path: Path, bad: Step) -> None:
    passing = Test(tmp_path / "a", bad, *[GOOD] * 19)
    assert passing.test.run() == PASSED and passing.checked == 0
    assert len(passing.service.bodies) == passing.counter.used() == 20
    failing = Test(tmp_path / "b", *[GOOD] * 5, bad, *[GOOD] * 13, bad)
    assert failing.test.run() == FAILED and failing.checked == 1
    # Nothing is sent a second time.
    assert len(failing.service.bodies) == failing.counter.used() == 20
    assert [item["counts"] for item in failing.saved["answers"]].count(False) == 2


def test_a_listing_is_a_valid_tool_call(tmp_path: Path) -> None:
    assert Test(tmp_path, turn(listing("alpha"))).test.run() == PASSED


def test_the_requests_start_30_seconds_apart(tmp_path: Path) -> None:
    test = Test(tmp_path, GOOD)
    test.test.run()
    starts = test.started
    assert {b - a for a, b in pairwise(starts)} == {30}
    assert len(test.clock.slept) == 19


@pytest.mark.parametrize("bad", [turn({"text": "No."}), http("gemini", 429)])
def test_the_network_cannot_excuse_answers_that_arrived(
    tmp_path: Path, bad: Step
) -> None:
    test = Test(tmp_path / "a", bad, bad, GOOD, network=False)
    assert test.test.run() == FAILED
    # One of the two bad ones may come from the network, so nobody knows.
    mixed = Test(tmp_path / "b", bad, TimeoutError(), GOOD, network=False)
    assert mixed.test.run() == NOT_COUNTED


def test_an_answer_after_60_seconds_does_not_count(tmp_path: Path) -> None:
    test = Test(tmp_path, GOOD)
    test.takes = 60.0
    assert test.test.run() == PASSED
    late = Test(tmp_path / "late", GOOD)
    late.takes = 60.5
    assert late.test.run() == FAILED
    assert {item["outcome"] for item in late.saved["answers"]} == {"too late"}


def test_a_network_failure_does_not_count(tmp_path: Path) -> None:
    test = Test(tmp_path, TimeoutError(), network=False)
    assert test.test.run() == NOT_COUNTED


@pytest.mark.parametrize(
    "step", [http("gemini", 402), http("gemini", 401), own_key("gemini")]
)
def test_a_serious_problem_ends_the_test_at_once(tmp_path: Path, step: Step) -> None:
    test = Test(tmp_path, GOOD, step, GOOD)
    assert test.test.run() == STOPPED
    assert len(test.service.bodies) == 2
    text = json.dumps(test.saved)
    for key in (GEMINI_KEY, GROQ_KEY, OPENROUTER_KEY):
        assert key not in text


def test_nothing_of_an_answer_is_saved(tmp_path: Path) -> None:
    test = Test(tmp_path, turn({"text": "PRIVATE-WORDS"}, fix("1.5.0", "alpha-secret")))
    test.test.run()
    assert "PRIVATE-WORDS" not in json.dumps(test.saved)
    assert "alpha-secret" not in json.dumps(test.saved)


@pytest.mark.parametrize(
    ("steps", "result"),
    [
        ([GOOD, KeyboardInterrupt()], INTERRUPTED),
        ([http("gemini", 503), KeyboardInterrupt()], INTERRUPTED),
        # Stopping early cannot hide that the test had already failed.
        ([http("gemini", 503), http("gemini", 503), KeyboardInterrupt()], FAILED),
    ],
)
def test_an_interrupted_test_stays_visible(
    tmp_path: Path, steps: list[Step], result: str
) -> None:
    test = Test(tmp_path, *steps)
    assert test.test.run() == result
    assert [item["result"] for item in saved_tests(test.parent)] == [result]


def test_a_crash_is_read_like_an_interruption(tmp_path: Path) -> None:
    down, wrong = http("gemini", 503), turn({"text": "No."})
    cases: list[tuple[list[Step], str]] = [
        ([down], INTERRUPTED),
        # Nobody could check whether the connection was the reason.
        ([down, down], OPEN),
        ([down, wrong], OPEN),
        # These answers did arrive, so the model failed.
        ([wrong, wrong], FAILED),
    ]
    for number, (bad, result) in enumerate(cases):
        test = Test(tmp_path / str(number), *bad, GOOD)
        real = test.test._save

        def crash(answers: Any, found: str | None, asking: Any = None) -> None:
            real(answers, found, asking)  # noqa: B023
            if len(answers) == 5 and asking is None:
                raise SystemExit

        test.test._save = crash  # type: ignore[method-assign, assignment]
        with pytest.raises(SystemExit):
            test.test.run()
        assert [item["result"] for item in saved_tests(test.parent)] == [result]


def changed_receipt(tmp_path: Path, *script: Step, **changes: object) -> Path:
    test = Test(tmp_path, *script)
    test.test.run()
    path = test.parent / "one" / "result.json"
    path.write_text(json.dumps(test.saved | changes))
    return test.parent


def test_a_crash_after_a_payment_demand_needs_a_decision(tmp_path: Path) -> None:
    parent = changed_receipt(tmp_path, GOOD, http("gemini", 402), result=None)
    assert [item["result"] for item in saved_tests(parent)] == [STOPPED]


@pytest.mark.parametrize(
    ("script", "changes"),
    [
        ((http("gemini", 503), http("gemini", 503), GOOD), {"result": PASSED}),
        ((http("gemini", 503), http("gemini", 503), GOOD), {"result": INTERRUPTED}),
        ((GOOD, http("gemini", 402)), {"result": INTERRUPTED}),
        ((GOOD, KeyboardInterrupt()), {"result": PASSED}),
        ((GOOD,), {"result": FAILED}),
        ((GOOD,), {"needed": 18}),
        ((GOOD,), {"asking": 21}),
        ((GOOD, KeyboardInterrupt()), {"result": None, "asking": 7}),
        ((GOOD,), {"saved": float("nan")}),
        ((GOOD,), {"answers": [{"number": 2, "counts": True}]}),
    ],
)
def test_a_receipt_that_disagrees_with_its_answers_is_refused(
    tmp_path: Path, script: tuple[Step, ...], changes: dict[str, object]
) -> None:
    with pytest.raises(Stop, match="was changed"):
        saved_tests(changed_receipt(tmp_path, *script, **changes))


@pytest.mark.parametrize("change", [{"outcome": "timeout"}, {"seconds": 61.0}])
def test_an_answer_that_disagrees_with_itself_is_refused(
    tmp_path: Path, change: dict[str, object]
) -> None:
    test = Test(tmp_path, GOOD)
    test.test.run()
    saved = test.saved
    saved["answers"][4].update(change)
    (test.parent / "one" / "result.json").write_text(json.dumps(saved))
    with pytest.raises(Stop, match="was changed"):
        saved_tests(test.parent)


PAYMENT = http("gemini", 402)


@pytest.mark.parametrize("bad", [0, 1, 2])
@pytest.mark.parametrize("moment", ["asking", "before", "during", "after", "saying"])
def test_a_payment_demand_wins_over_ctrl_c_at_every_moment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str, bad: int
) -> None:
    """Every Ctrl-C here is a real signal, as the system sends it."""
    test = Test(tmp_path, *[http("gemini", 503)] * bad, PAYMENT)
    before = signal.getsignal(signal.SIGINT)
    pressed: list[str] = []

    def press(now: str) -> None:
        demanded = len(test.service.bodies) == bad + 1
        if now == moment and demanded and not pressed:
            pressed.append(now)
            signal.raise_signal(signal.SIGINT)

    real_save, real_write, real_send = test.test._save, os.replace, test.test.send

    def save(answers: Any, result: str | None, asking: Any = None) -> None:
        press("before")
        real_save(answers, result, asking)
        press("after")

    def replaced(old: Any, new: Any) -> None:
        press("during")
        real_write(old, new)

    def send(*arguments: Any) -> Answer:
        found = real_send(*arguments)
        press("asking")
        return found

    monkeypatch.setattr(test.test, "_save", save)
    monkeypatch.setattr(os, "replace", replaced)
    monkeypatch.setattr(test.test, "send", send)
    monkeypatch.setattr(test.test, "say", lambda text: press("saying"))
    assert test.test.run() == STOPPED and pressed == [moment]
    assert test.saved["result"] == STOPPED
    assert [item["result"] for item in saved_tests(test.parent)] == [STOPPED]
    assert len(test.service.bodies) == bad + 1
    # Ctrl-C works as before after the test.
    assert signal.getsignal(signal.SIGINT) is before


@pytest.mark.parametrize("result", [None, STOPPED])
def test_an_interruption_that_is_not_held_does_not_hide_it_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: str | None
) -> None:
    test = Test(tmp_path, PAYMENT)
    real = test.test._save
    raised: list[str | None] = []

    def save(answers: Any, found: str | None, asking: Any = None) -> None:
        real(answers, found, asking)
        if answers and found == result and not raised:
            raised.append(found)
            raise KeyboardInterrupt

    monkeypatch.setattr(test.test, "_save", save)
    assert test.test.run() == STOPPED and raised
    assert [item["result"] for item in saved_tests(test.parent)] == [STOPPED]


class PowerLoss(BaseException):
    """The program ends here. Nothing is saved after it."""


@pytest.mark.parametrize("answer", [GOOD, PAYMENT, http("gemini", 503)])
@pytest.mark.parametrize(
    ("moment", "result"),
    [
        # Nothing was sent, and the note was not saved.
        ("before the note", INTERRUPTED),
        ("before the request", OPEN),
        ("during the request", OPEN),
        ("before the answer is saved", OPEN),
    ],
)
def test_a_power_loss_around_a_request_leads_to_a_question(
    tmp_path: Path, moment: str, result: str, answer: Step
) -> None:
    run = Run(tmp_path, "yes", "0", "yes", "no", script=(GOOD, GOOD, answer))
    real_save, real_send = ModelTest._save, run.service

    def save(
        self: ModelTest, answers: Any, found: str | None, asking: int | None = None
    ) -> None:
        third = len(answers) == 2 and asking == 3
        if (moment == "before the note" and third) or (
            moment == "before the answer is saved" and len(answers) == 3
        ):
            raise PowerLoss
        real_save(self, answers, found, asking)
        if moment == "before the request" and third:
            raise PowerLoss

    def send(*arguments: Any) -> Answer:
        found = real_send(*arguments)
        if moment == "during the request" and len(real_send.bodies) == 3:
            raise PowerLoss
        return found

    with pytest.MonkeyPatch.context() as patch, pytest.raises((PowerLoss, Interrupted)):
        patch.setattr(ModelTest, "_save", save)
        run.command.sender = send
        run()
    tests = saved_tests(run.home / run_comparison.TESTS)
    assert [item["result"] for item in tests] == [result]
    sent = len(run.service.bodies)
    # "No" to the first question sends nothing, whichever question it is.
    assert run() == 1 and len(run.service.bodies) == sent
    asked = "page of the provider" in run.screen
    assert asked == (result == OPEN)
    if asked:
        for text in ("demand for payment", "key still valid", "requests does it show"):
            assert text in run.screen


def test_a_new_test_after_an_open_request_needs_a_yes(tmp_path: Path) -> None:
    run = Run(tmp_path, "yes", "yes", "0", "yes")
    old = Test(tmp_path / "old", GOOD)
    old.test.run()
    folder = run.home / run_comparison.TESTS / "20260101T000000Z-001"
    folder.mkdir(parents=True)
    # Also two bad answers before it give no automatic result.
    answers = old.saved["answers"][:2]
    for item in answers:
        item.update(counts=False, outcome="timeout")
    receipt = old.saved | {"answers": answers, "result": None, "asking": 3}
    (folder / "result.json").write_text(json.dumps(receipt))
    assert run() == 0 and "may a new test start" in run.questions[0]


def test_ctrl_c_during_a_request_or_a_pause_stops_the_test(tmp_path: Path) -> None:
    asking = Test(tmp_path / "a", GOOD)
    real = asking.test.send

    def send(*arguments: Any) -> Answer:
        signal.raise_signal(signal.SIGINT)
        return real(*arguments)

    asking.test.send = send
    assert asking.test.run() == INTERRUPTED
    # The answer of this request is kept, and no other one is sent.
    assert len(asking.saved["answers"]) == len(asking.service.bodies) == 1
    waiting = Test(tmp_path / "b", GOOD)
    waiting.test.pause = lambda seconds: signal.raise_signal(signal.SIGINT)
    assert waiting.test.run() == INTERRUPTED and len(waiting.service.bodies) == 1


def test_a_late_answer_or_a_wrong_certificate_can_be_the_network(
    tmp_path: Path,
) -> None:
    late = Test(tmp_path / "a", GOOD, network=False)
    late.takes = 60.5
    assert late.test.run() == NOT_COUNTED
    # The real sender reports a wrong certificate like this. Nothing was sent then.
    certificate = ProviderError(ErrorKind.UNKNOWN)
    unknown = Test(tmp_path / "b", certificate, network=False)
    assert unknown.test.run() == NOT_COUNTED
    assert {item["outcome"] for item in unknown.saved["answers"]} == {"unknown"}


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(13, "denied"),
        OSError(28, "disk full"),
        MeasuringStopped("private"),
        ValueError("private"),
        KeyboardInterrupt(),
    ],
    ids=lambda error: type(error).__name__,
)
@pytest.mark.parametrize(
    "target", ["requests", "checks", "model-test", "ipv4-fallbacks.json"]
)
def test_no_error_while_saving_shows_a_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    target: str,
) -> None:
    run = Run(tmp_path, "yes", "1", "yes")
    real, failed = private.write, []

    def fail(path: Path, data: bytes) -> None:
        if target in path.relative_to(tmp_path).parts:
            failed.append(path)
            if isinstance(error, OSError):
                raise type(error)(error.errno, error.strerror, str(path))
            raise type(error)(str(path))
        real(path, data)

    monkeypatch.setattr(private, "write", fail)
    assert run() == 1 and failed
    screen = capsys.readouterr()
    for text in (str(tmp_path), "private-keys", tmp_path.name):
        assert text not in run.screen + screen.out + screen.err


def test_a_missing_key_file_is_not_named(tmp_path: Path) -> None:
    run = Run(tmp_path, "yes", "1", "yes")
    (tmp_path / "private-keys.txt").unlink()
    assert run() == 1 and not run.service.bodies
    assert "private-keys" not in run.screen and str(tmp_path) not in run.screen


def test_a_request_that_was_not_counted_stops_the_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    test = Test(tmp_path, GOOD)
    monkeypatch.setattr(
        "scripts.comparison.counter.save",
        lambda path, value: (_ for _ in ()).throw(OSError()),
    )
    with pytest.raises(Stop, match="could not be counted"):
        test.test.run()
    assert not test.service.bodies


# The order of the models


def done(model: Any, result: str, saved: float = 0.0) -> dict[str, object]:
    return {"model": model.model.name, "result": result, "saved": saved}


def test_the_fixed_order_of_the_replacements() -> None:
    first, second = GEMINI, GEMINI_31
    assert standing([]) == Standing(first)
    once = [done(first, FAILED, 50.0)]
    assert standing(once) == Standing(first, not_before=3_650.0)
    for result in (NOT_COUNTED, INTERRUPTED):
        assert standing([done(first, result, 50.0)]) == Standing(first)
    assert standing([done(first, STOPPED)]) == Standing(first, stopped=True)
    twice = [*once, done(first, FAILED, 9_000.0)]
    assert standing(twice) == Standing(second)
    assert standing([*twice, done(second, PASSED)]) == Standing(second, passed=True)
    # Groq has too small limits, so nothing is left after both Gemini models.
    assert standing([*twice, *[done(second, FAILED)] * 2]) == Standing(None)


@pytest.mark.parametrize(
    ("changes", "enough"),
    [
        ({}, True),
        ({"requests_per_day": 96}, True),
        ({"requests_per_day": 95}, False),
        ({"tokens_per_day": 360_000}, True),
        ({"tokens_per_day": 359_999}, False),
        ({"tokens_per_minute": 15_000}, True),
        ({"tokens_per_minute": 14_999}, False),
        ({"requests_per_minute": 4}, True),
        ({"requests_per_minute": 3}, False),
        ({"tokens_per_minute": None}, True),
    ],
)
def test_when_free_limits_are_enough(changes: dict[str, Any], enough: bool) -> None:
    limits: FreeLimits = replace(GEMINI.limits, **changes)
    assert model_test.limits_are_enough(limits) is enough
    assert not model_test.limits_are_enough(GROQ.limits)


# The command


class Works(Checker):
    good, index_works = True, True

    def connection(self, ai_host: str) -> list[Line]:
        return [
            Line("IPv6 to pypi.org", self.index_works),
            Line(f"IPv4 to {ai_host}", self.good),
        ]


def no_docker(*arguments: object, **options: object) -> CommandResult:
    raise AssertionError("This command needs no Docker")


class Awake(Computer):
    def __init__(self) -> None:
        self.asked: list[bool] = []

    def stay_awake(self, wanted: bool) -> bool:
        self.asked.append(wanted)
        return True


class Run:
    def __init__(
        self, tmp_path: Path, *replies: str, script: tuple[Step, ...] = (GOOD,)
    ):
        self.home, self.output = tmp_path / "home", tmp_path / "output"
        self.home.mkdir()
        key_file = tmp_path / "private-keys.txt"
        key_file.write_text(
            f"GOOGLE_API_KEY={GEMINI_KEY}\nGROQ_API_KEY={GROQ_KEY}\n", "utf-8"
        )
        (self.home / private.SETTINGS).write_text(
            f"key_file = {key_file}\noutput = {self.output}\n", "utf-8"
        )
        self.service, self.said = Service(*script), []  # type: ignore[var-annotated]
        self.questions: list[str] = []
        waiting = iter(replies)
        self.clock = Clock()
        self.computer = Awake()

        def ask(text: str) -> str:
            self.questions.append(text)
            return next(waiting)

        self.checker = Works(no_docker, self.computer)
        self.command = run_comparison.Command(
            home=self.home,
            executor=no_docker,
            computer=self.computer,
            checker=self.checker,
            ask=ask,
            say=self.said.append,
            sender=self.service,
            clock=self.clock,
            pause=lambda seconds: None,
        )

    def __call__(self) -> int:
        return run_comparison.main(["model-test"], self.command)

    @property
    def screen(self) -> str:
        return "\n".join([*self.said, *self.questions])


def test_the_command_from_the_questions_to_the_result(tmp_path: Path) -> None:
    run = Run(tmp_path, "yes", "100", "yes")
    assert run() == 0, run.screen
    assert run.said[-1] == f"RESULT: {GEMINI.model.name}: passed"
    assert len(run.service.bodies) == 20
    # Only this provider is named, and only its key was sent.
    assert "Google (Gemini)" in run.screen
    assert "Groq" not in run.screen and "OpenRouter" not in run.screen
    assert set(run.service.keys) == {GEMINI_KEY}
    assert RequestCounter(run.home, GEMINI.model, now=run.clock).used() == 120
    for text in (GEMINI_KEY, GROQ_KEY, "private-keys", str(run.output)):
        assert text not in run.screen
    assert run.computer.asked == [True, False]
    # A model that has passed is not tested again.
    assert run() == 0 and len(run.service.bodies) == 20


@pytest.mark.parametrize(
    "replies",
    [("no",), ("yes", "many"), ("yes", "-1"), ("yes", "3", "no"), ("yes", "481")],
)
def test_nothing_is_sent_without_every_answer(
    tmp_path: Path, replies: tuple[str, ...]
) -> None:
    run = Run(tmp_path, *replies)
    assert run() == 1 and not run.service.bodies
    assert not (run.home / run_comparison.TESTS).exists()


def test_nothing_is_sent_without_a_connection(tmp_path: Path) -> None:
    run = Run(tmp_path, "yes", "0", "yes")
    run.checker.good = False
    assert run() == 1 and not run.service.bodies and not run.questions


def test_a_failed_test_is_repeated_after_an_hour_and_then_the_next_model(
    tmp_path: Path,
) -> None:
    run = Run(tmp_path, *("yes", "0", "yes") * 3, script=(http("gemini", 503),))
    assert run() == 1 and len(run.service.bodies) == 20
    assert run() == 1 and len(run.service.bodies) == 20
    assert "minutes" in run.said[-1]
    run.clock.time += 3_600
    assert run() == 1 and len(run.service.bodies) == 40
    assert run() == 1 and len(run.service.bodies) == 60
    paths = [target.path for target in run.service.targets]
    assert ["3.1" in path for path in paths] == [False] * 40 + [True] * 20


def test_trouble_with_the_index_does_not_excuse_the_model(tmp_path: Path) -> None:
    run = Run(tmp_path, "yes", "0", "yes", script=(http("gemini", 503),))
    real = run.service

    def send(target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
        run.checker.index_works = False
        return real(target, key, body, timeout)

    run.command.sender = send
    assert run() == 1 and run.said[-1].endswith(": failed")


def test_another_output_folder_does_not_clear_the_waiting_time(tmp_path: Path) -> None:
    run = Run(tmp_path, "yes", "0", "yes", script=(http("gemini", 503),))
    assert run() == 1
    path = run.home / private.SETTINGS
    text = path.read_text("utf-8").replace(str(run.output), str(tmp_path / "new"))
    path.write_text(text, "utf-8")
    assert run() == 1 and len(run.service.bodies) == 20
    assert (tmp_path / "new").exists() and "minutes" in run.said[-1]


def test_a_stopped_test_needs_a_decision_before_the_next_one(tmp_path: Path) -> None:
    run = Run(tmp_path, "yes", "0", "yes", "no", script=(http("gemini", 402),))
    assert run() == 1 and len(run.service.bodies) == 1
    assert run() == 1 and len(run.service.bodies) == 1
    assert "Did you solve it?" in run.questions[-1]


def test_no_second_command_starts_next_to_a_running_one(tmp_path: Path) -> None:
    run = Run(tmp_path, "yes", "0", "yes")
    with private.only_one(run.home):
        assert run() == 1
    assert not run.service.bodies and not run.questions


def test_a_test_starts_only_if_all_its_requests_are_left(tmp_path: Path) -> None:
    run = Run(tmp_path, "yes", "480", "yes")
    assert run() == 0 and len(run.service.bodies) == 20
