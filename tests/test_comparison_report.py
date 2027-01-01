"""Tests for the tables of `report`. The expected numbers were worked out by hand."""

import signal
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from comparison_world import MadeUp, tree
from test_ai_failover import broken, http
from test_comparison_run import BROKEN_ORACLE, KILLED, NO_DOCKER, TIMEOUT, once

from reproproof import ai_failover
from reproproof.environment import CommandResult
from scripts import measure_harder_cases as measuring
from scripts.comparison import report
from scripts.comparison.private import Stop
from scripts.comparison.report import Change, Result
from scripts.comparison.rounds import STRATEGIES, Job, Round, Run, State
from scripts.comparison.verdict import TIME_EXPIRED, End, Reading, Verdict


def job(case: str, strategy: str, **values: Any) -> Result:
    kind = "control" if case == "control" else "easy" if case == "easy" else "harder"
    ending = values.pop("ending", report.REPAIRED)
    return Result(1, case, kind, strategy, values.pop("place", 1), ending, **values)


def moved(place: int, step: str = "minor") -> Change:
    return Change("made-up", "1.0", "1.1", place, step)


# Three cases. Case one was repaired by all three, case two not by the AI.
JOBS = [
    job("one", "rule", tries=1, second_checks=1, seconds=10.0, changes=(moved(1),)),
    job("two", "rule", tries=5, second_checks=1, seconds=50.0, changes=(moved(5),)),
    job("three", "rule", ending=report.NOT_REPAIRED, tries=8, seconds=90.0),
    job(
        "one", "ai", tries=2, second_checks=1, seconds=20.0, waiting_seconds=4.0,
        requests=3, tokens=900, changes=(moved(2, "patch"), moved(4, "major")),
    ),
    job("two", "ai", ending=report.NOT_REPAIRED, tries=8, seconds=100.0, requests=8,
        failed_requests=2, tokens=5_000, tokens_estimated=True),
    job("three", "ai", tries=1, seconds=500.0, comparable=False, requests=8,
        marks=("outage in the last run",), changes=(moved(1),)),
    job("one", "hybrid", tries=1, second_checks=1, seconds=12.0, changes=(moved(1),)),
    job("two", "hybrid", tries=4, second_checks=2, seconds=40.0, requests=1, tokens=300,
        marks=("wrong answer of the model",), changes=(moved(3, "patch"),)),
    job("three", "hybrid", ending=report.LAST_OUTAGE, seconds=30.0, comparable=False),
]  # fmt: skip


def rows(table: list[list[object]]) -> dict[object, list[object]]:
    return {row[0]: row[1:] for row in table}


def test_the_rates_by_hand() -> None:
    assert rows(report.rates(JOBS, {"one", "two", "three"})) == {
        "Repaired": ["2 of 3", "2 of 3", "2 of 3"],
        "Repaired, without marked repairs": ["2 of 3", "1 of 3", "1 of 3"],
        "Repaired within 1 tries": ["1 of 3", "0 of 3", "1 of 3"],
        "Repaired within 2 tries": ["1 of 3", "1 of 3", "1 of 3"],
        "Repaired within 4 tries": ["1 of 3", "1 of 3", "2 of 3"],
        "Repaired within 8 tries": ["2 of 3", "1 of 3", "2 of 3"],
    }
    # A case that cannot be repaired is in neither number.
    assert rows(report.rates(JOBS, {"one", "two"}))["Repaired"] == [
        "2 of 2",
        "1 of 2",
        "2 of 2",
    ]


def test_the_effort_by_hand() -> None:
    assert rows(report.costs(JOBS)) == {
        "Jobs that are compared": [3, 2, 2],
        "Tries, all": [14, 10, 5],
        "Second checks, all": [2, 1, 3],
        "Time, median (s)": [50.0, 60.0, 26.0],
        "Time, all (s)": [150.0, 120.0, 52.0],
        "Waiting for the AI service, all (s)": [0.0, 4.0, 0.0],
        "AI requests, time of all (s)": [0.0, 0.0, 0.0],
        "AI requests": [0, 11, 1],
        "AI requests without a usable answer": [0, 2, 0],
        "Tokens": ["0", "5900 (some estimated)", "300"],
        # The largest distance of the two changes counts.
        "Largest distance of each repair, median (places)": [3.0, 4, 2.0],
        "Repairs with a major / minor / patch change": [
            "0 / 2 / 0",
            "1 / 0 / 0",
            "0 / 1 / 1",
        ],
        "Repairs with 1 / more changed packages": ["2 / 0", "0 / 1", "2 / 0"],
    }


