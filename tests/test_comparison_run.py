"""Tests for `run`: what each ending counts as, repeats, pauses and going on later.

The job service, the searches and the reports are real. Everything outside is made up.
"""

import json
import signal
import ssl
import sys
from collections import Counter
from collections.abc import Callable
from itertools import chain, repeat
from pathlib import Path
from typing import Any

import pytest
from ai_wire import GROQ_KEY, answer, gemini_reply
from comparison_world import PASSED, MadeUp, tree
from test_ai_agent import GIVE_UP
from test_ai_failover import broken, cut_off, daily, http, other_model, own_key, refused
from test_search_loop import pip_log

from reproproof import ai_failover, job_output, repair
from reproproof.ai_http import Answer
from reproproof.ai_provider import MAX_REQUESTS, ErrorKind
from reproproof.ai_settings import GEMINI
from reproproof.environment import CommandResult
from reproproof.execution import step_subprocess_executor
from reproproof.jobs import JobRequest, JobService
from scripts.comparison import batch as batch_module
from scripts.comparison.batch import TRIAL_REQUESTS
from scripts.comparison.check import SleepWatch
from scripts.comparison.freeze import TRIAL_ORDER
from scripts.comparison.private import Stop
from scripts.comparison.rounds import (
    ORDERS,
    STRATEGIES,
    Job,
    Round,
    ask_decisions,
    jobs_of,
    random_order,
)
from scripts.comparison.verdict import Verdict

AI = ("ai", "hybrid")
TIMEOUT = CommandResult(None, interruption="timeout")
# This is what the real executor makes of a signal. A test below shows it.
KILLED = CommandResult(None, interruption="interrupted")
NO_MEMORY = CommandResult(1, stderr=b"Out of memory\n")
NO_DOCKER = CommandResult(125, stderr=b"docker: Error response from daemon\n")
LOST_INDEX = CommandResult(
    1,
    stderr=b"WARNING: Retrying (Retry(total=0, connect=None, read=None, redirect=None, "
    b"status=None)) after connection broken by 'ConnectTimeoutError()': "
    b"/simple/made-up-one/\n"
    + pip_log("made-up-one", "2.1").replace(b"2.1, 2.2", b"none"),
)
SLOW_NETWORK = CommandResult(1, stderr=b"ReadTimeoutError: Read timed out.\n")
BROKEN_ORACLE = CommandResult(75, b"INFRASTRUCTURE_ERROR\n")


class PowerLoss(BaseException):
    """The program ends here. Nothing is saved after it."""


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_failover, "DEFAULT_WAIT", 0.0)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MadeUp:
    return MadeUp(tmp_path, monkeypatch)


def once(kind: str, number: int, result: Any) -> Callable[[str, int], Any]:
    """Replace the answer of one step."""

    def hook(step: str, count: int) -> Any:
        if (step, count) != (kind, number):
            return None
        if isinstance(result, BaseException):
            raise result
        return result() if callable(result) else result

    return hook


def ctrl_c() -> CommandResult:
    signal.raise_signal(signal.SIGINT)
    return PASSED


def run(world: MadeUp, found: Round, **options: Any) -> str:
    """Run a batch and return how it ended."""
    try:
        return "done" if world.batch(found, **options).run() else "ended"
    except Stop as stop:
        return f"stop: {stop}"
    except KeyboardInterrupt:
        return "ctrl-c"


def verdicts(world: MadeUp, found: Round) -> list[Verdict]:
    return [run.verdict for state in found.states() for run in state.runs]


# What a try that did not end normally counts as, in the same way for every strategy

ALWAYS = [
    ("start", 2, NO_DOCKER, "Docker or the package index was lost"),
    ("start", 1, NO_DOCKER, "Docker or the package index was lost"),
    ("install", 2, LOST_INDEX, "Docker or the package index was lost"),
    ("install", 2, SLOW_NETWORK, "pip waited too long for the network"),
    ("oracle", 1, BROKEN_ORACLE, "the oracle could not run"),
]
CHECKED = [
    ("start", 2, TIMEOUT, "step over its time limit"),
    ("install", 1, TIMEOUT, "step over its time limit"),
    ("install", 2, TIMEOUT, "step over its time limit"),
    ("install", 2, KILLED, "step crashed"),
    ("install", 2, NO_MEMORY, "step out of memory"),
    ("oracle", 1, KILLED, "oracle crashed"),
    ("oracle", 2, TIMEOUT, "oracle over its time limit"),
]


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize(("kind", "number", "result", "cause"), ALWAYS)
def test_a_lost_try_is_an_outage(
    world: MadeUp, strategy: str, kind: str, number: int, result: Any, cause: str
) -> None:
    found, job = world.one(strategy)
    world.passing["made-up-one"] = "2.2"
    world.hook = once(kind, number, result)
    run(world, found)
    reading = found.state(job).runs[0].reading
    assert (reading.verdict, reading.causes) == (Verdict.OUTAGE, (cause,))
    # No check is needed, because the try itself recorded the outage.
    assert not reading.needs_check
    if (kind, strategy) == ("install", "rule"):
        # Also with a repair, because the result never decides about the repeat.
        assert reading.repaired


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("works", [True, False])
@pytest.mark.parametrize(("kind", "number", "result", "note"), CHECKED)
def test_the_check_after_the_job_decides_about_a_stopped_step(
    world: MadeUp,
    strategy: str,
    works: bool,
    kind: str,
    number: int,
    result: Any,
    note: str,
) -> None:
    found, job = world.one(strategy)
    world.hook = once(kind, number, result)
    # The first short check is before the job, the second one directly after it.
    world.short = lambda: works or world.short_checks != 2
    run(world, found)
    reading = found.state(job).runs[0].reading
    assert reading.needs_check and reading.notes[note] == 1
    if works:
        assert (reading.verdict, reading.causes) == (Verdict.COUNTED, ())
        assert world.short_checks == 2
    else:
        assert reading.verdict is Verdict.OUTAGE
        assert reading.causes == ("the check after the job failed",)


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_job_during_which_the_computer_slept_is_an_outage(
    world: MadeUp, strategy: str
) -> None:
    found, job = world.one(strategy)

    def sleep() -> CommandResult:
        world.computer.asleep += 5.0
        return PASSED

    world.before_job = lambda count: setattr(
        world, "hook", once("oracle", 1, sleep if count == 1 else None)
    )
    run(world, found)
    first, second = found.state(job).runs
    assert first.reading.repaired and first.verdict is Verdict.OUTAGE
    assert first.reading.causes == ("the computer slept",)
    assert second.verdict is Verdict.COUNTED


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_no_repair_and_a_used_up_time_are_real_results(
    world: MadeUp, strategy: str
) -> None:
    found, job = world.one(strategy)
    world.passing["made-up-one"] = None
    assert run(world, found) == "done"
    (only,) = found.state(job).runs
    assert only.verdict is Verdict.COUNTED and not only.reading.repaired
    assert world.short_checks == 1


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_missing_index_data_is_not_repeated(world: MadeUp, strategy: str) -> None:
    found, job = world.one(strategy)
    log = b"ERROR: No matching distribution found for other-kit==1.0\n"
    start = b"ERROR: Could not find a version that satisfies the requirement "
    (world.cases["made-up-one"].folder / "project" / "requirements.txt").write_bytes(
        b"made-up-one==2.0\nother-kit==1.0\n"
    )
    failed = CommandResult(
        1, stderr=start + b"other-kit==1.0 (from versions: 1.1)\n" + log
    )
    world.hook = lambda kind, number: failed if kind == "install" else None
    world.answers = repeat(GIVE_UP)
    assert run(world, found) == "done"
    (only,) = found.state(job).runs
    assert only.reading.missing_index and only.verdict is Verdict.COUNTED


