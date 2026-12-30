"""Tests for the version list that all searches share, and the order of the AI search.

The package index, the AI services, the clocks and the runs are all fake.
"""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import test_ai_command
from ai_wire import GROQ_KEY, Step, answer, gemini_reply
from test_ai_agent import GIVE_UP, Case, fix, listing, questions, results_of, turn
from test_ai_agent import search as ai_search
from test_ai_command import Setup
from test_ai_failover import http, other_model, own_key
from test_ai_tools import tools
from test_hybrid_search import Hybrid, rule_search
from test_repair import TARGET, release
from test_search_candidates import (
    ALLOWED,
    FakeIndex,
    generate,
    graph_of,
    rows_of,
    source,
)
from test_search_loop import PASSED, PROFILE, failed

from reproproof import cli
from reproproof.ai_agent import OUTPUT_TOKENS
from reproproof.ai_failover import Mode
from reproproof.ai_notice import privacy_notice
from reproproof.ai_provider import MAX_TOKENS, AiLimits, OwnKeyFound
from reproproof.ai_tools import (
    ALREADY_TRIED,
    INDEX_FAILED,
    SUGGEST_FIX,
    UNKNOWN_PACKAGE,
)
from reproproof.failure_targets import RequestedRequirement
from reproproof.hybrid_search import hybrid_repair
from reproproof.python_candidates import select_versions
from reproproof.python_index import IndexErrorResponse, JobIndex, Release
from reproproof.search_candidates import SHARED_PLACES
from reproproof.search_control import BudgetExceeded, Exhaustion
from reproproof.search_loop import (
    RunKind,
    RunResult,
    RunStatus,
    SearchLimits,
    SearchOutcome,
    search_repair,
)
from reproproof.search_structures import Termination

NAMES = ("sample", "other-kit", "third-kit")
MANIFEST = "sample==2.0\nother-kit==1.0\nthird-kit==1.0\n"
Pins = dict[str, str]


def many(count: int, major: int = 2) -> tuple[Release, ...]:
    return tuple(release(f"{major}.{number}") for number in range(1, count + 1))


def index_of(count: int) -> dict[str, tuple[Release, ...]]:
    return {
        "sample": many(count),
        "other-kit": many(count, 1),
        "third-kit": many(count),
    }


def shown(facts: Mapping[str, Any]) -> list[tuple[str, str]]:
    return [
        (item["package"], version)
        for item in facts["versions"]
        for version in item["with_wheel"]
    ]


def case_of(
    names: Sequence[str], *script: Any, count: int = 30, **options: Any
) -> Case:
    case = Case(*script, index=index_of(count), **options)
    pins = dict(line.split("==") for line in MANIFEST.split())
    failure = case.evidence.failure
    named = tuple(RequestedRequirement(name, f"=={pins[name]}") for name in names)
    case.evidence = replace(case.evidence, failure=replace(failure, requirements=named))
    case.agent._read_log = lambda evidence: b""
    return case


def changed(candidate: Any) -> str:
    """The one package that this candidate changes."""
    lines = set(candidate.edits[0].replacement.split()) - set(MANIFEST.split())
    (line,) = lines
    return line.split("==")[0]


def by_rules(names: Sequence[str], count: int = 30) -> list[tuple[str, str]]:
    """The candidates of the rule search, in its order."""
    graph = graph_of(MANIFEST)
    batch = generate(
        graph, FakeIndex(index_of(count)), rows_of(graph, *names), category="version"
    )
    edits = [item.state.edits[0] for item in batch.candidates]
    return [(edit.package, edit.to_constraint[2:]) for edit in edits]


# One list for everybody