def test_only_cases_that_all_three_repaired() -> None:
    own = report.repaired_by_all(JOBS)
    # Case three was repaired in a run with an outage, which cannot be compared.
    assert {item.case for item in own} == {"one"} and len(own) == 3


def test_the_times_by_place() -> None:
    jobs = [
        job("one", "rule", place=1, seconds=10.0),
        job("two", "rule", place=1, seconds=30.0),
        job("one", "ai", place=2, seconds=5.0),
        job("two", "ai", place=2, seconds=500.0, comparable=False),
    ]
    assert [row[1:] for row in report.by_place(jobs)] == [
        [20.0, "-", "-"],
        ["-", 5.0, "-"],
        ["-", "-", "-"],
    ]


@pytest.mark.parametrize(
    ("before", "after", "step"),
    [
        ("1.2.3", "2.0", "major"),
        ("1.2", "1.3.1", "minor"),
        ("1.2.3", "1.2.4", "patch"),
        ("1.2", "1.2.0.1", "patch"),
        ("5.9.7", "6.0.0", "major"),
        ("1.2", "1.2.post1", "patch"),
    ],
)
def test_the_kind_of_a_version_change(before: str, after: str, step: str) -> None:
    assert report._step(before, after) == step


# From real saved jobs


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MadeUp:
    monkeypatch.setattr(ai_failover, "DEFAULT_WAIT", 0.0)
    monkeypatch.setattr(measuring, "load_frozen", lambda path: ([], set()))
    return MadeUp(
        tmp_path, monkeypatch, {"made-up-one": "harder", "made-up-two": "control"}
    )


def results(world: MadeUp, found: Round) -> dict[tuple[str, str], Result]:
    return {
        (state.job.case, state.job.strategy): report.result_of(
            state, world.cases[state.job.case], world.fixed
        )
        for state in found.states()
    }


def finish(world: MadeUp, found: Round) -> None:
    while not world.batch(found).run():
        pass


def test_the_numbers_of_real_jobs(world: MadeUp) -> None:
    world.passing["made-up-one"] = "2.4"
    found = world.round()
    finish(world, found)
    seen = results(world, found)
    for strategy, tries, by in (
        ("rule", None, "rules"),
        ("ai", 1, "AI"),
        ("hybrid", None, None),
    ):
        item = seen["made-up-one", strategy]
        assert item.repaired and item.comparable and item.marks == ()
        # 2.1 is the nearest version, so 2.4 is at place 4.
        assert [
            (c.package, c.before, c.after, c.place, c.step) for c in item.changes
        ] == [("made-up-one", "2.0", "2.4", 4, "minor")]
        assert item.distance == 4 and item.second_checks == 1
        assert tries is None or item.tries == tries
        assert by is None or item.suggested_by == by
        assert item.suggested_by in ("rules", "AI", "rules and AI")
        control = seen["made-up-two", strategy]
        assert control.ending == report.COMPATIBLE and not control.repaired
    assert seen["made-up-one", "rule"].requests == 0
    assert seen["made-up-one", "ai"].requests == 1


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("repair", [True, False])
def test_an_outage_in_the_last_run(world: MadeUp, strategy: str, repair: bool) -> None:
    """Also in the last allowed run a verified repair is real, but it is marked."""
    found = world.round([("made-up-one", (strategy,))])
    world.passing["made-up-one"] = "2.1" if repair else None

    def sleep() -> None:
        world.computer.asleep += 5.0

    world.hook = once("install", 1, sleep)
    finish(world, found)
    (item,) = results(world, found).values()
    assert not item.comparable
    if repair:
        assert item.repaired and item.marks == ("outage in the last run",)
    else:
        assert item.ending == report.LAST_OUTAGE
    # Every one of the three failures is listed, also the final one.
    text = report.failures_table(found.states())
    assert text.count("the computer slept") == 3
    assert text.count("found, not counted") == (2 if repair else 0)