# What an answer of the provider counts as

LOST = Answer(200, {}, b"", ErrorKind.UNAVAILABLE)
CERTIFICATE = ssl.SSLCertVerificationError("made up")
ENDINGS: list[tuple[str, list[Any], Verdict, str]] = [
    ("429 twice", [http("gemini", 429, "0")] * 2, Verdict.OUTAGE, "rate_limited"),
    ("429 long wait", [http("gemini", 429, "61")], Verdict.OUTAGE, "rate_limited"),
    ("503 twice", [http("gemini", 503)] * 2, Verdict.OUTAGE, "unavailable"),
    ("504 twice", [http("gemini", 504)] * 2, Verdict.OUTAGE, "timeout"),
    ("timeout twice", [TimeoutError()] * 2, Verdict.OUTAGE, "timeout"),
    ("cut by the network", [LOST] * 2, Verdict.OUTAGE, "unavailable"),
    (
        "wrong form, then 503",
        [broken("gemini"), http("gemini", 503)],
        Verdict.OUTAGE,
        "",
    ),
    ("one 429", [http("gemini", 429, "0")], Verdict.COUNTED, ""),
    ("one 503", [http("gemini", 503)], Verdict.COUNTED, ""),
    ("one timeout", [TimeoutError()], Verdict.COUNTED, ""),
    ("wrong form twice", [broken("gemini")] * 2, Verdict.COUNTED, "invalid_reply"),
    (
        "503, then wrong form",
        [http("gemini", 503), broken("gemini")],
        Verdict.COUNTED,
        "",
    ),
    ("refused", [refused("gemini")], Verdict.COUNTED, "refused"),
    ("output limit", [cut_off("gemini")], Verdict.COUNTED, "truncated"),
    ("402", [http("gemini", 402)], Verdict.FINAL, "payment_required"),
    ("wrong model", [other_model("gemini")], Verdict.FINAL, "model_mismatch"),
    ("own key", [own_key("gemini")], Verdict.FINAL, "own_key"),
    ("401", [http("gemini", 401)], Verdict.STOP, "authentication"),
    ("404", [http("gemini", 404)], Verdict.STOP, "model_unavailable"),
    ("400", [http("gemini", 400)], Verdict.STOP, "invalid_request"),
    ("unknown", [RuntimeError()], Verdict.STOP, "unknown"),
    ("wrong certificate", [CERTIFICATE], Verdict.STOP, "unknown"),
]


@pytest.mark.parametrize("strategy", AI)
@pytest.mark.parametrize(
    ("steps", "verdict", "cause"),
    [item[1:] for item in ENDINGS],
    ids=[item[0] for item in ENDINGS],
)
def test_every_answer_of_the_provider(
    world: MadeUp, strategy: str, steps: list[Any], verdict: Verdict, cause: str
) -> None:
    found, job = world.one(strategy)
    # Hybrid asks the AI only after the first three tries of the rules.
    world.passing["made-up-one"] = "2.4"
    world.answers = iter(steps)
    ending = run(world, found)
    first = found.state(job).runs[0]
    assert first.verdict is verdict, first.reading
    assert len(world.sent) >= len(steps)
    word = {
        Verdict.OUTAGE: "to repeat",
        Verdict.COUNTED: "finished",
    }.get(verdict, "stopped")
    assert f"Job 1 of 1, made-up-one, {strategy}: {word}" in world.said
    if verdict is Verdict.COUNTED:
        assert first.reading.wrong_answer == (
            "invalid" in cause
            or cause in ("refused", "truncated")
            or steps[-1:] == [broken("gemini")]
        )
        # The rules go on after a wrong answer, and the AI alone cannot.
        if first.reading.wrong_answer:
            assert first.reading.repaired == (strategy == "hybrid")
        else:
            assert first.reading.repaired
        assert len(found.state(job).runs) == 1
    elif verdict is Verdict.OUTAGE:
        assert cause in first.reading.causes[0]
        assert found.state(job).runs[1].verdict is Verdict.COUNTED
    else:
        assert cause in first.reading.causes
        assert ending.startswith("stop: The whole comparison stops")
        assert first.needs_reason


@pytest.mark.parametrize("strategy", AI)
def test_an_empty_daily_limit_waits_and_uses_up_no_repeat(
    world: MadeUp, strategy: str
) -> None:
    found, job = world.one(strategy)
    world.passing["made-up-one"] = "2.4"
    world.answers = iter([daily("gemini")] * 3)
    assert run(world, found) == "done"
    state = found.state(job)
    # More pauses than runs are allowed, and none of them counts.
    assert [item.verdict for item in state.runs] == [Verdict.PAUSED] * 3 + [
        Verdict.COUNTED
    ]
    assert len(state.used) == 1 and state.final
    # Each time the script waited until our count of the last day was low enough.
    assert sum(world.clock.slept) >= 3 * 86_400 - 180
    assert max(world.clock.slept) <= 60


def test_an_own_key_in_a_log_is_final(world: MadeUp) -> None:
    found, job = world.one("ai")
    world.hook = once("install", 1, CommandResult(1, stderr=GROQ_KEY.encode()))
    assert run(world, found).startswith("stop")
    assert found.state(job).last is not None
    reading = found.state(job).runs[0].reading
    assert (reading.verdict, reading.causes) == (Verdict.FINAL, ("own_key",))