@pytest.mark.parametrize(
    ("named", "each"), [(NAMES[:1], 18), (NAMES[:2], 9), (NAMES, 6)]
)
def test_all_searches_get_the_same_eighteen_versions(
    named: tuple[str, ...], each: int
) -> None:
    rules = by_rules(named)
    assert len(rules) == SHARED_PLACES == 18
    # The nearest of each package in turn.
    assert rules[: len(named)] == [
        (name, "1.1" if name == "other-kit" else "2.1") for name in sorted(named)
    ]
    for name in named:
        assert [package for package, _ in rules].count(name) == each

    case = case_of(named, *(turn(listing(name)) for name in named), GIVE_UP)
    assert case.propose(MANIFEST) == []
    (facts,) = questions(case)
    assert sorted(shown(facts)) == sorted(rules)
    assert [item["not_shown"] for item in facts["versions"]] == [30 - each] * len(named)
    # `list_versions` answers with the same details, package by package.
    answers = [
        json.loads(case.results(place)[-1]) for place in range(1, 1 + len(named))
    ]
    assert sorted(answers, key=str) == sorted(facts["versions"], key=str)

    hybrid = Hybrid(GIVE_UP, index=index_of(30))
    hybrid.case.evidence = case.evidence
    hybrid.search(lambda pins: failed("sample"), manifest=MANIFEST)
    asked = questions(hybrid.case)[0]
    assert asked["versions"] == facts["versions"] and "failed_attempts" in asked


@pytest.mark.parametrize("wheel_only", [True, False])
@pytest.mark.parametrize("category", ["build", "platform", "version"])
def test_the_kind_of_failure_gives_the_rules_and_the_ai_the_same_list(
    category: str, wheel_only: bool
) -> None:
    near = tuple(source(f"2.{number}") for number in range(1, 20))
    index = FakeIndex({"sample": near + tuple(release(f"3.{n}") for n in (1, 2, 3))})
    graph = graph_of(MANIFEST)
    options: Any = {"category": category, "wheel_only": wheel_only}
    batch = generate(graph, index, rows_of(graph, "sample"), profile=PROFILE, **options)
    rules = [item.state.edits[0].to_constraint[2:] for item in batch.candidates]
    (entry,) = tools(index=index, **options).first_list(["sample"])
    wheels, sources = entry["with_wheel"], entry["only_source"]
    assert isinstance(wheels, list) and isinstance(sources, list)
    assert sorted(wheels + sources) == sorted(rules)
    # After a failed build, a far version with a wheel comes before a near source.
    assert ("3.1" in rules) is (wheel_only or category != "version")


def test_a_short_list_leaves_its_places_to_the_others() -> None:
    graph = graph_of(MANIFEST)
    index = FakeIndex({**index_of(30), "sample": many(2)})
    batch = generate(graph, index, rows_of(graph, *NAMES[:2]))
    names = [item.state.edits[0].package for item in batch.candidates]
    assert (names.count("sample"), names.count("other-kit")) == (2, 16)


def test_the_list_holds_only_packages_that_the_failure_names() -> None:
    case = case_of(
        NAMES[:1],
        turn(listing("other-kit"), fix("1.1", "other-kit")),
        turn(fix("2.1")),
    )
    assert case.propose(MANIFEST) == ["==2.1"]
    assert [item["package"] for item in questions(case)[0]["versions"]] == ["sample"]
    assert case.results(1) == [UNKNOWN_PACKAGE] * 2
    assert "other-kit" not in json.dumps(case.service.bodies[0])


def test_the_single_pass_method_keeps_three_versions() -> None:
    assert select_versions(many(30), "2.0", TARGET) == ("2.1", "2.2", "2.3")


def test_the_notice_names_the_versions_that_are_sent() -> None:
    text = " ".join(privacy_notice(("gemini",)).split())
    assert "which other versions of them can be installed on the target" in text
    assert "how many versions were left out" in text


# The order of the AI search


def ran(
    case: Case, result: Callable[[Pins], RunResult] | None = None, **options: Any
) -> tuple[list[str], SearchOutcome]:
    tested: list[str] = []

    def run(pins: Pins) -> RunResult:
        tested.append(pins["sample"])
        return result(pins) if result else failed("sample", pins["sample"])

    return tested, ai_search(case, run, **options)