def test_a_wrong_answer_is_marked_but_compared(world: MadeUp) -> None:
    found = world.round([("made-up-one", ("hybrid", "ai"))])
    world.passing["made-up-one"] = "2.4"
    world.answers = iter([broken("gemini")] * 4)
    finish(world, found)
    seen = results(world, found)
    hybrid, only_ai = (seen["made-up-one", name] for name in ("hybrid", "ai"))
    assert hybrid.repaired and hybrid.comparable
    assert hybrid.marks == ("wrong answer of the model",)
    assert hybrid.suggested_by == "rules"
    assert hybrid.failed_requests == 2
    assert only_ai.ending == report.NOT_REPAIRED


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_serious_stop_never_counts_as_repaired(world: MadeUp, strategy: str) -> None:
    found = world.round([("made-up-one", (strategy,))])
    finish(world, found)
    (state,) = found.states()
    run = state.runs[0]
    assert run.reading.repaired
    for verdict in (Verdict.FINAL, Verdict.STOP):
        other = replace(run, reading=replace(run.reading, verdict=verdict))
        ended = replace(state, runs=(other,) * 3)
        item = report.result_of(ended, world.cases["made-up-one"], world.fixed)
        assert item.ending == report.SERIOUS and not item.comparable
        assert "stop" in report.failures_table([ended])


def test_a_false_repair_of_the_control_is_reported(world: MadeUp) -> None:
    world.kinds = {**world.kinds, "made-up-two": "harder"}
    world.passing["made-up-two"] = "2.1"
    found = world.round([("made-up-two", ("rule",))])
    finish(world, found)
    (item,) = results(world, found).values()
    assert item.ending == report.FALSE_REPAIR and not item.repaired


def test_everything_that_went_wrong_is_counted(world: MadeUp) -> None:
    found = world.round([("made-up-one", ("rule", "ai"))])
    world.passing["made-up-one"] = "2.2"
    # One lost start, one server error that a second request repaired, one slow step.
    world.answers = iter([http("gemini", 503)])

    def before(number: int) -> None:
        hooks: dict[int, Callable[[str, int], Any]] = {
            1: once("start", 2, NO_DOCKER),
            2: once("install", 2, TIMEOUT),
        }
        world.hook = hooks.get(number, lambda *_: None)

    world.before_job = before
    finish(world, found)
    seen = rows(report.events(found.states()))
    # The numbers are for rule, ai and hybrid.
    assert seen["Runs, all"] == [2, 1, 0]
    assert seen["Runs that ended as: outage"] == [1, 0, 0]
    assert seen["Cause: Docker or the package index was lost"] == [1, 0, 0]
    assert seen["Happened: step over its time limit"] == [0, 1, 0]
    assert seen["Single AI request: unavailable"] == [0, 1, 0]
    assert seen["Seconds lost to dead IPv6, at least"] == [0, 0, 0]


def test_the_cases_of_the_groups_and_the_places_after_eight_stay_private() -> None:
    private = {"repairable_only_later": ["three"], "slow_cases": []}
    text = report.private_part(
        JOBS, {"one", "two"}, {"A": ["one"], "B": ["two"], "C": ["three"]}, private, 1
    )
    assert "Cases of group B with a similar cause: 1 of 1." in text
    with_later, without = text.split("## Repairs, without these cases")
    assert "| Repaired | 2 of 3 | 2 of 3 | 2 of 3 |" in with_later
    assert "| Repaired | 2 of 2 | 1 of 2 | 2 of 2 |" in without
    group = without.split("## Group C: repairs")[1]
    assert "| Repaired | 0 of 1 | 1 of 1 | 0 of 1 |" in group


def test_the_report_says_what_it_does_not_show() -> None:
    text = " ".join(report.TEXTS)
    for part in (
        "no winner",
        "Days 59 to 65",
        "Groups A and B mostly",
        "used during development",
        "first 3 tries",
        "ormsgpack is one of the cases",
        "outages was not part",
        "conflicts between lines",
        "lower bound",
    ):
        assert part in text
    assert Counter(report.TEXTS).most_common(1)[0][1] == 1