@pytest.mark.parametrize("moment", ["slept", "no end", "check"])
def test_a_payment_demand_wins_against_everything(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    found, job = world.one("ai")

    def demand(note: Any) -> Answer:
        world.computer.asleep += 100.0
        return http("gemini", 402)

    world.answers = iter([demand])
    if moment == "no end":
        import scripts.comparison.batch as module

        real = module.save

        def save(path: Path, value: object) -> None:
            if path.name == "end.json":
                raise PowerLoss
            real(path, value)

        monkeypatch.setattr(module, "save", save)
        with pytest.raises(PowerLoss):
            world.batch(found).run()
    else:
        if moment == "check":
            world.hook = once("install", 1, None)
        run(world, found)
    state = found.state(job)
    assert state.runs[0].verdict is Verdict.FINAL
    assert state.final and state.runs[0].needs_reason


# Repeats


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_the_last_run_counts_and_not_the_best_one(world: MadeUp, strategy: str) -> None:
    found, job = world.one(strategy)

    def start(number: int) -> None:
        # The first run finds a repair, but the computer sleeps. The second finds none.
        world.hook = (
            once("oracle", 2, _sleeping(world)) if number == 1 else lambda *_: None
        )
        world.passing["made-up-one"] = "2.1" if number == 1 else None

    world.before_job = start
    assert run(world, found) == "done"
    state = found.state(job)
    assert [item.reading.repaired for item in state.runs] == [True, False]
    assert state.final and state.last is state.runs[1]


def _sleeping(world: MadeUp) -> Callable[[], CommandResult]:
    def sleep() -> CommandResult:
        world.computer.asleep += 5.0
        return PASSED

    return sleep


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_job_has_at_most_three_runs(world: MadeUp, strategy: str) -> None:
    found, job = world.one(strategy)
    world.hook = once("start", 1, NO_DOCKER)
    # Two outages directly after each other end the batch.
    assert run(world, found) == "ended"
    assert len(world.started) == 2 and found.state(job).to_repeat
    assert run(world, found) == "done"
    assert len(world.started) == 3
    state = found.state(job)
    assert state.final and [item.verdict for item in state.runs] == [Verdict.OUTAGE] * 3
    # The last word on the screen is that no repeat is left.
    assert world.said[-1].endswith("finished")
    assert run(world, found) == "done" and len(world.started) == 3


def test_repeats_come_after_all_other_jobs_and_a_new_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = MadeUp(
        tmp_path, monkeypatch, {"made-up-one": "harder", "made-up-two": "easy"}
    )
    found = world.round()

    def start(number: int) -> None:
        world.hook = once("start", 1, NO_DOCKER if number in (1, 4) else None)

    world.before_job = start
    assert run(world, found) == "done"
    first = [f"{job.case} {job.strategy}" for job in found.jobs]
    assert world.started == [*first, first[0], first[3]]
    # The command itself makes the first check.
    assert len(world.checks) == 1


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_job_that_is_stopped_by_hand_uses_up_a_repeat(
    world: MadeUp, strategy: str
) -> None:
    found, job = world.one(strategy)
    world.hook = once("install", 2, ctrl_c)
    for number in range(1, 4):
        assert run(world, found) == "ctrl-c"
        state = found.state(job)
        assert len(state.used) == number
        assert state.runs[-1].verdict is Verdict.CANCELLED
        # Without a written reason nothing goes on.
        with pytest.raises(Stop, match="reason"):
            ask_decisions(found, lambda _: " ", world.said.append)
        assert state.runs[-1].needs_reason
        ask_decisions(found, lambda _: "the bus came", world.said.append)
        assert found.state(job).runs[-1].decision == "the bus came"
    state = found.state(job)
    assert state.final and not state.runs[-1].reading.repaired
    ask_decisions(found, lambda _: pytest.fail("asked again"), world.said.append)


def test_ctrl_c_between_two_jobs_stops_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = MadeUp(tmp_path, monkeypatch, {"made-up-one": "harder"})
    found = world.round()
    world.short = lambda: ctrl_c() is PASSED if world.short_checks == 2 else True
    assert run(world, found) == "ctrl-c"
    # The second job was not started, so it is not counted.
    assert len(world.started) == 1 and len(verdicts(world, found)) == 1
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_ctrl_c_during_the_check_after_a_job(world: MadeUp, strategy: str) -> None:
    found, job = world.one(strategy)
    world.hook = once("install", 2, TIMEOUT)

    def short() -> bool:
        if world.short_checks == 2:
            ctrl_c()
            return False
        return True

    world.short = short
    assert run(world, found) == "ctrl-c"
    assert found.state(job).runs[0].verdict is Verdict.CANCELLED


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("moment", ["before the job", "in the job", "after the report"])
def test_a_job_without_a_saved_end_is_the_same_for_all_strategies(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch, strategy: str, moment: str
) -> None:
    found, job = world.one(strategy)
    if moment == "before the job":

        def lost(number: int) -> None:
            raise PowerLoss

        world.before_job = lost
    elif moment == "in the job":
        world.hook = once("install", 2, PowerLoss())
    else:
        import scripts.comparison.batch as module

        real = module.save

        def save(path: Path, value: object) -> None:
            if path.name == "end.json":
                raise PowerLoss
            real(path, value)

        monkeypatch.setattr(module, "save", save)
    with pytest.raises(PowerLoss):
        world.batch(found).run()
    state = found.state(job)
    (only,) = state.runs
    assert (only.verdict, only.reading.causes) == (Verdict.OUTAGE, ("no saved end",))
    assert state.to_repeat and len(state.used) == 1
    # Only an open request needs a look at the provider's page. The counting is equal.
    questions: list[str] = []

    def ask(text: str) -> str:
        questions.append(text)
        return "yes"

    ask_decisions(found, ask, world.said.append)
    ask_decisions(found, ask, world.said.append)
    assert len(questions) == (strategy != "rule")
    assert found.state(job).to_repeat


def test_a_no_after_an_open_request_starts_nothing(world: MadeUp) -> None:
    found, _ = world.one("ai")
    world.hook = once("install", 2, PowerLoss())
    with pytest.raises(PowerLoss):
        world.batch(found).run()
    with pytest.raises(Stop, match="Decide first"):
        ask_decisions(found, lambda _: "no", world.said.append)


def test_a_stop_runs_only_this_job_again(world: MadeUp) -> None:
    """After a 404 without any change, the job uses up a repeat and no other restarts."""
    found = world.round()
    world.answers = iter([http("gemini", 404)])
    assert run(world, found).startswith("stop")
    before = list(world.started)
    ask_decisions(found, lambda _: "Google was wrong", world.said.append)
    assert run(world, found) == "done"
    again = Counter([*world.started]) - Counter(before)
    counted = Counter(world.started)
    assert counted[before[-1]] == 2 and sum(counted.values()) == 4, again
    # A payment demand is never repeated.
    assert "model_unavailable" in "".join(world.said)


def test_a_final_stop_is_not_repeated(world: MadeUp) -> None:
    found = world.round()
    world.answers = iter([http("gemini", 402)])
    assert run(world, found).startswith("stop")
    ask_decisions(found, lambda _: "the page was wrong", world.said.append)
    assert run(world, found) == "done"
    assert len(world.started) == 3
    assert "never counts as repaired" in world.screen


# A whole round


def everything() -> dict[str, str]:
    return {
        **{f"made-up-hard-{letter}": "harder" for letter in "abcdefghij"},
        "made-up-easy-a": "easy",
        "made-up-easy-b": "easy",
        "made-up-control": "control",
    }


def test_a_round_can_stop_and_go_on_at_any_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = MadeUp(tmp_path, monkeypatch, everything())
    order = random_order(list(world.cases.values()), 7)
    sessions = 0
    saved: dict[str, str] = {}
    while True:
        found, sessions = world.round(order), sessions + 1
        done = 0

        def stop_before_the_second() -> None:
            nonlocal done
            done += 1
            if done > 1:
                raise PowerLoss

        world.changed = stop_before_the_second
        try:
            assert world.batch(found).run()
            break
        except PowerLoss:
            now = tree(world.home / "round")
            # Nothing old was changed or lost.
            assert saved.items() <= now.items()
            saved = now
    assert sessions == 39
    assert world.started == [f"{job.case} {job.strategy}" for job in found.jobs]
    assert len(set(world.started)) == 39
    states = found.states()
    assert all(state.final and len(state.runs) == 1 for state in states)
    places = [state.runs[0].start["place"] for state in states]
    assert places == [1, 2, 3] * 13
    # No request for the control, and none by the rules.
    assert "made-up-control" not in world.sent


def test_every_strategy_gets_the_same_inputs(world: MadeUp) -> None:
    requests: list[JobRequest] = []
    options: list[dict[str, Any]] = []

    def service(**given: Any) -> JobService:
        options.append(given)
        made = world.service(**given)
        real = made.submit

        def submit(request: JobRequest) -> str:
            requests.append(request)
            return real(request)

        made.submit = submit  # type: ignore[method-assign]
        return made

    batch = world.batch(world.round())
    batch.service = service
    assert batch.run()
    seen = {str({**vars(item), "output": None, "strategy": None}) for item in requests}
    assert len(seen) == 1 and {item.strategy for item in requests} == set(STRATEGIES)
    assert requests[0].step_timeout == 120 and requests[0].total_timeout == 600
    assert requests[0].fixed_versions == world.fixed_folder
    # The rules get the loaded keys as well, so all three look for them.
    assert all(item["own_keys"] is options[0]["own_keys"] for item in options)
    assert len({frozenset(item) for item in options}) == 1


@pytest.mark.parametrize("seed", range(20))
def test_the_order_is_balanced_and_repeatable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    from test_repair import IMAGE, TARGET

    from scripts.comparison.cases import ComparisonCase

    kinds: Any = everything()
    cases = [
        ComparisonCase(name, kind, tmp_path, TARGET, IMAGE)
        for name, kind in kinds.items()
    ]
    order = random_order(cases, seed)
    assert order == random_order(list(reversed(cases)), seed)
    assert sorted(case for case, _ in order) == sorted(kinds)
    jobs = jobs_of(order)
    assert [job.number for job in jobs] == list(range(1, 40))
    harder = Counter(first for case, (first, *_) in order if "hard" in case)
    assert harder == {"rule": 4, "ai": 3, "hybrid": 3}
    assert Counter(first for _, (first, *_) in order) == {
        "rule": 5,
        "ai": 4,
        "hybrid": 4,
    }
    assert {tuple(item) for _, item in order} == set(ORDERS)


# Requests and checks before a job


def test_a_job_waits_until_eight_requests_are_free(world: MadeUp) -> None:
    found, _ = world.one("ai")
    world.counter.raise_to(GEMINI.limits.requests_per_day - MAX_REQUESTS)
    world.clock.time += 61
    assert run(world, found) == "done" and world.clock.slept == []
    found = world.round([("made-up-one", ("ai",))], world.home / "second")
    world.counter.raise_to(GEMINI.limits.requests_per_day - MAX_REQUESTS + 1)
    world.clock.time += 61
    assert run(world, found) == "done"
    assert sum(world.clock.slept) > 86_000
    assert "No repeat is used up" in world.screen


def test_the_jobs_of_a_case_start_only_if_all_of_them_fit(world: MadeUp) -> None:
    found = world.round([("made-up-one", ("ai", "rule", "hybrid"))])
    world.counter.raise_to(GEMINI.limits.requests_per_day - 2 * MAX_REQUESTS + 1)
    world.clock.time += 61
    slept: list[int] = []
    world.before_job = lambda number: slept.append(len(world.clock.slept))
    assert run(world, found) == "done"
    # The whole waiting was before the first job of the case.
    assert slept[0] > 0 and slept[0] == slept[1] == slept[2]


def test_at_most_seven_requests_in_the_last_minute(world: MadeUp) -> None:
    found, _ = world.one("ai")
    world.counter.raise_to(7)
    assert run(world, found) == "done" and world.clock.slept == []
    found = world.round([("made-up-one", ("ai",))], world.home / "second")
    assert world.counter.used(60) == 8
    assert run(world, found) == "done" and world.clock.slept == [60.0]


@pytest.mark.parametrize("what", ["check", "power", "changed"])
def test_a_job_does_not_start_if_something_is_wrong(world: MadeUp, what: str) -> None:
    found, _ = world.one("rule")

    def changed() -> None:
        raise Stop("Something has changed")

    if what == "check":
        world.short = lambda: False
    elif what == "power":
        world.computer.power = False
    else:
        world.changed = changed
    assert run(world, found).startswith("stop")
    assert world.started == [] and verdicts(world, found) == []


def test_a_request_that_cannot_be_counted_is_not_sent(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch
) -> None:
    found, job = world.one("ai")

    def full(times: list[float]) -> None:
        raise OSError("the disk is full")

    monkeypatch.setattr(world.counter, "_keep", full)
    assert "could not be counted" in run(world, found)
    assert world.sent == []
    assert found.state(job).runs[0].verdict is Verdict.STOP


# Saved files


def test_a_report_that_does_not_belong_to_the_job_is_refused(world: MadeUp) -> None:
    from dataclasses import replace

    found, job = world.one("ai")
    assert run(world, found) == "done"
    other: dict[str, Any] = {"limits_sha256": "0" * 64, "index_sha256": {}}
    wrong_ones: tuple[dict[str, Any], ...] = (
        {"tool_sha256": "0" * 64},
        {"fixed": {"made-up-one": other}},
        {"fixed": {}},
        {"job_seconds": 601},
        {"provider": "groq"},
        {"model": "gemini-3.1-flash-lite"},
    )
    for changes in wrong_ones:
        wrong = replace(found, expected=replace(found.expected, **changes))
        assert wrong.state(job).runs[0].verdict is Verdict.STOP, changes


def test_a_job_with_several_providers_is_refused(world: MadeUp) -> None:
    """The normal starter of the product could switch. The comparison never may."""
    from reproproof.ai_failover import AiJob, Breaker, Mode, providers_for

    found, job = world.one("ai")
    batch = world.batch(found)

    def service(**options: Any) -> JobService:
        made = world.service(**options)
        made._start_ai = lambda keys, seconds, now, wait: AiJob(
            providers_for(keys, sender=made.send),
            Breaker(),
            mode=Mode.SWITCHING,
            seconds=seconds,
            now=now,
            sleep=wait,
        )
        return made

    batch.service = service
    with pytest.raises(Stop, match="whole comparison stops"):
        batch.run()
    assert found.state(job).runs[0].reading.causes == (
        "report refused: another mode, provider or model",
    )


@pytest.mark.parametrize("name", ["job/report.json", "end.json", "start.json"])
def test_a_changed_file_of_a_run_stops_everything(world: MadeUp, name: str) -> None:
    found, job = world.one("rule")
    assert run(world, found) == "done"
    path = found.state(job).runs[0].folder / name
    text = path.read_text("utf-8")
    path.write_text(
        text.replace('"rule"', '"ai"') if "start" in name else text + "{", "utf-8"
    )
    with pytest.raises(Stop, match="job 1"):
        found.states()


def test_a_missing_report_stops_everything(world: MadeUp) -> None:
    found, job = world.one("rule")
    assert run(world, found) == "done"
    (found.state(job).runs[0].folder / "job" / "report.json").unlink()
    with pytest.raises(Stop, match="job 1"):
        found.states()


# The trial


def test_the_trial_stays_below_its_requests_and_repeats_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kinds = {name: "control" if "orjson" in name else "easy" for name, _ in TRIAL_ORDER}
    world = MadeUp(tmp_path, monkeypatch, kinds)
    found = world.round(TRIAL_ORDER, allowed=1)
    assert len(found.jobs) == 9
    # The control asks nothing, so its jobs are first.
    assert [job.case for job in found.jobs[:3]] == [TRIAL_ORDER[0][0]] * 3
    world.hook = once("start", 1, NO_DOCKER)
    assert run(world, found, trial=True) == "ended"
    assert "to repeat" in world.said[-2]
    world.hook = lambda *_: None
    assert run(world, found, trial=True) == "done"
    assert len(world.started) == 9 and len(world.sent) <= TRIAL_REQUESTS


@pytest.mark.parametrize(("lost", "starts"), [(3, True), (4, False)])
def test_a_trial_job_does_not_start_if_it_could_pass_the_limit(
    world: MadeUp, lost: int, starts: bool
) -> None:
    """A run without a report could have sent all of its 8 requests."""
    order = [("made-up-one", ("ai",))] * 5
    found = world.round(order, allowed=1)
    for job in found.jobs[:lost]:
        found.new_run(job, {})
    ending = run(world, found, trial=True)
    assert len(world.started) == 1 if starts else ending.startswith("stop")
    if not starts:
        assert world.started == [] and "32 requests" in ending


def test_the_trial_does_not_wait_for_the_next_day(world: MadeUp) -> None:
    found = world.round([("made-up-one", ("ai",))], allowed=1)
    world.answers = iter([daily("gemini")])
    assert "used up" in run(world, found, trial=True)
    assert world.clock.slept == []


# Sleep


@pytest.mark.parametrize(
    ("asleep", "gaps", "slept"),
    [
        (0.0, [1.0, 1.0], False),
        (0.5, [1.0, 19.0], False),
        (1.0, [1.0, 1.0], True),
        (0.0, [1.0, 20.0], True),
    ],
)
def test_the_watch_notices_both_kinds_of_sleep(
    world: MadeUp, asleep: float, gaps: list[float], slept: bool
) -> None:
    times = [100.0]
    for gap in gaps:
        times.append(times[-1] + gap)
    clock = chain(times, repeat(times[-1]))
    watch = SleepWatch(world.computer, lambda: next(clock), every=0.001)
    with watch:
        world.computer.asleep += asleep
        import time

        time.sleep(0.05)
    assert watch.slept is slept


def test_an_answer_can_still_be_read(world: MadeUp) -> None:
    """A text without a tool call is no wrong form. The AI just had no idea."""
    found, job = world.one("ai")
    world.answers = repeat(answer(200, gemini_reply({"text": "Nothing helps."})))
    assert run(world, found) == "done"
    assert found.state(job).runs[0].verdict is Verdict.COUNTED


@pytest.mark.parametrize("code", [137, 139, 143])
def test_the_real_executor_reports_a_signal_as_interrupted(code: int) -> None:
    """Docker passes a signal on as 128 plus its number. `KILLED` must look the same."""
    argv = [sys.executable, "-c", f"raise SystemExit({code})"]
    done = step_subprocess_executor(argv, timeout=30, output_limit=1_000)
    assert (done.exit_code, done.interruption) == (None, KILLED.interruption)
    argv[-1] = "print('INFRASTRUCTURE_ERROR'); raise SystemExit(75)"
    done = step_subprocess_executor(argv, timeout=30, output_limit=1_000)
    assert (done.exit_code, done.interruption) == (75, None)


# Gaps that the deliberate bugs of the reviews showed


@pytest.mark.parametrize(("kind", "seconds"), [("harder", 120), ("easy", None)])
def test_the_step_time_is_the_same_for_every_strategy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, seconds: int | None
) -> None:
    world = MadeUp(tmp_path, monkeypatch, {"made-up-one": kind})
    seen: dict[str, float | None] = {}

    def service(**options: Any) -> JobService:
        made = world.service(**options)
        real = made.submit

        def submit(request: JobRequest) -> str:
            seen[request.strategy] = request.step_timeout
            return real(request)

        made.submit = submit  # type: ignore[method-assign]
        return made

    batch = world.batch(world.round())
    batch.service = service
    assert batch.run()
    assert seen == dict.fromkeys(STRATEGIES, seconds)