def test_the_newest_answer_is_tested_first_and_older_ones_stay() -> None:
    case = Case(
        turn(fix("2.4"), fix("2.1")),
        turn(fix("3.0"), fix("2.5")),
        GIVE_UP,
    )
    tested, outcome = ran(case)
    # Inside one answer, the order of the AI counts.
    assert tested == ["2.4", "3.0", "2.5", "2.1"]
    assert outcome.result.status is Termination.EXHAUSTED


def test_a_waiting_version_can_be_suggested_again_and_moves_to_the_front() -> None:
    case = Case(
        turn(fix("2.4"), fix("2.1")),
        turn(fix("2.5"), fix("1.8")),
        turn(fix("2.1")),
        turn(fix("2.4")),
        GIVE_UP,
    )
    tested, outcome = ran(case)
    # Without the third answer, 1.8 would come before 2.1.
    assert tested == ["2.4", "2.5", "2.1", "1.8"]
    # It needs no new place, and it is one candidate.
    assert outcome.generated == 4
    # A tested version stays refused.
    failures: Any = case.agent.record()["failures"]
    assert [item["refused_suggestions"] for item in failures[:4]] == [
        [],
        [],
        [],
        [{"order": 1, "package": "sample", "version": "2.4", "reason": ALREADY_TRIED}],
    ]


def test_the_ai_is_asked_after_every_failed_try() -> None:
    wanted = [f"2.{number}" for number in range(1, 10)]
    case = Case(*(turn(fix(item)) for item in wanted), index={"sample": many(30)})
    tested, outcome = ran(case)
    assert tested == wanted[:8]
    # One question for each run. Nothing could test an answer after the last one.
    assert len(questions(case)) == 8 == case.job.usage.requests
    assert outcome.used(RunKind.NORMAL) == 8
    # Versions of the list are left, as for the rules.
    assert outcome.result.status is Termination.RESOURCE_LIMIT
    attempts = questions(case)[-1]["failed_attempts"]
    assert [item["changes"][0]["to"] for item in attempts] == wanted[:7]


# More than eight named packages


@pytest.mark.parametrize("strategy", ["rule", "ai", "hybrid"])
@pytest.mark.parametrize("pin", ["==1.0rc1", ">=1.0"])
def test_packages_that_cannot_be_changed_count_as_named(
    pin: str, strategy: str
) -> None:
    names = [f"kit-{number}" for number in range(9)]
    pins = dict.fromkeys(names, pin) | {names[0]: "==1.0"}
    manifest = "".join(f"{name}{spec}\n" for name, spec in pins.items())
    search = Hybrid(turn(fix("1.1", names[0])), index=dict.fromkeys(names, many(3, 1)))
    failure = search.case.evidence.failure

    def outcome_for(count: int) -> SearchOutcome:
        named = tuple(RequestedRequirement(name) for name in names[:count])
        search.case.evidence = replace(
            search.case.evidence, failure=replace(failure, requirements=named)
        )
        return search_with(search, strategy, manifest)

    outcome = outcome_for(9)
    assert outcome.result.status is Termination.RESOURCE_LIMIT
    assert outcome.runs == () and search.case.index.calls == []
    assert search.case.job.usage.requests == 0
    assert outcome_for(8).runs and search.case.index.calls