def test_extra_tries_count_as_tries(world: MadeUp) -> None:
    found = world.round([("made-up-one", ("rule",))])
    finish(world, found)
    (state,) = found.states()
    assert state.runs[0].report is not None and state.runs[0].report.search is not None
    state.runs[0].report.search.used.update(
        {"normal": 8, "extra": 2, "second check": 1}
    )
    item = report.result_of(state, world.cases["made-up-one"], world.fixed)
    assert (item.tries, item.second_checks) == (10, 1)


def test_the_lost_seconds_belong_to_their_strategy(world: MadeUp) -> None:
    found = world.round([("made-up-one", ("rule", "ai", "hybrid"))])
    finish(world, found)
    states = found.states()
    changed = []
    for state, seconds in zip(states, (4.0, 0.0, 2.5), strict=True):
        run = state.runs[0]
        assert run.report is not None
        lost = [
            SimpleNamespace(lost_seconds=item) for item in (seconds, 1.0) if seconds
        ]
        saved = run.report.model_copy(update={"ipv4_fallbacks": lost})
        changed.append(replace(state, runs=(replace(run, report=saved),)))
    seen = rows(report.events(changed))
    assert seen["Seconds lost to dead IPv6, at least"] == [5.0, 0, 3.5]
    assert seen["IPv4 replaced IPv6"] == [2, 0, 2]


# From the Codex review


def test_the_middle_is_the_median_and_not_the_mean() -> None:
    jobs = [
        job(name, "rule", ending=report.NOT_REPAIRED, seconds=s)
        for name, s in (("a", 1.0), ("b", 2.0), ("c", 90.0))
    ]
    seen = rows(report.costs(jobs))
    assert seen["Time, median (s)"][0] == 2.0 and seen["Time, all (s)"][0] == 93.0
    assert report.by_place(jobs)[0][1:] == [2.0, "-", "-"]
    # A rounded zero is a number, and not a missing value.
    assert (
        report.by_place([job("a", "rule", ending=report.NOT_REPAIRED, seconds=0.01)])[
            0
        ][1]
        == 0.0
    )


def test_the_tokens_of_repeated_runs_are_reported(world: MadeUp) -> None:
    found = world.round([("made-up-one", ("ai",))])
    world.answers = iter([http("gemini", 503)] * 2)
    finish(world, found)
    (state,) = found.states()
    used = [run.report.ai.tokens for run in state.runs if run.report and run.report.ai]
    assert len(used) == 2 and min(used) > 0
    seen = rows(report.events([state]))
    assert seen["Tokens, all runs"] == [0, sum(used), 0]
    assert seen["AI requests, all runs"] == [0, 3, 0]
    assert seen["Runs with some estimated tokens"] == [0, 1, 0]


def test_places_are_unknown_with_other_or_missing_index_data(world: MadeUp) -> None:
    """An earlier round is reported, but its index data may be gone by then."""
    found = world.round([("made-up-one", ("rule",))])
    finish(world, found)
    (state,) = found.states()
    case = world.cases["made-up-one"]

    def other(name: str) -> Any:
        saved = world.fixed(name)
        return replace(saved, index_sha256=dict.fromkeys(saved.index_sha256, "0" * 64))

    def missing(name: str) -> Any:
        raise Stop("The index data is gone")

    known = report.result_of(state, case, world.fixed)
    assert known.distance is not None and known.repaired
    for loader in (other, missing):
        item = report.result_of(state, case, loader)
        assert item.changes and [change.place for change in item.changes] == [None]
        assert item.distance is None
        # Nothing else depends on the index data.
        assert replace(item, changes=known.changes) == known
        text = report.table("x", report.costs([item])) + report.jobs_table(
            [state], [item]
        )
        assert "place 1" not in text


# Facts about runs


def saved(
    *, name: str = "run-1", verdict: Verdict = Verdict.COUNTED, causes: Any = ()
) -> Run:
    """A run without a report, as after a crash."""
    notes = Counter({"step over its time limit": 2})
    reading = Reading(verdict=verdict, causes=causes, notes=notes)
    return Run(Path(name), {}, None, End(None, False, False), reading, None)


