"""Tests for the tables of `report`. The expected numbers were worked out by hand."""

from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from comparison_world import MadeUp
from test_ai_failover import broken, http
from test_comparison_run import NO_DOCKER, TIMEOUT, once

from reproproof import ai_failover
from scripts import measure_harder_cases as measuring
from scripts.comparison import report
from scripts.comparison.private import Stop
from scripts.comparison.report import Change, Result
from scripts.comparison.rounds import STRATEGIES, Round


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
    from scripts.comparison.verdict import Verdict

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