@pytest.mark.parametrize("strategy", ["rule", "ai"])
def test_a_package_that_was_changed_already_counts_as_named(strategy: str) -> None:
    names = [f"kit-{number}" for number in range(9)]
    manifest = "".join(f"{name}==1.0\n" for name in names)
    search = Hybrid(
        turn(fix("1.1", names[0])), GIVE_UP, index=dict.fromkeys(names, many(3, 1))
    )
    case = search.case
    failure = case.evidence.failure
    first, later = (
        replace(
            case.evidence,
            failure=replace(
                failure, requirements=tuple(map(RequestedRequirement, some))
            ),
        )
        for some in (names[:1], names)
    )
    outcome = search_repair(
        manifest,
        first,
        target=TARGET,
        profile=PROFILE,
        allowed_edits=ALLOWED,
        run=lambda candidate, label: RunResult(RunStatus.FAILED, "install", later),
        propose=search.strategy.rules if strategy == "rule" else case.agent,
        has_oracle=True,
        now=lambda: 0.0,
    )
    # The other eight would fit into the list, but the failure names nine.
    assert outcome.runs and {package for package, _ in case.index.calls} == {names[0]}
    assert outcome.result.status is Termination.RESOURCE_LIMIT


def search_with(
    search: Hybrid, strategy: str, manifest: str, seconds: float = 0
) -> SearchOutcome:
    """Every run fails with the first failure again, and needs this much time."""

    def now() -> float:
        return search.case.world.time + search.case.index.clock

    def run(candidate: Any, label: str) -> RunResult:
        search.case.world.time += seconds
        return RunResult(RunStatus.FAILED, "install", search.case.evidence)

    if strategy == "hybrid":
        return hybrid_repair(
            manifest,
            search.case.evidence,
            strategy=search.strategy,
            target=TARGET,
            profile=PROFILE,
            allowed_edits=ALLOWED,
            run=run,
            has_oracle=True,
            now=now,
        )
    return search_repair(
        manifest,
        search.case.evidence,
        target=TARGET,
        profile=PROFILE,
        allowed_edits=ALLOWED,
        run=run,
        propose=search.strategy.rules if strategy == "rule" else search.case.agent,
        has_oracle=True,
        now=now,
    )


# At most two suggestions in one answer


def ignored(case: Case) -> list[int]:
    failures: Any = case.agent.record()["failures"]
    return [item["ignored_suggestions"] for item in failures]


@pytest.mark.parametrize("count", [1, 2, 3, 11, 18])
def test_only_the_first_two_suggestions_of_an_answer_are_used(count: int) -> None:
    # The far versions first, so that the order is that of the AI.
    wanted = [f"2.{number}" for number in range(18, 18 - count, -1)]
    script = turn(*map(fix, wanted)), GIVE_UP
    case = Case(*script, index={"sample": many(30)})
    tested, outcome = ran(case)
    assert tested == wanted[:2] and outcome.generated == len(tested)
    assert case.job.usage.tool_calls == len(tested)
    assert ignored(case) == [max(count - 2, 0)] + [0] * len(tested)
    assert case.first["refused_suggestions"] == []
    # The job went on until the AI had no more ideas.
    assert outcome.result.status is not Termination.INFRASTRUCTURE_UNAVAILABLE
    assert "max_tool_calls" not in outcome.result.reason

    hybrid = Hybrid(*script, index={"sample": many(30)})
    hybrid.search(lambda pins: failed("sample", pins["sample"]))
    by_ai = {
        item["changes"][0]["version"]
        for item in hybrid.record["candidates"]
        if "ai" in item["proposed_by"]
    }
    assert by_ai == set(wanted[:2])
    assert set(hybrid.tried[3 : 3 + len(by_ai)]) == by_ai and len(hybrid.ran) == 8
    assert hybrid.case.job.usage.tool_calls == len(by_ai)
    assert sum(ignored(hybrid.case)) == max(count - 2, 0)


@pytest.mark.parametrize("count", [31, 32, 33, 300])
def test_any_number_of_surplus_suggestions_is_ignored(count: int) -> None:
    fixes = [fix(f"2.{4 + number % 14}") for number in range(count)]
    case = Case(turn(*fixes), GIVE_UP, index={"sample": many(30)})
    tested, _ = ran(case)
    assert tested == ["2.4", "2.5"]
    assert ignored(case)[0] == count - 2