def made_up_states() -> list[State]:
    """One state for each of `JOBS`, and two runs for the last one."""
    outage = saved(verdict=Verdict.OUTAGE, causes=("the computer slept",))
    states = [
        State(Job(number, item.case, item.strategy, item.place), (saved(),), 3)
        for number, item in enumerate(JOBS, 1)
    ]
    return [*states[:-1], replace(states[-1], runs=(outage, saved(name="run-2")))]


# Made with the code before the facts about runs were added.
OLD_TABLES = """\
## How the jobs ended

|  | rule | ai | hybrid |
| --- | --- | --- | --- |
| not repaired | 1 | 1 | 0 |
| not repaired, the last run had an outage or was stopped | 0 | 0 | 1 |
| repaired | 2 | 2 | 2 |

## Repairs, harder and easy cases

|  | rule | ai | hybrid |
| --- | --- | --- | --- |
| Repaired | 2 of 2 | 1 of 2 | 2 of 2 |
| Repaired, without marked repairs | 2 of 2 | 1 of 2 | 1 of 2 |
| Repaired within 1 tries | 1 of 2 | 0 of 2 | 1 of 2 |
| Repaired within 2 tries | 1 of 2 | 1 of 2 | 1 of 2 |
| Repaired within 4 tries | 1 of 2 | 1 of 2 | 2 of 2 |
| Repaired within 8 tries | 2 of 2 | 1 of 2 | 2 of 2 |

## Effort, harder and easy cases

|  | rule | ai | hybrid |
| --- | --- | --- | --- |
| Jobs that are compared | 3 | 2 | 2 |
| Tries, all | 14 | 10 | 5 |
| Second checks, all | 2 | 1 | 3 |
| Time, median (s) | 50.0 | 60.0 | 26.0 |
| Time, all (s) | 150.0 | 120.0 | 52.0 |
| Waiting for the AI service, all (s) | 0.0 | 4.0 | 0.0 |
| AI requests, time of all (s) | 0.0 | 0.0 | 0.0 |
| AI requests | 0 | 11 | 1 |
| AI requests without a usable answer | 0 | 2 | 0 |
| Tokens | 0 | 5900 (some estimated) | 300 |
| Largest distance of each repair, median (places) | 3.0 | 4 | 2.0 |
| Repairs with a major / minor / patch change | 0 / 2 / 0 | 1 / 0 / 0 | 0 / 1 / 1 |
| Repairs with 1 / more changed packages | 2 / 0 | 0 / 1 | 2 / 0 |

## Repairs, harder cases

|  | rule | ai | hybrid |
| --- | --- | --- | --- |
| Repaired | 2 of 2 | 1 of 2 | 2 of 2 |
| Repaired, without marked repairs | 2 of 2 | 1 of 2 | 1 of 2 |
| Repaired within 1 tries | 1 of 2 | 0 of 2 | 1 of 2 |
| Repaired within 2 tries | 1 of 2 | 1 of 2 | 1 of 2 |
| Repaired within 4 tries | 1 of 2 | 1 of 2 | 2 of 2 |
| Repaired within 8 tries | 2 of 2 | 1 of 2 | 2 of 2 |

## Effort, harder cases

|  | rule | ai | hybrid |
| --- | --- | --- | --- |
| Jobs that are compared | 3 | 2 | 2 |
| Tries, all | 14 | 10 | 5 |
| Second checks, all | 2 | 1 | 3 |
| Time, median (s) | 50.0 | 60.0 | 26.0 |
| Time, all (s) | 150.0 | 120.0 | 52.0 |
| Waiting for the AI service, all (s) | 0.0 | 4.0 | 0.0 |
| AI requests, time of all (s) | 0.0 | 0.0 | 0.0 |
| AI requests | 0 | 11 | 1 |
| AI requests without a usable answer | 0 | 2 | 0 |
| Tokens | 0 | 5900 (some estimated) | 300 |
| Largest distance of each repair, median (places) | 3.0 | 4 | 2.0 |
| Repairs with a major / minor / patch change | 0 / 2 / 0 | 1 / 0 / 0 | 0 / 1 / 1 |
| Repairs with 1 / more changed packages | 2 / 0 | 0 / 1 | 2 / 0 |

## Effort, only cases that all three strategies repaired

|  | rule | ai | hybrid |
| --- | --- | --- | --- |
| Jobs that are compared | 1 | 1 | 1 |
| Tries, all | 1 | 2 | 1 |
| Second checks, all | 1 | 1 | 1 |
| Time, median (s) | 10.0 | 20.0 | 12.0 |
| Time, all (s) | 10.0 | 20.0 | 12.0 |
| Waiting for the AI service, all (s) | 0.0 | 4.0 | 0.0 |
| AI requests, time of all (s) | 0.0 | 0.0 | 0.0 |
| AI requests | 0 | 3 | 0 |
| AI requests without a usable answer | 0 | 0 | 0 |
| Tokens | 0 | 900 | 0 |
| Largest distance of each repair, median (places) | 1 | 4 | 1 |
| Repairs with a major / minor / patch change | 0 / 1 / 0 | 1 / 0 / 0 | 0 / 1 / 0 |
| Repairs with 1 / more changed packages | 1 / 0 | 0 / 1 | 1 / 0 |

## Time by the place inside a case

|  | rule | ai | hybrid |
| --- | --- | --- | --- |
| Time of the jobs at place 1, median (s) | 50.0 | 60.0 | 26.0 |
| Time of the jobs at place 2, median (s) | - | - | - |
| Time of the jobs at place 3, median (s) | - | - | - |

## What happened in all runs

|  | rule | ai | hybrid |
| --- | --- | --- | --- |
| Cause: the computer slept | 0 | 0 | 1 |
| Happened: step over its time limit | 6 | 6 | 8 |
| Runs that ended as: outage | 0 | 0 | 1 |
| Runs, all | 3 | 3 | 4 |
| Seconds lost to dead IPv6, at least | 0 | 0 | 0 |

## Runs with an outage, a stop or a pause

| Job | Case | Strategy | Run | Ending | Cause | Repair | Reason |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 9 | three | hybrid | run-1 | outage | the computer slept | - | - |

**An own key in the output of an install could have stayed unnoticed in: job 9 (three, hybrid), run-1.** The run was stopped by hand, or its files are missing. The protocol says what the user checks then.

## All jobs

| Job | Case | Strategy | Ending | Marked | Suggested by | Tries | Seconds | Changes | Runs |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | one | rule | repaired | - | - | 1 | 10.0 | made-up 1.0 -> 1.1 (place 1, minor) | 1 |
| 1 | two | rule | repaired | - | - | 5 | 50.0 | made-up 1.0 -> 1.1 (place 5, minor) | 1 |
| 1 | three | rule | not repaired | - | - | 8 | 90.0 | - | 1 |
| 1 | one | ai | repaired | - | - | 2 | 20.0 | made-up 1.0 -> 1.1 (place 2, patch), made-up 1.0 -> 1.1 (place 4, major) | 1 |
| 1 | two | ai | not repaired | - | - | 8 | 100.0 | - | 1 |
| 1 | three | ai | repaired | outage in the last run | - | 1 | 500.0 | made-up 1.0 -> 1.1 (place 1, minor) | 1 |
| 1 | one | hybrid | repaired | - | - | 1 | 12.0 | made-up 1.0 -> 1.1 (place 1, minor) | 1 |
| 1 | two | hybrid | repaired | wrong answer of the model | - | 4 | 40.0 | made-up 1.0 -> 1.1 (place 3, patch) | 1 |
| 1 | three | hybrid | not repaired, the last run had an outage or was stopped | - | - | 0 | 30.0 | - | 2 |
"""