def finished(world: MadeUp, strategy: str) -> tuple[Round, Job]:
    found, job = world.one(strategy)
    assert run(world, found) == "done"
    return found, job


def rewrite(path: Path, change: Callable[[dict[str, Any]], None]) -> None:
    value = json.loads(path.read_bytes())
    change(value)
    path.write_text(json.dumps(value))


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_report_with_another_hash_is_refused(world: MadeUp, strategy: str) -> None:
    """The new file is still a correct report, so only the hash can show it."""
    found, job = finished(world, strategy)
    path = found.state(job).runs[0].folder / "job" / "report.json"
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(Stop, match="job 1"):
        found.states()


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("damaged", [b"", b'{"half":'])
def test_a_damaged_report_without_an_end_is_an_outage(
    world: MadeUp, strategy: str, damaged: bytes
) -> None:
    """This is how a power failure can leave the files."""
    found, job = finished(world, strategy)
    folder = found.state(job).runs[0].folder
    (folder / "job" / "report.json").write_bytes(damaged)
    with pytest.raises(Stop, match="job 1"):
        found.states()
    (folder / "end.json").unlink()
    reading = found.state(job).runs[0].reading
    assert (reading.verdict, reading.causes) == (Verdict.OUTAGE, ("no saved end",))


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_an_error_after_the_report_changes_no_result(
    world: MadeUp, strategy: str
) -> None:
    found, job = world.one(strategy)
    world.hook = once("install", 1, TIMEOUT)

    def service(**options: Any) -> JobService:
        made = world.service(**options)
        real = made.run

        def broken_run(name: str) -> Any:
            real(name)
            raise PermissionError("a private path")

        made.run = broken_run  # type: ignore[method-assign, assignment]
        return made

    batch = world.batch(found)
    batch.service = service
    assert batch.run()
    (only,) = found.state(job).runs
    # The check after the job was still made for the step that was stopped.
    assert only.verdict is Verdict.COUNTED and world.short_checks == 2
    assert only.reading.notes["error of the program after the report"] == 1
    assert "private" not in world.screen
    assert "private" not in (only.folder / "end.json").read_text()


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_saved_own_key_error_is_final(world: MadeUp, strategy: str) -> None:
    found, job = finished(world, strategy)
    path = found.state(job).runs[0].folder / "end.json"
    rewrite(path, lambda value: value.update(error="own_key"))
    assert found.state(job).runs[0].verdict is Verdict.FINAL