@pytest.mark.parametrize("count", [3, 40])
def test_ignored_suggestions_of_a_refused_answer_have_no_place(count: int) -> None:
    # The last one looks like a credential of somebody else.
    first = [fix("2.4"), fix("2.5")] + [fix("2.6")] * (count - 3)
    bad = turn(*first, fix("gh" + "p_" + "Aa1" * 12))
    case = Case(bad, turn(fix("2.7")), GIVE_UP, index={"sample": many(30)})
    tested, _ = ran(case)
    assert tested == ["2.7"]
    assert case.first["ignored_suggestions"] == count - 2
    assert [item["order"] for item in case.first["refused_suggestions"]] == [1, 2]
    assert [item["order"] for item in case.first["suggestions"]] == [3]
    record = case.job.usage.records[0]
    assert record.outcome == "invalid_reply" and record.possible_keys


def test_the_prompt_asks_for_at_most_two_suggestions() -> None:
    assert SUGGEST_FIX.per_reply == 2
    case = Case(GIVE_UP)
    case.propose()
    text: Any = case.service.bodies[0]
    prompt = text["systemInstruction"]["parts"][0]["text"]
    assert "Put at most 2 suggestions into one message, the best one first," in prompt


def test_long_answers_leave_room_for_five_questions() -> None:
    answers = [
        turn(*(fix(f"2.{number}") for number in (*range(first, 19), *range(1, first))))
        for first in range(1, 17, 2)
    ]
    case = Case(*answers, index={"sample": many(30)})
    _, outcome = ran(case)
    # Ten tool calls, and all tries. The sixth question reaches the limit.
    assert case.job.usage.tool_calls == 10 and case.job.usage.requests == 6
    assert ignored(case) == [16] * 6
    assert outcome.used(RunKind.NORMAL) == 8
    assert "max_tool_calls" in outcome.result.reason


def test_an_ignored_suggestion_can_still_be_a_new_idea() -> None:
    case = Case(
        turn(fix("2.4")),
        # Both are known. The AI must hear that, because the third one is new.
        turn(fix("2.4"), fix("2.4"), fix("2.5")),
        turn(fix("2.5")),
        GIVE_UP,
    )
    tested, _ = ran(case)
    assert tested == ["2.4", "2.5"]
    failures: Any = case.agent.record()["failures"]
    assert failures[1]["questions"] == 2 and ignored(case) == [0, 1, 0]
    # The next message holds only the calls that were used.
    assert case.results(2) == [ALREADY_TRIED] * 2


def test_an_own_key_in_an_ignored_suggestion_ends_the_job() -> None:
    case = Case(turn(fix("2.4"), fix("2.1"), fix(GROQ_KEY)))
    with pytest.raises(OwnKeyFound):
        ran(case)


# A question that cannot be asked


@pytest.mark.parametrize(
    ("steps", "limits"),
    [
        ([], AiLimits(max_requests=1)),
        # The first question fits, and the second one does not.
        ([], AiLimits(max_tokens=OUTPUT_TOKENS + 1_450)),
        ([http("gemini", 429, "7")], None),
        ([http("gemini", 503)], None),
        ([http("gemini", 401)], None),
        ([TimeoutError()], None),
    ],
    ids=["requests", "tokens", "rate limit", "unavailable", "refused key", "timeout"],
)
@pytest.mark.parametrize("works", [False, True])
def test_waiting_suggestions_are_tested_if_no_question_can_be_asked(
    steps: list[Any], limits: AiLimits | None, works: bool
) -> None:
    case = Case(turn(fix("2.4"), fix("1.8")), *steps, limits=limits)

    def result(pins: Pins) -> RunResult:
        good = works and pins["sample"] == "1.8"
        return PASSED if good else failed("sample", pins["sample"])

    tested, outcome = ran(case, result)
    assert tested == ["2.4", "1.8"] + ["1.8"] * works
    if works:
        assert outcome.result.status is Termination.VERIFIED
    elif steps:
        assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    else:
        assert outcome.result.status is Termination.RESOURCE_LIMIT
    # The question that could not be asked is not tried again.
    assert len(results_of(case)) == 2