@pytest.mark.parametrize("private", [True, False])
def test_every_older_table_is_exactly_the_same(private: bool) -> None:
    states = made_up_states()
    parts = report.body(states, JOBS, {"one", "two"}, private=private)
    new = report.runs_part(states)
    assert parts.count(new) == 1
    parts.remove(new)
    assert "\n".join(parts) == OLD_TABLES


def facts(states: list[State]) -> dict[str, list[str]]:
    """Read the table as a person does, from its text."""
    lines = report.runs_part(states).splitlines()
    cells = [line.strip("| ").split(" | ") for line in lines if line.startswith("| ")]
    # Without the two lines of the head.
    return {row[0]: row[1:] for row in cells[2:]}


SLEPT = "Runs in which the computer slept"
LONG, STOPPED, NOT_RUN = (
    f"Runs in which an oracle {what}"
    for what in (report.TOO_LONG, report.STOPPED, report.COULD_NOT_RUN)
)
NAMES = "Returned names of the model"
NO_NAME = "Runs with an AI request without a returned name"
FIRST, LAST = (f"{name} run started (UTC)" for name in ("First", "Last"))
MODEL = "gemini-3.5-flash-lite"


def test_the_facts_only_read_the_saved_files(world: MadeUp) -> None:
    found = world.round()
    world.answers = iter([http("gemini", 503)] * 2)
    finish(world, found)
    before = tree(world.home)
    states = found.states()
    readings = repr([[run.reading for run in state.runs] for state in states])
    done = list(results(world, found).values())
    report.body(states, done, {"made-up-one"})
    assert repr([[run.reading for run in state.runs] for state in states]) == readings
    assert tree(world.home) == before
    assert list(results(world, found).values()) == done