@pytest.mark.parametrize("name", ["requested_model", "answered_model"])
def test_each_model_name_of_a_request_is_compared(world: MadeUp, name: str) -> None:
    found, job = finished(world, "ai")
    last = found.state(job).runs[0]
    assert last.report is not None and last.report.ai is not None
    call = last.report.ai.details["ai"]["usage"]["calls"][0]
    call[name] = "another-model"
    call["answered_model"] = None if name == "requested_model" else "another-model"
    reading = found.reading(job, last.report, last.end)
    assert reading.causes == ("report refused: another mode, provider or model",)


def test_the_report_is_on_the_disk_before_its_end_is_saved(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.comparison.batch as module

    order: list[str] = []
    keep, save = module.keep, module.save

    def noted_keep(path: Path) -> None:
        order.append(path.name)
        keep(path)

    def noted_save(path: Path, value: object) -> None:
        order.append(path.name)
        save(path, value)

    monkeypatch.setattr(module, "keep", noted_keep)
    monkeypatch.setattr(module, "save", noted_save)
    finished(world, "rule")
    assert order == ["report.json", "end.json"]


# From the Codex review


@pytest.mark.parametrize("strategy", AI)
@pytest.mark.parametrize(
    ("step", "kind", "verdict"),
    [
        (http("gemini", 402), "payment_required", Verdict.FINAL),
        (other_model("gemini"), "model_mismatch", Verdict.FINAL),
        (own_key("gemini"), "own_key", Verdict.FINAL),
        (http("gemini", 401), "authentication", Verdict.STOP),
        (http("gemini", 404), "model_unavailable", Verdict.STOP),
    ],
)
def test_a_crash_before_the_report_loses_no_serious_answer(
    world: MadeUp, strategy: str, step: Answer, kind: str, verdict: Verdict
) -> None:
    found, job = world.one(strategy)
    world.passing["made-up-one"] = "2.4"
    world.answers = iter([step])

    def service(**options: Any) -> JobService:
        made = world.service(**options)

        def lost(*rest: Any) -> None:
            raise PowerLoss

        made._commit = lost  # type: ignore[method-assign, assignment]
        return made

    batch = world.batch(found)
    batch.service = service
    with pytest.raises(PowerLoss):
        batch.run()
    state = found.state(job)
    (only,) = state.runs
    assert (only.report, only.end) == (None, None)
    assert (only.verdict, only.reading.causes) == (verdict, (kind,))
    assert only.needs_reason and state.final == (verdict is Verdict.FINAL)


@pytest.mark.parametrize("strategy", AI)
def test_a_locked_file_does_not_replace_a_payment_demand(
    world: MadeUp, strategy: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    found, job = world.one(strategy)
    world.passing["made-up-one"] = "2.4"
    world.answers = iter([http("gemini", 402)])
    real, locked = batch_module.save, []

    def save(path: Path, value: object) -> None:
        if path.name == "serious.json":
            locked.append(path)
            raise PermissionError("Another program has the file")
        real(path, value)

    monkeypatch.setattr(batch_module, "save", save)
    run(world, found)
    (only,) = found.state(job).runs
    assert locked and not (only.folder / "serious.json").exists()
    assert only.verdict is Verdict.FINAL
    assert only.reading.causes == ("payment_required",)
    # The job ended normally, with its own report.
    assert only.end is not None and only.end.error is None
    assert only.report is not None and only.report.outcome != "internal_error"


def test_a_normal_job_saves_no_serious_answer(world: MadeUp) -> None:
    found, job = world.one("ai")
    world.answers = iter([http("gemini", 503)])
    assert run(world, found) == "done"
    assert not (found.state(job).runs[0].folder / "serious.json").exists()


def around_run(
    world: MadeUp, before: Callable[[], Any], after: Callable[[], Any]
) -> Callable[..., JobService]:
    def service(**options: Any) -> JobService:
        made = world.service(**options)
        real = made.run

        def pressed_run(name: str) -> Any:
            before()
            report = real(name)
            after()
            return report

        made.run = pressed_run  # type: ignore[method-assign, assignment]
        return made

    return service


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("moment", ["in submit", "before run", "after run"])
def test_ctrl_c_at_the_edge_of_a_job(world: MadeUp, strategy: str, moment: str) -> None:
    found, job = world.one(strategy)
    batch = world.batch(found)
    if moment == "in submit":

        def press(number: int) -> None:
            ctrl_c()

        world.before_job = press
    else:
        nothing: Callable[[], Any] = lambda: None
        batch.service = around_run(
            world,
            ctrl_c if moment == "before run" else nothing,
            ctrl_c if moment == "after run" else nothing,
        )
    with pytest.raises(KeyboardInterrupt):
        batch.run()
    (only,) = found.state(job).runs
    if moment == "after run":
        # The job was finished. Its result may not be thrown away by hand.
        assert only.verdict is Verdict.COUNTED and only.reading.repaired
    else:
        assert only.verdict is Verdict.CANCELLED and only.needs_reason
        assert not only.reading.repaired


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_change_during_the_check_before_a_job_starts_nothing(
    world: MadeUp, strategy: str
) -> None:
    found, _ = world.one(strategy)
    changed = False

    def short() -> bool:
        nonlocal changed
        changed = True
        return True

    def compare() -> None:
        if changed:
            raise Stop("Something has changed")

    world.short, world.changed = short, compare
    assert run(world, found) == "stop: Something has changed"
    assert world.started == []


@pytest.mark.parametrize("strategy", AI)
def test_what_the_product_does_with_two_rare_answers(
    world: MadeUp, strategy: str
) -> None:
    """The protocol names both, because the search code is final."""
    world.passing["made-up-one"] = "2.4"
    for name, step, verdict in (
        ("first", http("gemini", 501), Verdict.STOP),
        ("second", http("gemini", 504, "61"), Verdict.OUTAGE),
    ):
        found = world.round([("made-up-one", (strategy,))], world.home / name)
        sent: list[int] = []
        world.before_job = lambda number, own=sent: own.append(  # type: ignore[misc]
            len(world.sent)
        )
        world.answers = iter([step])
        run(world, found)
        state = found.states()[0]
        assert state.runs[0].verdict is verdict
        saved = state.runs[0].report
        assert saved is not None and saved.ai is not None and saved.ai.requests == 1
        assert sent


# A serious answer is saved in three places: serious.json, the report and end.json

SERIOUS_ANSWERS: list[tuple[Any, str, Verdict]] = [
    (http("gemini", 402), "payment_required", Verdict.FINAL),
    (other_model("gemini"), "model_mismatch", Verdict.FINAL),
    (own_key("gemini"), "own_key", Verdict.FINAL),
    (http("gemini", 401), "authentication", Verdict.STOP),
    (http("gemini", 404), "model_unavailable", Verdict.STOP),
    (http("gemini", 400), "invalid_request", Verdict.STOP),
    (http("gemini", 499), "unknown", Verdict.STOP),
]
PLACES = ("early", "report", "end")
UNREADABLE = "a saved file could not be read"


def locked_files(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch, *names: str
) -> Callable[..., JobService]:
    """The files with these names cannot be written, and neither can any report."""
    real = batch_module.save

    def save(path: Path, value: object) -> None:
        if path.name in names:
            raise PermissionError("Another program has the file")
        real(path, value)

    def lost(*rest: Any) -> None:
        raise PermissionError("Another program has the file")

    def service(**options: Any) -> JobService:
        made = world.service(**options)
        made._commit = lost  # type: ignore[method-assign, assignment]
        return made

    monkeypatch.setattr(batch_module, "save", save)
    return service


@pytest.mark.parametrize("strategy", AI)
@pytest.mark.parametrize(("step", "kind", "verdict"), SERIOUS_ANSWERS)
def test_a_serious_answer_stays_if_only_the_end_can_be_saved(
    world: MadeUp,
    monkeypatch: pytest.MonkeyPatch,
    strategy: str,
    step: Answer,
    kind: str,
    verdict: Verdict,
) -> None:
    found, job = world.one(strategy)
    world.passing["made-up-one"] = "2.4"
    world.answers = iter([step])
    batch = world.batch(found)
    batch.service = locked_files(world, monkeypatch, "serious.json")
    with pytest.raises(Stop) as stop:
        batch.run()
    state = found.state(job)
    (only,) = state.runs
    assert only.report is None and not (only.folder / "serious.json").exists()
    assert only.end is not None and only.end.error == "PermissionError"
    assert (only.verdict, only.reading.causes) == (verdict, (kind,))
    assert len(world.sent) == 1 and kind in str(stop.value)
    # A decision allows no second run of a final job.
    ask_decisions(found, lambda question: "noted", world.said.append)
    assert found.state(job).final == (verdict is Verdict.FINAL)
    if verdict is Verdict.FINAL:
        assert world.batch(found).run() and len(world.started) == 1


@pytest.mark.parametrize("strategy", AI)
@pytest.mark.parametrize(("step", "kind", "verdict"), SERIOUS_ANSWERS)
def test_a_serious_answer_is_shown_if_nothing_can_be_saved(
    world: MadeUp,
    monkeypatch: pytest.MonkeyPatch,
    strategy: str,
    step: Answer,
    kind: str,
    verdict: Verdict,
) -> None:
    found = world.round([("made-up-one", (strategy,)), ("made-up-two", STRATEGIES)])
    world.passing["made-up-one"] = "2.4"
    world.answers = iter([step])
    batch = world.batch(found)
    batch.service = locked_files(world, monkeypatch, "serious.json", "end.json")
    with pytest.raises(PermissionError):
        batch.run()
    assert f"serious problem: {kind}" in world.screen
    assert "page of the provider" in world.screen
    # The whole batch has stopped, and nothing more was sent.
    assert len(world.started) == 1 and len(world.sent) == 1
    # Without any saved answer it is an outage. The user looks at the page first.
    (only,) = found.states()[0].runs
    assert only.verdict is Verdict.OUTAGE
    with pytest.raises(Stop, match="Decide first"):
        ask_decisions(found, lambda question: "no", world.said.append)


@pytest.mark.parametrize("strategy", AI)
@pytest.mark.parametrize("names", [("serious.json",), ("serious.json", "end.json")])
def test_an_own_key_in_a_log_stays_without_a_report(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch, strategy: str, names: tuple[str]
) -> None:
    """No request holds this answer. Only the report would name it."""
    found, job = world.one(strategy)
    world.hook = once("install", 1, CommandResult(1, stderr=GROQ_KEY.encode()))
    batch = world.batch(found)
    batch.service = locked_files(world, monkeypatch, *names)
    with pytest.raises((Stop, PermissionError)):
        batch.run()
    (only,) = found.state(job).runs
    if len(names) == 1:
        assert only.verdict is Verdict.FINAL
        assert only.reading.causes == ("own_key",)
    else:
        assert "serious problem: own_key" in world.screen
    assert GROQ_KEY not in world.screen and not world.sent


@pytest.mark.parametrize("strategy", AI)
def test_ctrl_c_during_the_early_save_is_not_lost(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch, strategy: str
) -> None:
    found, job = world.one(strategy)
    world.passing["made-up-one"] = "2.4"
    world.answers = iter([http("gemini", 402)])
    real = batch_module.save

    def save(path: Path, value: object) -> None:
        if path.name == "serious.json":
            raise KeyboardInterrupt
        real(path, value)

    monkeypatch.setattr(batch_module, "save", save)
    run(world, found)
    (only,) = found.state(job).runs
    assert only.report is not None and only.report.outcome == "cancelled"
    assert only.verdict is Verdict.FINAL
    assert only.reading.causes == ("payment_required",)


def finished_run(world: MadeUp, strategy: str) -> tuple[Round, Job, Path]:
    found, job = world.one(strategy)
    world.passing["made-up-one"] = "2.4"
    assert run(world, found) == "done"
    (only,) = found.state(job).runs
    assert only.verdict is Verdict.COUNTED
    return found, job, only.folder


def put(folder: Path, place: str, kind: str) -> None:
    """Let one of the three places name this answer."""
    if place == "early":
        (folder / "serious.json").write_text(json.dumps({"kinds": [kind]}))
        return
    path = folder / "end.json"
    end = json.loads(path.read_bytes())
    if place == "end":
        end["serious"] = [kind]
    else:
        report = folder / "job" / "report.json"
        value = json.loads(report.read_bytes())
        value["ai"]["details"]["ai"]["steps"][0]["problem"] = kind
        report.write_text(json.dumps(value))
        end["report_sha256"] = batch_module.digest(report.read_bytes())
    path.write_text(json.dumps(end))


def spoil(folder: Path, place: str, how: str) -> None:
    path = {
        "early": folder / "serious.json",
        "report": folder / "job" / "report.json",
        "end": folder / "end.json",
    }[place]
    if how == "missing":
        path.unlink(missing_ok=True)
    else:
        path.write_bytes({"empty": b"", "half": b'{"kinds":', "other": b"[]"}[how])


@pytest.mark.parametrize("strategy", AI)
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("others", ["nothing", "another answer"])
def test_the_most_serious_of_the_three_places_wins(
    world: MadeUp, strategy: str, place: str, others: str
) -> None:
    found, job, folder = finished_run(world, strategy)
    if others == "another answer":
        for other in set(PLACES) - {place}:
            put(folder, other, "authentication")
        (only,) = found.state(job).runs
        assert only.reading.causes == ("authentication",)
    put(folder, place, "payment_required")
    state = found.state(job)
    assert state.runs[0].verdict is Verdict.FINAL and state.final
    assert state.runs[0].reading.causes == ("payment_required",)


def test_an_answer_in_a_report_that_was_changed_later_still_counts(
    world: MadeUp,
) -> None:
    found, job, folder = finished_run(world, "ai")
    end = (folder / "end.json").read_bytes()
    put(folder, "report", "payment_required")
    # Now the hash in the end belongs to another report.
    (folder / "end.json").write_bytes(end)
    (only,) = found.state(job).runs
    assert only.verdict is Verdict.FINAL and only.report is None
    assert only.reading.causes == ("payment_required", UNREADABLE)


@pytest.mark.parametrize("kind", ["payment_required", "authentication"])
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("how", ["missing", "empty", "half", "other"])
def test_a_bad_file_never_hides_an_answer_of_another_place(
    world: MadeUp, kind: str, place: str, how: str
) -> None:
    found, job, folder = finished_run(world, "ai")
    put(folder, place, kind)
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    others = [other for other in PLACES if other != place]
    for bad in ([others[0]], [others[1]], others):
        for path, data in before.items():
            path.write_bytes(data)
        for other in bad:
            spoil(folder, other, how)
        (only,) = found.state(job).runs
        final = kind == "payment_required"
        assert only.verdict is (Verdict.FINAL if final else Verdict.STOP)
        assert only.reading.causes in ((kind,), (kind, UNREADABLE))
        assert how == "missing" or UNREADABLE in only.reading.causes
        assert only.needs_reason


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize(
    "data", [b"", b'{"kinds":', b"[]", b'{"kinds": ["new"]}', b'{"kinds": []}']
)
def test_a_bad_file_without_any_known_answer_stops_the_script(
    world: MadeUp, place: str, data: bytes
) -> None:
    """Nobody knows what it said, so it is no outage and no result."""
    found, job, folder = finished_run(world, "ai")
    name = {"early": "serious.json", "report": "job/report.json", "end": "end.json"}
    (folder / name[place]).write_bytes(data)
    with pytest.raises(Stop, match="cannot be read or was changed"):
        found.state(job)


def test_a_report_that_cannot_be_read_back_does_not_lose_the_end(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report was published, but another program keeps it locked."""
    found, job = world.one("ai")
    world.passing["made-up-one"] = "2.4"
    world.answers = iter([http("gemini", 402)])

    def locked(path: Path) -> None:
        raise PermissionError("Another program has the file")

    monkeypatch.setattr(batch_module, "keep", locked)
    assert "payment_required" in run(world, found)
    (only,) = found.state(job).runs
    saved = json.loads((only.folder / "end.json").read_bytes())
    assert saved["serious"] == ["payment_required"]
    assert only.verdict is Verdict.FINAL


# An own key in the output of an install, read from the attempt in the report


def no_key_anywhere(world: MadeUp, folder: Path) -> None:
    files = [path for path in folder.rglob("*") if path.is_file()]
    assert files and GROQ_KEY not in world.screen
    for path in files:
        data = path.read_bytes()
        assert GROQ_KEY.encode() not in data and GROQ_KEY[8:].encode() not in data


def lose_the_logs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The first logs.txt cannot be written. By then report.json is prepared."""
    real = job_output._write
    lost: list[str] = []

    def write(path: Path, text: str) -> None:
        if path.name == "logs.txt" and not lost:
            lost.append(path.name)
            raise PermissionError("Another program has the file")
        real(path, text)

    monkeypatch.setattr(job_output, "_write", write)
    return lost


def press_after_the_key(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Ctrl-C after the key was found and before the report is made."""
    real = repair.replace
    pressed: list[str] = []

    def changed(item: Any, **values: Any) -> Any:
        if values.get("logs") == repair.NOT_SHOWN and not pressed:
            pressed.append("Ctrl-C")
            signal.raise_signal(signal.SIGINT)
        return real(item, **values)

    monkeypatch.setattr(repair, "replace", changed)
    return pressed


@pytest.mark.parametrize("strategy", AI)
@pytest.mark.parametrize("number", [1, 2])
@pytest.mark.parametrize("trouble", [lose_the_logs, press_after_the_key])
def test_an_own_key_in_a_log_stays_final_in_trouble(
    world: MadeUp,
    monkeypatch: pytest.MonkeyPatch,
    strategy: str,
    number: int,
    trouble: Callable[[pytest.MonkeyPatch], list[str]],
) -> None:
    found, job = world.one(strategy)
    world.passing["made-up-one"] = "2.4"
    world.hook = once("install", number, CommandResult(1, stderr=GROQ_KEY.encode()))
    happened = trouble(monkeypatch)
    ended = run(world, found)
    state = found.state(job)
    (only,) = state.runs
    assert happened and only.verdict is Verdict.FINAL and state.final
    assert "own_key" in only.reading.causes and "own_key" in ended
    assert only.end is not None and only.end.serious == ("own_key",)
    no_key_anywhere(world, only.folder)
    ask_decisions(found, lambda question: "noted", world.said.append)
    assert world.batch(found).run() and len(world.started) == 1


@pytest.mark.parametrize("trouble", [lose_the_logs, press_after_the_key, None])
def test_the_rules_do_not_search_the_logs_for_own_keys(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch, trouble: Any
) -> None:
    """They send nothing, so the key ends no job. It is still never saved or shown."""
    found, job = world.one("rule")
    world.passing["made-up-one"] = "2.4"
    world.hook = once("install", 2, CommandResult(1, stderr=GROQ_KEY.encode()))
    if trouble is not None:
        trouble(monkeypatch)
    run(world, found)
    only = found.state(job).runs[0]
    assert "own_key" not in only.reading.causes
    no_key_anywhere(world, only.folder)


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize(
    ("code", "interruption"), [(1, None), (None, "interrupted"), (None, "timeout")]
)
def test_a_package_cannot_print_the_sentence_of_the_product(
    world: MadeUp, strategy: str, code: int | None, interruption: Any
) -> None:
    """Exactly the same as with any other text of the same length."""
    seen = []
    for name, text in (("a", repair.NOT_SHOWN), ("b", "x" * len(repair.NOT_SHOWN))):
        found = world.round([("made-up-one", (strategy,))], world.home / name)
        world.passing["made-up-one"] = "2.4"
        world.answers = iter(())
        world.hook = once(
            "install", 2, CommandResult(code, text.encode(), interruption=interruption)
        )
        assert run(world, found) == "done"
        only = found.states()[0].runs[0]
        assert only.report is not None
        assert text in "".join(item.logs for item in only.report.attempts)
        reading = only.reading
        seen.append((reading.verdict, reading.causes, reading.notes, reading.repaired))
    assert seen[0] == seen[1] and seen[0][0] is Verdict.COUNTED


# Damaged ends


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("value", [0, 1, "", "yes", None, []])
@pytest.mark.parametrize("name", ["slept", "ctrl_c", "after"])
def test_only_a_real_yes_or_no_is_read_from_an_end(
    world: MadeUp, strategy: str, value: object, name: str
) -> None:
    found, job = finished(world, strategy)
    path = found.state(job).runs[0].folder / "end.json"
    wrong = {"passed": value} if name == "after" else value
    rewrite(path, lambda saved: saved.update({name: wrong}))
    with pytest.raises(Stop, match="cannot be read or was changed"):
        found.state(job)


@pytest.mark.parametrize("name", ["serious.json", "report.json", "end.json"])
def test_a_place_that_cannot_even_be_looked_at_hides_nothing(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    found, job, folder = finished_run(world, "ai")
    for place in PLACES:
        put(folder, place, "payment_required")
    real = Path.stat

    def stat(path: Path, **options: Any) -> Any:
        if path.name == name:
            raise PermissionError("No access")
        return real(path, **options)

    monkeypatch.setattr(Path, "stat", stat)
    (only,) = found.state(job).runs
    assert only.verdict is Verdict.FINAL
    assert only.reading.causes == ("payment_required", UNREADABLE)


def test_the_error_of_a_failed_save_is_not_shown(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch
) -> None:
    found, _ = world.one("ai")
    world.passing["made-up-one"] = "2.4"
    world.answers = iter([http("gemini", 402)])
    real = batch_module.save

    def save(path: Path, value: object) -> None:
        if path.name in ("serious.json", "end.json"):
            raise PermissionError(13, "No access", "D:/my-private-folder")
        real(path, value)

    monkeypatch.setattr(batch_module, "save", save)
    with pytest.raises(PermissionError):
        world.batch(found).run()
    assert "payment_required" in world.screen
    assert "private" not in world.screen and "No access" not in world.screen


# An own key that could have stayed unnoticed


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_run_without_a_look_at_every_log_is_named(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch, strategy: str
) -> None:
    from scripts.comparison import report

    found, job = world.one(strategy)
    world.passing["made-up-one"] = "2.4"
    world.hook = once("install", 2, ctrl_c)
    assert run(world, found) == "ctrl-c"
    text = report.unnoticed_key([found.state(job)])
    if strategy == "rule":
        assert text == ""
    else:
        assert f"job 1 (made-up-one, {strategy}), run-1" in text
        assert "own key" in text and GROQ_KEY not in text
    state = found.state(job)
    result = report.result_of(state, world.cases["made-up-one"], world.fixed)
    for private in (False, True):
        whole = "\n".join(report.body([state], [result], set(), private=private))
        assert ("could have stayed unnoticed" in whole) == (strategy != "rule")


@pytest.mark.parametrize("name", ["report.json", "logs.txt"])
def test_a_run_without_its_files_is_named(world: MadeUp, name: str) -> None:
    from scripts.comparison import report

    found, job, folder = finished_run(world, "ai")
    assert report.unnoticed_key([found.state(job)]) == ""
    (folder / "job" / name).unlink()
    (folder / "end.json").unlink()
    assert "run-1" in report.unnoticed_key([found.state(job)])


def test_a_final_own_key_is_not_named_as_unnoticed(world: MadeUp) -> None:
    from scripts.comparison import report

    found, job = world.one("ai")
    world.hook = once("install", 1, CommandResult(1, stderr=GROQ_KEY.encode()))
    run(world, found)
    state = found.state(job)
    assert state.runs[0].verdict is Verdict.FINAL
    assert report.unnoticed_key([state]) == ""
    assert ["Cause: own_key", 0, 1, 0] in report.events([state])


def test_only_the_exact_sentence_of_the_product_is_an_own_key() -> None:
    from scripts.comparison.verdict import _held_own_key

    found = repair.Attempt(
        "baseline",
        repair.JobState.UNAVAILABLE,
        "install",
        None,
        repair.NOT_SHOWN,
        interruption="execution.interrupted",
    )
    assert _held_own_key(found)
    # An install without enough time has no classification either.
    assert not _held_own_key(repair._budget_expired("baseline", "install"))
    for text in ("", repair.NOT_SHOWN + ".", "Not shown", "x " + repair.NOT_SHOWN):
        assert not _held_own_key(repair.replace(found, logs=text))
    # Every other state is an install that ran, so a package can have printed this.
    for state in repair.JobState:
        if state is not repair.JobState.UNAVAILABLE:
            assert not _held_own_key(repair.replace(found, state=state))


def test_a_final_job_without_a_report_needs_no_check(
    world: MadeUp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It never runs again, so nobody has to look for an own key."""
    from scripts.comparison import report

    found, job = world.one("ai")
    world.answers = iter([http("gemini", 402)])
    batch = world.batch(found)
    batch.service = locked_files(world, monkeypatch, "serious.json")
    with pytest.raises(Stop):
        batch.run()
    state = found.state(job)
    assert state.runs[0].report is None and state.final
    assert report.unnoticed_key([state]) == ""


def test_a_later_answer_never_removes_an_earlier_one(tmp_path: Path) -> None:
    serious = batch_module._Serious(tmp_path / "serious.json")
    serious.note(["payment_required"])
    serious.note([None, "rate_limited"])
    serious.note(["authentication"])
    assert serious.kinds == ("authentication", "payment_required")
    saved = json.loads((tmp_path / "serious.json").read_bytes())
    assert saved == {"kinds": ["authentication", "payment_required"]}