@pytest.mark.parametrize("mode", [Mode.SWITCHING, Mode.FIXED])
@pytest.mark.parametrize("step", [http("gemini", 402), other_model("gemini")])
def test_a_serious_problem_ends_the_job_although_suggestions_wait(
    step: Any, mode: Mode
) -> None:
    case = Case(turn(fix("2.4"), fix("2.1")), step, providers=("gemini", "groq"))
    if mode is Mode.FIXED:
        case.job = case.agent._job = case.world.job("gemini", mode=mode)
    tested, outcome = ran(case, lambda pins: failed("sample", pins["sample"]))
    assert tested == ["2.4"]
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert case.world.order == ["gemini"] * 2


def test_an_own_key_ends_the_job_although_suggestions_wait() -> None:
    case = Case(turn(fix("2.4"), fix("2.1")), own_key("gemini"))
    tested: list[str] = []

    def result(pins: Pins) -> RunResult:
        tested.append(pins["sample"])
        return failed("sample", pins["sample"])

    with pytest.raises(OwnKeyFound):
        ai_search(case, result)
    assert tested == ["2.4"]


# One answer of the package index for each package and job


class Index:
    """Gives these answers one after the other."""

    def __init__(self, *answers: tuple[Release, ...] | Exception) -> None:
        self.answers = list(answers)
        self.asked: list[str] = []
        self.timeouts: list[float] = []

    def releases(self, package: str, *, timeout: float = 15) -> tuple[Release, ...]:
        self.asked.append(package)
        self.timeouts.append(timeout)
        found = self.answers.pop(0)
        if isinstance(found, Exception):
            raise found
        return found


SHORT = IndexErrorResponse("made up", temporary=True)
LASTING = IndexErrorResponse("made up")


def test_an_answer_is_kept_for_the_whole_job() -> None:
    index = Index(many(1), many(2))
    job = JobIndex.of(index)
    assert JobIndex.of(job) is job
    assert job.ask("sample", lambda: 100) == job.ask("sample", lambda: 100) == many(1)
    assert job.ask("other-kit", lambda: 4) == many(2)
    assert index.asked == ["sample", "other-kit"] and index.timeouts == [15, 4]


@pytest.mark.parametrize(
    ("answers", "asked", "works"),
    [
        ([SHORT, many(1)], 2, True),
        ([SHORT, SHORT, many(1)], 2, False),
        ([SHORT, LASTING, many(1)], 2, False),
        ([LASTING, many(1)], 1, False),
    ],
)
def test_only_a_temporary_error_is_tried_once_more(
    answers: list[Any], asked: int, works: bool
) -> None:
    index = Index(*answers)
    job = JobIndex.of(index)
    for _ in range(3):
        if works:
            assert job.ask("sample", lambda: 100) == many(1)
        else:
            with pytest.raises(IndexErrorResponse):
                job.ask("sample", lambda: 100)
    assert len(index.asked) == asked


@pytest.mark.parametrize("error", [SHORT, LASTING])
def test_the_end_of_the_time_is_no_answer_of_the_index(error: Exception) -> None:
    left = iter([5.0, 0.0])

    def time_left() -> float:
        if seconds := next(left):
            return seconds
        raise BudgetExceeded(Exhaustion.TIME)

    index = Index(error, many(1))
    job = JobIndex.of(index)
    with pytest.raises(BudgetExceeded):
        job.ask("sample", time_left)
    assert job.ask("sample", lambda: 5) == many(1)