def test_zero_is_shown_only_if_it_was_saved(world: MadeUp) -> None:
    found = world.round([("made-up-one", STRATEGIES)])
    finish(world, found)
    states = found.states()
    seen = facts(states)
    assert seen["Runs"] == ["1", "1", "1"]
    for name in (SLEPT, LONG, STOPPED, NOT_RUN):
        assert seen[name] == ["0", "0", "0"], name
    assert seen[NAMES] == ["-", f"{MODEL} in 1", "none"]
    assert seen[NO_NAME] == ["-", "0", "0"]
    # Without any run there is nothing to count, and also no 0.
    empty = facts([replace(state, runs=()) for state in states])
    assert empty.pop("Runs") == ["0", "0", "0"]
    assert len(empty) == 8 and all(row == ["-"] * 3 for row in empty.values())


def test_lost_data_is_unknown_and_never_zero(world: MadeUp) -> None:
    found = world.round([("made-up-one", STRATEGIES)])
    finish(world, found)
    changed = []
    for state in found.states():
        (run,) = state.runs
        lost = replace(run, start={}, report=None, end=None)
        changed.append(replace(state, runs=(run, lost, lost)))
    seen = facts(changed)
    assert seen["Runs"] == ["3", "3", "3"]
    for name in (SLEPT, LONG, STOPPED, NOT_RUN):
        assert seen[name] == ["0, unknown in 2"] * 3, name
    assert seen[NAMES] == ["-", f"{MODEL} in 1, unknown in 2", "none, unknown in 2"]
    assert seen[NO_NAME] == ["-", "0, unknown in 2", "0, unknown in 2"]
    for name in (FIRST, LAST):
        assert all(cell.endswith(", unknown in 2") for cell in seen[name])
    nothing = [replace(state, runs=state.runs[1:]) for state in changed]
    seen = facts(nothing)
    for name in (SLEPT, LONG, STOPPED, NOT_RUN, FIRST, LAST):
        assert seen[name] == ["unknown in 2"] * 3, name
    assert seen[NAMES] == seen[NO_NAME] == ["-", "unknown in 2", "unknown in 2"]


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_sleep_is_counted_whatever_else_ended_the_run(
    world: MadeUp, strategy: str
) -> None:
    """The table of causes misses it if something more serious decided."""
    found, _ = world.one(strategy)
    finish(world, found)
    (state,) = found.states()
    (run,) = state.runs
    place = STRATEGIES.index(strategy)
    for verdict in Verdict:
        slept = replace(
            run,
            end=End("KeyboardInterrupt", True, True),
            reading=Reading(verdict=verdict),
        )
        # One job with three runs. Two of them slept.
        seen = facts([replace(state, runs=(slept, run, slept))])
        assert seen["Runs"][place] == "3" and seen[SLEPT][place] == "2"


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize(
    ("answer", "row"),
    [
        (TIMEOUT, LONG),
        (KILLED, STOPPED),
        (BROKEN_ORACLE, NOT_RUN),
    ],
)
def test_the_oracles_are_counted(
    world: MadeUp, strategy: str, answer: CommandResult, row: str
) -> None:
    found, _ = world.one(strategy)
    world.hook = once("oracle", 1, answer)
    finish(world, found)
    states, place = found.states(), STRATEGIES.index(strategy)
    # A broken oracle is an outage, so it happens again in both repeats.
    runs = "3" if row == NOT_RUN else "1"
    seen = facts(states)
    assert seen["Runs"][place] == runs
    for name in (LONG, STOPPED, NOT_RUN):
        assert seen[name][place] == (runs if name == row else "0"), name


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("answer", [TIMEOUT, KILLED])
def test_a_stopped_install_is_no_oracle(
    world: MadeUp, strategy: str, answer: CommandResult
) -> None:
    found, _ = world.one(strategy)
    world.hook = once("install", 1, answer)
    finish(world, found)
    (state,) = found.states()
    assert any("step" in note for note in state.runs[0].reading.notes)
    seen = facts([state])
    for name in (LONG, STOPPED, NOT_RUN):
        assert seen[name][STRATEGIES.index(strategy)] == "0", name


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_an_oracle_that_ctrl_c_ended_is_unknown(world: MadeUp, strategy: str) -> None:
    """The program saves nothing about the step that was running."""
    found, _ = world.one(strategy)
    world.hook = once("oracle", 1, lambda: signal.raise_signal(signal.SIGINT))
    with pytest.raises(KeyboardInterrupt):
        world.batch(found).run()
    (state,) = found.states()
    assert state.runs[0].report is not None
    assert state.runs[0].verdict is Verdict.CANCELLED
    seen = facts([state])
    for name in (LONG, STOPPED, NOT_RUN):
        assert seen[name][STRATEGIES.index(strategy)] == "unknown in 1", name