@pytest.mark.parametrize("strategy", ["ai", "hybrid"])
def test_a_job_asks_the_index_once_for_each_package(
    strategy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "_at_terminal", lambda: True)
    monkeypatch.setattr(
        test_ai_command.Index, "versions", tuple(f"6.{n}.0" for n in range(5))
    )
    script = [turn(test_ai_command.fix(f"6.{n}.0")) for n in (1, 0)]
    setup = Setup(tmp_path, {"gemini": script}, passing="6.0.0")
    done = setup.run("--strategy", strategy)
    assert done.exit_code == 0, done.output
    assert setup.world.order and [name for name, _ in setup.index.calls] == ["psutil"]


@pytest.mark.parametrize("count", [3, 30])
@pytest.mark.parametrize("strategy", ["ai", "hybrid"])
def test_a_package_without_an_answer_makes_the_job_unavailable(
    strategy: str, count: int
) -> None:
    """Also if a limit of the runs ends the search, as with 30 versions."""
    script = [turn(fix(f"2.{number}")) for number in range(1, count + 1)]
    index: dict[str, tuple[Release, ...] | Exception] = {
        "sample": many(count),
        "other-kit": LASTING,
    }
    both = ("sample", "other-kit")

    def never(pins: Pins) -> RunResult:
        return failed("sample", "2.0")

    if strategy == "hybrid":
        hybrid = Hybrid(*script, index=index, named=both)
        outcome, case = hybrid.search(never), hybrid.case
    else:
        case = Case(*script, index=index, named=both)
        outcome = ai_search(case, never)
    assert outcome.used(RunKind.NORMAL) == min(count, 8)
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert "package index" in outcome.result.reason
    # The AI knows that this package has no list.
    # A hybrid search asks nothing if the rules have tested the whole list.
    assert bool(questions(case)) is (strategy == "ai" or count == 30)
    for facts in questions(case):
        (entry,) = [e for e in facts["versions"] if e["package"] == "other-kit"]
        assert entry["error"] == INDEX_FAILED
    assert [name for name, _ in case.index.calls].count("other-kit") == 1


def test_the_end_of_the_time_does_not_hide_a_missing_answer_of_the_index() -> None:
    index: dict[str, tuple[Release, ...] | Exception] = {
        "sample": many(5),
        "other-kit": LASTING,
    }
    case = Case(
        turn(fix("2.1"), fix("2.2")), index=index, named=("sample", "other-kit")
    )

    def slow(pins: Pins) -> RunResult:
        case.world.time += 400
        return failed("sample", "2.0")

    outcome = ai_search(case, slow)
    assert outcome.result.elapsed_seconds >= 600
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert "package index" in outcome.result.reason


class SlowIndex(FakeIndex):
    """Needs this many seconds for each package."""

    def __init__(self, costs: Mapping[str, float], packages: Any) -> None:
        super().__init__(packages)
        self.costs = costs

    def releases(self, package: str, *, timeout: float = 15) -> tuple[Release, ...]:
        self.clock += self.costs.get(package, 0)
        return super().releases(package, timeout=timeout)


def slow_case(costs: Mapping[str, float], *script: Any) -> Hybrid:
    """`other-kit` is asked first, and its answer is a lasting error."""
    packages = {"sample": many(5), "other-kit": LASTING}
    search = Hybrid(*script, index=packages, named=("sample", "other-kit"))
    slow = SlowIndex(costs, packages)
    case = search.case
    case.index = slow
    shared = case.agent._index = JobIndex(slow)
    search.strategy.rules = rule_search(slow, shared)
    return search


@pytest.mark.parametrize("strategy", ["rule", "ai", "hybrid"])
def test_a_known_index_failure_survives_a_later_time_out(strategy: str) -> None:
    # The error of the first package is known. The second lookup crosses the deadline.
    search = slow_case({"sample": 700})
    outcome = search_with(search, strategy, MANIFEST)
    assert outcome.result.elapsed_seconds >= 600 and outcome.runs == ()
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert "package index" in outcome.result.reason
    # Without the error, it is a time-out.
    alone = slow_case({"sample": 700})
    alone.case.index.packages["other-kit"] = many(3, 1)  # type: ignore[index]
    late = search_with(alone, strategy, MANIFEST)
    assert late.result.status is Termination.TIMEOUT