def test_what_was_saved_about_an_oracle_counts(world: MadeUp) -> None:
    found, _ = world.one("rule")
    world.hook = once("oracle", 1, TIMEOUT)
    finish(world, found)
    (state,) = found.states()
    (run,) = state.runs
    assert run.report is not None

    def shown(**values: Any) -> list[str]:
        assert run.report is not None
        other = replace(run, report=run.report.model_copy(update=values))
        seen = facts([replace(state, runs=(other,))])
        return [seen[name][0] for name in (LONG, STOPPED, NOT_RUN)]

    assert shown() == ["1", "0", "0"]
    # An oracle before the Ctrl-C was saved.
    assert shown(outcome="cancelled") == ["1", "unknown in 1", "unknown in 1"]
    # If the time of the whole job was over, this says nothing about the oracle.
    over = tuple(
        replace(item, interruption=TIME_EXPIRED) if item.step == "oracle" else item
        for item in run.report.attempts
    )
    assert over != run.report.attempts and shown(attempts=over) == ["0", "0", "0"]


def test_a_model_name_and_a_request_without_one(world: MadeUp) -> None:
    found = world.round([("made-up-one", ("ai",))])
    world.answers = iter([http("gemini", 503)])
    finish(world, found)
    seen = facts(found.states())
    assert seen[NAMES][1] == f"{MODEL} in 1" and seen[NO_NAME][1] == "1"


def test_the_first_and_the_last_date() -> None:
    (state, *_) = made_up_states()
    runs = tuple(
        replace(state.runs[0], start={"started_utc": when})
        for when in (
            "2027-01-03T09:00:00+00:00",
            # Another zone. In UTC this is the earliest one.
            "2027-01-02T01:30:00+05:30",
            "2027-01-02T23:59:59+00:00",
        )
    )
    seen = facts([replace(state, runs=runs)])
    assert seen[FIRST] == ["2027-01-01 20:00", "-", "-"]
    assert seen[LAST] == ["2027-01-03 09:00", "-", "-"]
    damaged = replace(state.runs[0], start={"started_utc": 5})
    assert facts([replace(state, runs=(damaged,))])[FIRST][0] == "unknown in 1"


def test_the_table_says_that_it_counts_runs() -> None:
    text = report.runs_part(made_up_states())
    assert "count runs, not jobs" in text and "more than one run" in text