def test_a_list_that_comes_too_late_still_tells_about_the_index() -> None:
    search = slow_case({})
    rules = search.strategy.rules

    def late(*args: Any, **options: Any) -> Any:
        batch = rules(*args, **options)
        search.case.world.time += 700
        return batch

    search.strategy.rules = late
    outcome = search_with(search, "rule", MANIFEST)
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE


@pytest.mark.parametrize("stop", ["tokens", "requests", "rounds", "time"])
def test_a_known_index_failure_survives_the_end_of_the_ai(stop: str) -> None:
    script: list[Any] = [turn(listing())]
    limits = {
        "tokens": AiLimits(max_tokens=100),
        "requests": AiLimits(max_requests=1),
    }.get(stop)
    index: dict[str, Any] = {"sample": many(5), "other-kit": LASTING}
    case = Case(*script, index=index, named=("sample", "other-kit"), limits=limits)
    if stop == "time":
        case.world.takes = 700
    outcome = ai_search(case, lambda pins: PASSED)
    assert outcome.runs == ()
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert "package index" in outcome.result.reason
    assert case.first["index_failed"] is True


def test_no_question_follows_the_last_extra_run() -> None:
    script = (
        turn(fix("2.1")),
        turn(fix("1.1", "other-kit")),
        turn(fix("2.1", "third-kit")),
    )
    case = case_of(NAMES[:1], *script)
    blamed = iter(["other-kit", "third-kit"])
    outcome = search_repair(
        MANIFEST,
        case.evidence,
        target=TARGET,
        profile=PROFILE,
        allowed_edits=ALLOWED,
        run=lambda candidate, label: failed(next(blamed), "1.0"),
        propose=case.agent,
        has_oracle=True,
        now=lambda: 0.0,
        limits=SearchLimits(runs=1, extra_runs=1),
    )
    assert (outcome.used(RunKind.NORMAL), outcome.used(RunKind.EXTRA)) == (1, 1)
    assert case.job.usage.requests == 2


# The budget


def full(part: dict[str, object], numbers: bool) -> Step:
    """An answer that needs all of its output, or that does not say what it needed."""
    reply = gemini_reply(part)
    del reply["usageMetadata"]
    if numbers:
        counts = {"promptTokenCount": 1_500, "candidatesTokenCount": OUTPUT_TOKENS}
        reply["usageMetadata"] = {**counts, "totalTokenCount": 1_500 + OUTPUT_TOKENS}
    return answer(200, reply)


@pytest.mark.parametrize("named", [NAMES[:1], NAMES])
@pytest.mark.parametrize(("numbers", "tries"), [(True, 8), (False, 7)])
def test_eight_failed_tries_fit_into_the_limits_of_a_job(
    named: tuple[str, ...], numbers: bool, tries: int
) -> None:
    fixes = [
        fix(f"{1 if name == 'other-kit' else 2}.{number}", name)
        for number in range(1, 10)
        for name in named
    ]
    case = case_of(named, *(full(item, numbers) for item in fixes[:9]))

    def run(candidate: Any, label: str) -> RunResult:
        # Only the package that was changed is named again.
        return failed(changed(candidate))

    outcome = search_repair(
        MANIFEST,
        case.evidence,
        target=TARGET,
        profile=PROFILE,
        allowed_edits=ALLOWED,
        run=run,
        propose=case.agent,
        has_oracle=True,
        now=lambda: 0.0,
    )
    # Without any numbers, the full reservations count, and the last question is missing.
    assert outcome.used(RunKind.NORMAL) == tries == case.job.usage.requests
    assert ("max_tokens" in outcome.result.reason) is not numbers
    assert case.job.usage.tokens <= MAX_TOKENS
