"""Tests for the hybrid search. All services, keys, clocks and replies are fake."""

import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from ai_wire import GROQ_KEY, Service, Step, answer, gemini_reply, groq_reply
from test_ai_agent import (
    GIVE_UP,
    MANIFEST,
    RECORDED,
    RELEASES,
    Case,
    fix,
    listing,
    questions,
    recorded_index,
    turn,
)
from test_ai_failover import broken, cut_off, daily, http, other_model, own_key, refused
from test_ai_tools import NATIVE
from test_repair import TARGET, release
from test_search_candidates import ALLOWED, FakeIndex
from test_search_loop import PASSED, PROFILE, failed, pins_of

from reproproof import hybrid_search
from reproproof.ai_failover import WRONG_ANSWERS, Mode, wrong_answer
from reproproof.ai_provider import AiLimits, ErrorKind, OwnKeyFound
from reproproof.ai_settings import GEMINI
from reproproof.ai_tools import ALREADY_TRIED
from reproproof.classifier import classify
from reproproof.failure_targets import RequestedRequirement
from reproproof.hybrid_search import (
    AI_RESERVE,
    RULE_TRIES,
    HybridCandidate,
    HybridStrategy,
    hybrid_repair,
)
from reproproof.job_output import ai_report
from reproproof.python_index import IndexErrorResponse, JobIndex
from reproproof.search_candidates import (
    MAX_PACKAGES,
    CandidateBatch,
    generate_candidates,
)
from reproproof.search_control import (
    EmptyQueue,
    PriorityQueue,
    Visited,
)
from reproproof.search_loop import (
    DEFAULT_LIMITS,
    Proposer,
    RunKind,
    RunResult,
    RunStatus,
    SearchLimits,
    SearchOutcome,
    StrategyStopped,
    read_log,
    search_repair,
)
from reproproof.search_state import AI_RULE, BOTH_RULE, ConstraintEdit, SearchState
from reproproof.search_structures import Termination

Pins = dict[str, str]
KIT = (release("1.1", NATIVE), release("1.2", NATIVE), release("1.3", NATIVE))
BOTH = {"sample": RELEASES, "other-kit": KIT}
AI = {"source": "ai", "provider": "gemini", "model": GEMINI.model.name}
RULE = {"source": "rule", "rule": "python.nearest-wheel"}
INTERRUPTED = RunResult(RunStatus.INTERRUPTED)


def rule_search(index: FakeIndex, shared: JobIndex | None = None) -> Proposer:
    def propose(targets: Any, graph: Any, category: Any, **options: Any) -> Any:
        return generate_candidates(
            targets,
            graph,
            shared or index,
            TARGET,
            category=category,
            profile=PROFILE,
            now=index.now,
            **options,
        )

    return propose


class Hybrid:
    """One hybrid search with a fake AI, a fake index and fake runs."""

    def __init__(
        self,
        *script: Step,
        mode: Mode = Mode.SWITCHING,
        **options: Any,
    ) -> None:
        self.case = Case(*script, **options)
        # The fake log belongs to the first failure only.
        self.case.agent._read_log = lambda evidence: b""
        if mode is Mode.FIXED:
            self.case.job = self.case.world.job("gemini", mode=mode)
            self.case.agent._job = self.case.job
        # As in a real job, both read the same answers of the package index.
        rules = rule_search(self.case.index, self.case.agent._index)
        self.strategy = HybridStrategy(rules, self.case.agent)
        self.ran: list[Pins] = []
        self.labels: list[str] = []
        self.requests: list[int] = []

    def search(
        self,
        result: Callable[[Pins], RunResult],
        *,
        manifest: str = MANIFEST,
        limits: SearchLimits = DEFAULT_LIMITS,
        has_oracle: bool = True,
    ) -> SearchOutcome:
        before = dict(line.split("==") for line in manifest.split())

        def run(candidate: Any, label: str) -> RunResult:
            pins = {
                name: version
                for name, version in pins_of(candidate).items()
                if before[name] != version
            }
            if not label.endswith("-check"):
                self.ran.append(pins)
                self.labels.append(candidate.strategy)
                self.requests.append(self.case.job.usage.requests)
            return result(pins)

        return hybrid_repair(
            manifest,
            self.case.evidence,
            strategy=self.strategy,
            target=TARGET,
            profile=PROFILE,
            allowed_edits=ALLOWED,
            run=run,
            has_oracle=has_oracle,
            limits=limits,
            now=lambda: self.case.world.time + self.case.index.clock,
        )

    @property
    def tried(self) -> list[str]:
        return [" ".join(pins.values()) for pins in self.ran]

    @property
    def record(self) -> dict[str, Any]:
        record = self.strategy.record()
        json.dumps(record)
        return record

    def candidate(self, *versions: str) -> dict[str, Any]:
        (found,) = [
            item
            for item in self.record["candidates"]
            if [change["version"] for change in item["changes"]] == list(versions)
        ]
        return dict(found)


def offer(search: Hybrid, count: int) -> None:
    """Let the rules offer less than the shared list, as if there were no more room."""
    rules = search.strategy.rules

    def fewer(*parts: Any, **options: Any) -> CandidateBatch:
        batch = rules(*parts, **options)
        return replace(batch, candidates=batch.candidates[:count])

    search.strategy.rules = fewer


def never(pins: Pins) -> RunResult:
    return failed("sample", "2.1")


def only(version: str) -> Callable[[Pins], RunResult]:
    return lambda pins: PASSED if pins == {"sample": version} else never(pins)


# When the AI is asked


@pytest.mark.parametrize("version", ["2.1", "2.3", "2.4"])
def test_the_ai_is_not_asked_if_the_rules_find_a_repair(version: str) -> None:
    search = Hybrid(turn(listing()), turn(fix("2.5")))
    outcome = search.search(only(version))
    assert outcome.result.status is Termination.VERIFIED
    assert search.case.job.usage.requests == 0 and not search.case.agent.asked
    record = search.record
    assert record["turned_to_ai_after"] is None and record["ai_asked"] is False
    assert record["first_difference"] is None
    assert record["final_candidate_place"] == len(search.ran)


def test_the_ai_is_asked_after_exactly_three_tries_and_goes_first() -> None:
    search = Hybrid(turn(listing()), turn(fix("3.0")))
    outcome = search.search(only("3.0"))
    assert outcome.result.status is Termination.VERIFIED
    # 2.5 and 1.8 were waiting, and are both cheaper than 3.0.
    assert search.tried == ["2.1", "2.3", "2.4", "3.0"]
    assert search.requests == [0, 0, 0, 2]
    assert search.record["turned_to_ai_after"] == RULE_TRIES == 3
    (facts,) = questions(search.case)
    assert [item["changes"][0]["to"] for item in facts["failed_attempts"]] == [
        "2.1",
        "2.3",
        "2.4",
    ]


def test_the_ai_is_asked_earlier_if_no_rule_candidate_waits() -> None:
    search = Hybrid(turn(fix("2.4")))
    offer(search, 2)
    outcome = search.search(only("2.4"))
    assert outcome.result.status is Termination.VERIFIED
    assert search.tried == ["2.1", "2.3", "2.4"]
    assert search.record["turned_to_ai_after"] == 2


def test_the_ai_is_asked_at_once_if_the_rules_have_nothing() -> None:
    search = Hybrid(turn(fix("2.4")))
    offer(search, 0)
    assert search.search(only("2.4")).result.status is Termination.VERIFIED
    assert search.record["turned_to_ai_after"] == 0 and search.tried == ["2.4"]
    assert search.record["first_difference"] == 1


def test_no_request_is_sent_if_every_version_of_the_list_was_tested() -> None:
    # other-kit has versions, but the failure does not name it.
    index = {"sample": RELEASES[:2], "other-kit": KIT}
    search = Hybrid(turn(fix("1.1", "other-kit")), index=index)
    outcome = search.search(never)
    assert outcome.result.status is Termination.EXHAUSTED
    assert search.tried == ["2.1", "1.8"]
    assert search.case.job.usage.requests == 0
    assert search.case.failure["result"] == "nothing_left"


def test_nothing_in_the_list_is_no_repair() -> None:
    search = Hybrid(GIVE_UP, index={"sample": (), "other-kit": KIT})
    assert search.search(never).result.status is Termination.NO_REPAIR
    assert search.ran == [] and search.case.job.usage.requests == 0


def test_an_interrupted_try_is_a_try() -> None:
    search = Hybrid(turn(listing()), turn(fix("3.0")))
    search.search(lambda pins: INTERRUPTED)
    assert search.requests[:4] == [0, 0, 0, 2]
    # Without a failed suggestion there is nothing new to tell.
    assert len(questions(search.case)) == 1


# The first tries are those of the rule-based search


@pytest.mark.parametrize("path", RECORDED, ids=lambda path: path.stem)
@pytest.mark.parametrize("other", [False, True])
def test_the_first_tries_are_those_of_the_rules(path: Path, other: bool) -> None:
    package, pin, listed = recorded_index(path)
    manifest, data = f"{package}=={pin}\nother-kit==1.0\n", path.read_bytes()
    index = {package: listed, "other-kit": KIT}
    result = failed("other-kit", "1.0") if other else failed(package, pin)
    search = Hybrid(GIVE_UP, log=data, index=index)
    search.search(lambda pins: result, manifest=manifest)
    ran: list[Pins] = []

    def run(candidate: Any, label: str) -> RunResult:
        pins = pins_of(candidate)
        ran.append(
            {name: pins[name] for name in pins if f"{name}=={pins[name]}" not in kept}
        )
        return result

    kept = manifest.split()
    rules = search_repair(
        manifest,
        read_log(classify(data, "python"), data),
        target=TARGET,
        profile=PROFILE,
        allowed_edits=ALLOWED,
        run=run,
        propose=rule_search(FakeIndex(index)),
        has_oracle=True,
        now=lambda: 0.0,
    )
    assert search.ran[:RULE_TRIES] == ran[:RULE_TRIES]
    # An AI without an idea changes nothing, as long as the list has room for both.
    room = DEFAULT_LIMITS.generated - AI_RESERVE
    normal = DEFAULT_LIMITS.runs
    assert search.ran[:normal] == ran[:normal]
    assert search.ran == ran or rules.generated > room
    assert rules.used(RunKind.NORMAL) + rules.used(RunKind.EXTRA) == len(ran)
    assert search.record["first_difference"] is None


# The order and the origins


def test_a_waiting_candidate_of_the_rules_keeps_both_origins() -> None:
    search = Hybrid(turn(listing()), turn(fix("3.0")))
    outcome = search.search(only("3.0"))
    assert search.candidate("3.0") == {
        "changes": [{"package": "sample", "version": "3.0", "origins": [RULE, AI]}],
        "proposed_by": ["rule", "ai"],
        "place": 4,
        "tested": "after_ai",
        "rules_would_choose": False,
    }
    assert search.labels == ["rule", "rule", "rule", "hybrid"]
    assert search.record["first_difference"] == 4
    assert search.record["final_candidate_place"] == 4
    # It was tested once, and the repeated suggestion used no place in the list.
    assert search.tried.count("3.0") == 1 and outcome.generated == 6
    assert outcome.result.duplicates == 1


def test_a_new_suggestion_has_only_the_ai_as_its_origin() -> None:
    search = Hybrid(turn(listing()), turn(fix("2.5")))
    offer(search, 3)
    search.search(only("2.5"))
    found = search.candidate("2.5")
    assert found["changes"][0]["origins"] == [AI] and found["proposed_by"] == ["ai"]
    assert search.labels[-1] == "agentic" and found["rules_would_choose"] is False


def test_every_candidate_is_recorded_with_its_place() -> None:
    search = Hybrid(turn(listing()), turn(fix("3.0")))
    search.search(only("3.0"))
    seen = {
        item["changes"][0]["version"]: (
            item["place"],
            item["tested"],
            item["rules_would_choose"],
        )
        for item in search.record["candidates"]
    }
    assert seen == {
        "2.1": (1, "before_ai", True),
        "2.3": (2, "before_ai", True),
        "2.4": (3, "before_ai", True),
        "3.0": (4, "after_ai", False),
        "2.5": (None, "not_tested", None),
        "1.8": (None, "not_tested", None),
    }


def test_an_ai_that_agrees_with_the_rules_changes_nothing() -> None:
    search = Hybrid(turn(listing()), turn(fix("2.5")))
    search.search(only("2.5"))
    assert search.candidate("2.5")["tested"] == "after_ai"
    assert search.candidate("2.5")["changes"][0]["origins"] == [RULE, AI]
    assert search.record["first_difference"] is None


def test_suggestions_are_sorted_by_the_shared_ranking() -> None:
    script = turn(listing()), turn(fix("3.0"), fix("2.5")), GIVE_UP
    search = Hybrid(*script)
    outcome = search.search(never)
    # The rest of the rules follows when the AI has nothing more.
    assert search.tried == ["2.1", "2.3", "2.4", "2.5", "3.0", "1.8"]
    assert outcome.result.status is Termination.EXHAUSTED
    assert "the AI suggested nothing new" in outcome.result.reason


def test_a_tested_version_is_refused() -> None:
    search = Hybrid(turn(listing()), turn(fix("2.3")))
    search.search(never)
    # The rules go on after it.
    assert search.tried == ["2.1", "2.3", "2.4", "2.5", "3.0", "1.8"]
    assert search.candidate("2.3")["changes"][0]["origins"] == [RULE]
    refused: Any = search.case.failure["refused_suggestions"]
    assert refused[0]["reason"] == ALREADY_TRIED


# Later failures


def test_both_strategies_answer_a_later_failure() -> None:
    script = [
        turn(listing()),
        turn(fix("2.5")),
        turn(listing("other-kit")),
        turn(fix("1.3", "other-kit")),
    ]
    search = Hybrid(*script, index=BOTH)
    done = {"sample": "2.5", "other-kit": "1.3"}

    def result(pins: Pins) -> RunResult:
        if pins == done:
            return PASSED
        return failed("other-kit", "1.0") if pins.get("sample") == "2.5" else never({})

    outcome = search.search(result)
    assert outcome.result.status is Termination.VERIFIED
    assert search.ran[3:] == [{"sample": "2.5"}, done]
    # The rules offered 1.1, 1.2 and 1.3 for this failure, and the AI agreed with 1.3.
    assert search.candidate("1.3", "2.5") == {
        "changes": [
            {"package": "other-kit", "version": "1.3", "origins": [RULE, AI]},
            {"package": "sample", "version": "2.5", "origins": [RULE, AI]},
        ],
        "proposed_by": ["rule", "ai"],
        "place": 5,
        "tested": "after_ai",
        "rules_would_choose": False,
    }
    assert search.candidate("1.1", "2.5")["proposed_by"] == ["rule"]
    assert search.labels[-1] == "hybrid"


def test_before_the_turn_only_the_rules_answer_a_later_failure() -> None:
    search = Hybrid(GIVE_UP, index=BOTH)
    search.search(lambda pins: failed("other-kit", "1.0"))
    assert search.requests[:3] == [0, 0, 0]
    changes = search.candidate("1.1", "2.1")["changes"]
    assert [item["origins"] for item in changes] == [[RULE], [RULE]]


@pytest.mark.parametrize("rules_repeat", [True, False])
def test_a_state_that_is_found_in_two_ways_keeps_every_origin(
    rules_repeat: bool,
) -> None:
    """First by the rules from sample, then from the other-kit that the AI changed."""
    script = [
        turn(listing("other-kit")),
        turn(fix("1.3", "other-kit")),
        turn(listing()),
        turn(fix("2.1")),
    ]
    search = Hybrid(*script, index=BOTH, named=("sample", "other-kit"))
    rules = search.strategy.rules

    def propose(targets: Any, graph: Any, category: Any, **options: Any) -> Any:
        batch = rules(targets, graph, category, **options)
        repeats = [row.name for row in targets.rows] == ["sample"] and len(search.ran)
        return replace(batch, candidates=()) if repeats and not rules_repeat else batch

    search.strategy.rules = propose
    done = {"sample": "2.1", "other-kit": "1.3"}

    def result(pins: Pins) -> RunResult:
        if pins == done:
            return PASSED
        return (
            failed("sample", "2.0")
            if "sample" not in pins
            else failed("other-kit", "1.0")
        )

    outcome = search.search(result)
    assert outcome.result.status is Termination.VERIFIED
    assert search.ran[3:] == [{"other-kit": "1.3"}, done]
    assert search.candidate("1.3", "2.1")["changes"] == [
        {"package": "other-kit", "version": "1.3", "origins": [RULE, AI]},
        {"package": "sample", "version": "2.1", "origins": [RULE, AI]},
    ]
    assert search.labels[-1] == "hybrid"


def test_the_ai_is_asked_again_only_after_its_own_suggestion_failed() -> None:
    script = [turn(listing()), turn(fix("3.0")), turn(listing()), turn(fix("1.8"))]
    search = Hybrid(*script)
    outcome = search.search(only("1.8"))
    assert outcome.result.status is Termination.VERIFIED
    assert search.tried == ["2.1", "2.3", "2.4", "3.0", "1.8"]
    assert len(questions(search.case)) == 2


def test_an_ai_without_an_idea_is_asked_once_and_the_rules_go_on() -> None:
    search = Hybrid(GIVE_UP)
    outcome = search.search(only("1.8"))
    assert outcome.result.status is Termination.VERIFIED
    assert search.case.job.usage.requests == 1
    assert search.record["first_difference"] is None
    assert search.record["ai_asked"] is True


# When the AI cannot help


def test_normal_use_goes_on_with_the_rules_if_the_ai_is_unavailable() -> None:
    search = Hybrid(http("gemini", 401))
    outcome = search.search(only("1.8"))
    assert outcome.result.status is Termination.VERIFIED
    assert search.tried == ["2.1", "2.3", "2.4", "2.5", "3.0", "1.8"]


def test_an_unavailable_ai_is_not_reported_as_no_repair() -> None:
    search = Hybrid(http("gemini", 401))
    outcome = search.search(never)
    assert len(search.ran) == 6
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert "The AI was not available" in outcome.result.reason


def test_the_comparison_never_continues_with_the_rules_alone() -> None:
    search = Hybrid(http("gemini", 401), mode=Mode.FIXED)
    outcome = search.search(only("1.8"))
    assert len(search.ran) == 3
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert search.case.job.comparison == "unavailable"
    # The rules alone would have gone on to 1.8.
    assert search.record["stopped_by_ai"] is True
    assert search.record["first_difference"] is None


def test_the_comparison_still_tests_waiting_suggestions() -> None:
    script = turn(listing()), turn(fix("3.0"), fix("2.5")), http("gemini", 401)
    search = Hybrid(*script, mode=Mode.FIXED, index=BOTH)
    outcome = search.search(
        lambda pins: (
            failed("other-kit", "1.0") if pins == {"sample": "2.5"} else never({})
        )
    )
    # The AI ended after 2.5. Its second suggestion was tested, 1.8 of the rules was not.
    assert search.tried == ["2.1", "2.3", "2.4", "2.5", "3.0"]
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE


def test_a_job_of_the_comparison_that_needs_no_ai_counts() -> None:
    search = Hybrid(mode=Mode.FIXED)
    assert search.search(only("2.3")).result.status is Termination.VERIFIED
    assert search.case.job.comparison == "counted"


@pytest.mark.parametrize("mode", [Mode.SWITCHING, Mode.FIXED])
@pytest.mark.parametrize("waiting", [False, True])
def test_a_payment_demand_stops_the_job(mode: Mode, waiting: bool) -> None:
    script = [turn(listing()), turn(fix("3.0"), fix("2.5"))] if waiting else []
    search = Hybrid(*script, http("gemini", 402), mode=mode, index=BOTH)
    outcome = search.search(
        lambda pins: (
            failed("other-kit", "1.0") if pins == {"sample": "2.5"} else never({})
        )
    )
    assert len(search.ran) == (4 if waiting else 3)
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert "payment_required" in outcome.result.reason


@pytest.mark.parametrize("mode", [Mode.SWITCHING, Mode.FIXED])
def test_a_payment_demand_to_an_earlier_job_stops_this_one(mode: Mode) -> None:
    search = Hybrid(turn(listing()), mode=mode)
    search.case.world.breaker.note("gemini", ErrorKind.PAYMENT_REQUIRED, 0)
    outcome = search.search(never)
    assert len(search.ran) == 3 and search.case.job.usage.requests == 0
    assert "payment_required" in outcome.result.reason
    # Nothing was sent, so no candidate was tested after a question.
    assert search.record["ai_asked"] is False


def test_the_reason_of_a_payment_demand_is_found_behind_a_name() -> None:
    search = Hybrid(turn(listing()), mode=Mode.FIXED)
    search.case.world.breaker.note("gemini", ErrorKind.PAYMENT_REQUIRED, 0)
    with pytest.raises(StrategyStopped) as found:
        search.case.propose()
    assert found.value.final and found.value.reason.endswith("gemini: payment_required")


def test_an_answer_from_a_wrong_model_stops_the_job() -> None:
    wrong = answer(200, gemini_reply({"text": "x"}, model="another-model"))
    search = Hybrid(wrong)
    outcome = search.search(only("1.8"))
    assert len(search.ran) == 3
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert "model_mismatch" in outcome.result.reason
    assert search.record["stopped_by_ai"] is True


@pytest.mark.parametrize("mode", [Mode.SWITCHING, Mode.FIXED])
def test_another_failed_request_counts_as_an_unavailable_ai(mode: Mode) -> None:
    search = Hybrid(http("gemini", 400), mode=mode)
    outcome = search.search(only("1.8"))
    if mode is Mode.FIXED:
        assert len(search.ran) == 3
        assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    else:
        assert outcome.result.status is Termination.VERIFIED


GEMINI_ONLY: dict[str, tuple[list[Step], str]] = {
    # 1. The model answered, but wrongly.
    "wrong form": ([broken("gemini")] * 2, "gemini: invalid_reply"),
    "refused": ([refused("gemini")], "refused"),
    "cut off": ([cut_off("gemini")], "truncated"),
    # The last failure decides.
    "timeout, wrong form": (
        [TimeoutError(), broken("gemini")],
        "gemini: invalid_reply",
    ),
    # 2. An outage.
    "wrong form, timeout": ([broken("gemini"), TimeoutError()], "gemini: timeout"),
    "timeout": ([TimeoutError()] * 2, "gemini: timeout"),
    "rate limit": ([http("gemini", 429)] * 2, "gemini: rate_limited"),
    "server error": ([http("gemini", 503)] * 2, "gemini: unavailable"),
    # No wrong answer either.
    "refused key": ([http("gemini", 401)], "gemini: authentication"),
    "missing model": ([http("gemini", 404)], "gemini: model_unavailable"),
    "refused request": ([http("gemini", 400)], "invalid_request"),
    "unknown": ([http("gemini", 302)], "unknown"),
    "daily limit": ([daily("gemini")], "gemini: quota_exhausted"),
    # 4. Hard stops.
    "payment": ([http("gemini", 402)], "payment_required"),
    "wrong model": ([other_model("gemini")], "model_mismatch"),
}
WRONG = ("wrong form", "refused", "cut off", "timeout, wrong form")
HARD = ("payment", "wrong model")


@pytest.mark.parametrize("waiting", [False, True], ids=["nothing", "waiting"])
@pytest.mark.parametrize("mode", [Mode.SWITCHING, Mode.FIXED])
@pytest.mark.parametrize("name", GEMINI_ONLY)
def test_who_goes_on_after_the_ai_failed(name: str, mode: Mode, waiting: bool) -> None:
    """The table of Day 30: which failures let the rules go on. 1.8 is their last one."""
    script, reason = GEMINI_ONLY[name]
    first = [turn(listing()), turn(fix("2.5"), fix("3.0"))] if waiting else []
    search = Hybrid(*first, *script, mode=mode, index=BOTH)

    def result(pins: Pins) -> RunResult:
        if pins == {"sample": "1.8"}:
            return PASSED
        return failed("other-kit", "1.0") if pins == {"sample": "2.5"} else never({})

    outcome = search.search(result)
    job = search.case.job.record()
    assert job["reason"] == reason
    assert wrong_answer(reason) is (name in WRONG)
    ends = name in HARD or (mode is Mode.FIXED and name not in WRONG)
    before = ["2.1", "2.3", "2.4"]
    if not ends:
        assert outcome.result.status is Termination.VERIFIED
        assert search.tried == [*before, "2.5", "3.0", "1.8"]
        assert search.candidate("1.8")["proposed_by"] == ["rule"]
        assert search.record["final_candidate_place"] == 6
    else:
        assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
        # A suggestion that waits is still tested, but not after a hard stop.
        left = ["2.5"] if name in HARD else ["2.5", "3.0"]
        assert search.tried == before + (left if waiting else [])
    assert search.record["stopped_by_ai"] is ends
    if mode is Mode.SWITCHING:
        assert job["comparison"] == "excluded"
    else:
        # It cannot tell a wrong answer from an outage, so the reason is needed as well.
        assert job["comparison"] == (
            "unavailable" if job["ending"] == "ai_unavailable" else "stopped"
        )


@pytest.mark.parametrize("mode", [Mode.SWITCHING, Mode.FIXED])
@pytest.mark.parametrize(
    "limits",
    [AiLimits(max_requests=2), AiLimits(max_tokens=4_000), AiLimits(max_tool_calls=1)],
    ids=["requests", "tokens", "tool calls"],
)
def test_the_rules_go_on_after_a_limit_of_the_job(mode: Mode, limits: AiLimits) -> None:
    search = Hybrid(*[turn(listing())] * 9, mode=mode)
    search.case.job.usage.limits = limits
    outcome = search.search(only("1.8"))
    assert outcome.result.status is Termination.VERIFIED
    assert search.case.job.record()["ending"] in (None, "budget_used_up")
    assert search.record["stopped_by_ai"] is False
    assert search.tried == ["2.1", "2.3", "2.4", "2.5", "3.0", "1.8"]


def test_a_wrong_answer_without_a_repair_is_reported_as_in_normal_use() -> None:
    ends = []
    for mode in (Mode.SWITCHING, Mode.FIXED):
        search = Hybrid(refused("gemini"), mode=mode)
        outcome = search.search(never)
        ends.append((outcome.result.status, outcome.result.reason, search.tried))
    assert ends[0] == ends[1]
    assert ends[0][0] is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert "refused" in ends[0][1] and len(ends[0][2]) == 6


def test_no_question_follows_a_wrong_answer() -> None:
    search = Hybrid(refused("gemini"), mode=Mode.FIXED)
    search.search(never)
    assert search.requests == [0, 0, 0, 1, 1, 1]


def test_the_reasons_of_a_wrong_answer() -> None:
    assert {kind.value for kind in WRONG_ANSWERS} == {
        *("invalid_reply", "refused", "truncated")
    }
    for kind in ErrorKind:
        wrong = kind in WRONG_ANSWERS
        assert wrong_answer(kind.value) is wrong
        assert wrong_answer(f"gemini: {kind.value}") is wrong
    for text in (None, "", "no provider", "max_tokens", "not refused"):
        assert not wrong_answer(text)
    # Two providers are no job of the comparison, so the last one does not decide.
    assert not wrong_answer("gemini: timeout, groq: invalid_reply")


def test_an_ai_at_its_limit_leaves_the_rest_to_the_rules() -> None:
    search = Hybrid(*[turn(listing())] * 8, mode=Mode.FIXED)
    outcome = search.search(only("1.8"))
    assert outcome.result.status is Termination.VERIFIED
    assert search.candidate("1.8")["rules_would_choose"] is True


def test_an_own_key_in_a_reply_stops_the_job() -> None:
    search = Hybrid(own_key("gemini"))
    with pytest.raises(OwnKeyFound):
        search.search(never)
    assert len(search.ran) == 3
    # The record is complete also then.
    assert search.record["turned_to_ai_after"] == 3
    assert not search.case.agent.rules_may_repair


@pytest.mark.parametrize("after", [0, 1])
def test_an_own_key_in_a_log_stops_the_job_before_the_ai_is_asked(after: int) -> None:
    search = Hybrid()
    count = 0

    def read(evidence: Any) -> bytes:
        nonlocal count
        count += 1
        return GROQ_KEY.encode() if count > after else b""

    search.case.agent._read_log = read
    with pytest.raises(OwnKeyFound):
        search.search(never)
    assert len(search.ran) == after and search.case.job.usage.requests == 0
    assert not search.case.agent.rules_may_repair


@pytest.mark.parametrize(
    ("make", "mode", "stopped"),
    [
        (lambda name: http(name, 402), Mode.SWITCHING, True),
        (lambda name: http(name, 402), Mode.FIXED, True),
        (other_model, Mode.SWITCHING, True),
        (other_model, Mode.FIXED, True),
        (lambda name: http(name, 401), Mode.FIXED, True),
        # Nobody had to stop anything here: neither strategy had a candidate.
        (lambda name: http(name, 401), Mode.SWITCHING, False),
        (refused, Mode.FIXED, False),
        (cut_off, Mode.FIXED, False),
        (lambda name: GIVE_UP, Mode.FIXED, False),
    ],
)
def test_a_stop_is_recorded_if_the_rules_had_nothing(
    make: Callable[[str], Step], mode: Mode, stopped: bool
) -> None:
    search = Hybrid(make("gemini"), mode=mode)
    offer(search, 0)
    if mode is Mode.SWITCHING:
        for name in ("groq", "openrouter"):
            search.case.world.services[name] = Service(make(name))
    outcome = search.search(never)
    assert search.ran == [] and search.record["turned_to_ai_after"] == 0
    assert search.record["stopped_by_ai"] is stopped
    unavailable = outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert unavailable is (make("gemini") is not GIVE_UP)


# Limits


def many(count: int) -> tuple[Any, ...]:
    return tuple(release(f"2.{number}", NATIVE) for number in range(1, count + 1))


@pytest.mark.parametrize(("reserve", "kept"), [(3, ["2.3", "2.4"]), (1, ["2.3"])])
def test_the_rules_leave_room_for_the_ai(
    monkeypatch: pytest.MonkeyPatch, reserve: int, kept: list[str]
) -> None:
    assert AI_RESERVE == 3
    # One answer has at most two suggestions, so only a smaller reserve can be too small.
    monkeypatch.setattr(hybrid_search, "AI_RESERVE", reserve)
    script = turn(fix("2.10")), turn(fix("2.4", "other-kit"), fix("2.3", "other-kit"))
    index = {"sample": many(40), "other-kit": many(40)}
    search = Hybrid(*script, index=index)
    outcome = search.search(lambda pins: failed("other-kit", "1.0"))
    generated = search.record["candidates"]
    by_ai = [item for item in generated if item["proposed_by"] == ["ai"]]
    left = DEFAULT_LIMITS.generated - reserve
    assert outcome.generated == len(generated) == left + len(kept)
    # The cheapest suggestions stay, whatever the order of the AI.
    assert [item["changes"][0]["version"] for item in by_ai] == kept


def test_the_run_limits_are_those_of_every_search() -> None:
    search = Hybrid(
        turn(listing()), turn(fix("2.12")), GIVE_UP, index={"sample": many(15)}
    )
    outcome = search.search(never)
    assert outcome.used(RunKind.NORMAL) == 8 == len(search.ran)
    assert outcome.result.status is Termination.RESOURCE_LIMIT


def test_the_time_of_the_ai_counts() -> None:
    # The question to the package index takes 2 seconds, and every answer of the AI 10.
    search = Hybrid(turn(listing()), turn(fix("2.5")), cost=2)
    search.case.world.takes = 10

    def slow(pins: Pins) -> RunResult:
        search.case.world.time += 30
        return never(pins)

    outcome = search.search(slow, limits=SearchLimits(wall_seconds=100))
    assert outcome.result.status is Termination.TIMEOUT
    assert len(search.ran) == 3 and search.case.job.usage.requests == 1


def test_a_strategy_belongs_to_one_search() -> None:
    search = Hybrid()
    search.search(only("2.1"))
    with pytest.raises(ValueError, match="one search"):
        search.search(only("2.1"))
    with pytest.raises(ValueError, match="need room"):
        Hybrid().search(never, limits=SearchLimits(generated=3, follow_up_reserve=1))


def test_limited_validation_stays_limited() -> None:
    outcome = Hybrid().search(only("2.1"), has_oracle=False)
    assert outcome.result.status is Termination.LIMITED_VALIDATION


def test_the_comparison_has_no_extra_run_for_the_rules_alone() -> None:
    script = [
        turn(listing()),
        turn(fix("2.4"), fix("2.5")),
        http("gemini", 401),
    ]
    search = Hybrid(
        *script, mode=Mode.FIXED, index={"sample": many(9), "other-kit": KIT}
    )
    outcome = search.search(
        lambda pins: (
            PASSED
            if len(pins) == 2
            else failed("other-kit", "1.0")
            if pins == {"sample": "2.4"}
            else never({})
        ),
        limits=SearchLimits(runs=5),
    )
    # 2.9 still waits, but the extra runs are only for two changed packages.
    assert outcome.used(RunKind.NORMAL) == 5 and outcome.used(RunKind.EXTRA) == 0
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert search.record["stopped_by_ai"] is True


def test_an_extra_run_is_compared_with_the_extra_run_of_the_rules() -> None:
    search = Hybrid(GIVE_UP, index={"sample": many(12), "other-kit": KIT})
    outcome = search.search(
        lambda pins: PASSED if len(pins) == 2 else failed("other-kit", "1.0")
    )
    assert outcome.result.status is Termination.VERIFIED
    assert outcome.used(RunKind.EXTRA) == 1
    # Changes of one package still waited, but the rules could not test them either.
    assert search.candidate("1.1", "2.1")["place"] == 9
    assert search.candidate("1.1", "2.1")["rules_would_choose"] is True
    assert search.record["first_difference"] is None


def test_an_extra_run_that_both_would_choose_is_no_difference() -> None:
    script = [
        turn(listing()),
        turn(fix("2.4"), fix("2.5")),
        turn(listing("other-kit")),
        turn(fix("1.1", "other-kit")),
    ]
    search = Hybrid(*script, index={"sample": many(12), "other-kit": KIT})
    outcome = search.search(
        lambda pins: (
            PASSED
            if len(pins) == 2
            else failed("other-kit", "1.0")
            if pins == {"sample": "2.4"}
            else never({})
        ),
        limits=SearchLimits(runs=5),
    )
    assert outcome.result.status is Termination.VERIFIED
    found = search.candidate("1.1", "2.4")
    # 2.9 of the rules still waits and is cheaper, but it cannot use an extra run.
    assert search.candidate("2.9")["place"] is None
    assert found["place"] == 6 and found["proposed_by"] == ["rule", "ai"]
    assert found["rules_would_choose"] is True


@pytest.mark.parametrize("strategy", ["rule", "ai", "hybrid"])
def test_too_many_named_packages_end_every_search_alike(strategy: str) -> None:
    names = [f"kit-{number}" for number in range(MAX_PACKAGES + 1)]
    manifest = "".join(f"{name}==1.0\n" for name in names)
    search = Hybrid(turn(fix("1.1", names[0])), index=dict.fromkeys(names, KIT))
    evidence = search.case.evidence
    named = tuple(RequestedRequirement(name, "==1.0") for name in names)
    search.case.evidence = replace(
        evidence, failure=replace(evidence.failure, requirements=named)
    )
    if strategy == "hybrid":
        outcome = search.search(never, manifest=manifest)
    else:
        outcome = search_repair(
            manifest,
            search.case.evidence,
            target=TARGET,
            profile=PROFILE,
            allowed_edits=ALLOWED,
            run=lambda candidate, label: PASSED,
            propose=search.strategy.rules if strategy == "rule" else search.case.agent,
            has_oracle=True,
            now=lambda: 0.0,
        )
    assert outcome.result.status is Termination.RESOURCE_LIMIT
    assert outcome.runs == () and search.case.index.calls == []
    assert search.case.job.usage.requests == 0


def test_the_ai_is_asked_about_a_later_failure_if_the_rules_have_no_room() -> None:
    script = [
        turn(listing()),
        turn(fix("2.10")),
        turn(listing("other-kit")),
        turn(fix("1.3", "other-kit")),
    ]
    search = Hybrid(*script, index={"sample": many(40), "other-kit": KIT})
    done = {"sample": "2.10", "other-kit": "1.3"}
    outcome = search.search(
        lambda pins: PASSED if pins == done else failed("other-kit", "1.0")
    )
    assert outcome.result.status is Termination.VERIFIED
    assert search.candidate("1.3", "2.10")["proposed_by"] == ["ai"]


def test_no_question_follows_the_last_normal_run() -> None:
    script = turn(listing()), turn(fix("2.4"), fix("2.5"))
    search = Hybrid(*script, index={"sample": many(9)})
    outcome = search.search(never, limits=SearchLimits(runs=5))
    assert outcome.used(RunKind.NORMAL) == 5
    assert len(questions(search.case)) == 1 and search.case.job.usage.requests == 2


def test_an_ai_that_could_not_be_asked_leaves_the_candidates_before_it() -> None:
    search = Hybrid(GIVE_UP, index=BOTH)
    search.case.world.breaker.note("gemini", ErrorKind.AUTHENTICATION, 0)
    search.search(lambda pins: failed("other-kit", "1.0"))
    record = search.record
    assert record["turned_to_ai_after"] == 3 and record["ai_asked"] is False
    assert {item["tested"] for item in record["candidates"]} <= {
        "before_ai",
        "not_tested",
    }
    failures: Any = search.case.agent.record()["failures"]
    assert len(failures) == 1


def test_a_limit_does_not_hide_that_the_ai_was_missing() -> None:
    search = Hybrid(http("gemini", 401), index={"sample": many(10)})
    outcome = search.search(never)
    assert outcome.result.status is Termination.RESOURCE_LIMIT
    assert "The AI was not available" in outcome.result.reason


def test_the_order_stays_right_after_one_is_taken_out() -> None:
    costs = {f"=={n}.0": n for n in range(1, 9)}
    states = [
        SearchState((ConstraintEdit("sample", "==9.0", version, "test"),))
        for version in costs
    ]
    for gone in states:
        queue = PriorityQueue(
            8, Visited(8), lambda state: costs[state.edits[0].to_constraint]
        )
        for state in (states[i] for i in (0, 4, 1, 6, 5, 2, 3, 7)):
            queue.push(state)
        queue.remove(gone.key)
        assert [queue.pop() for _ in range(7)] == [
            item for item in states if item != gone
        ]
        with pytest.raises(EmptyQueue):
            queue.remove(gone.key)


# The label of a repair


@pytest.mark.parametrize(
    ("rules", "label"),
    [
        (["python.nearest-wheel"], "rule"),
        ([AI_RULE], "agentic"),
        ([BOTH_RULE], "hybrid"),
        ([AI_RULE, AI_RULE], "agentic"),
        ([AI_RULE, "python.nearest-wheel"], "hybrid"),
        ([BOTH_RULE, "python.nearest-wheel"], "hybrid"),
    ],
)
def test_the_label_follows_every_change(rules: Sequence[str], label: str) -> None:
    edits = tuple(
        ConstraintEdit(package, f"=={old}", "==9.0", rule)
        for (package, old), rule in zip(
            [("sample", "2.0"), ("other-kit", "1.0")], rules, strict=False
        )
    )
    state = SearchState(edits)
    candidate = state.to_candidate(MANIFEST, candidate_id="x")
    assert candidate.strategy == label
    assert SearchState.from_candidate(candidate, MANIFEST) == state
    for other in {"rule", "agentic", "hybrid"} - {label}:
        wrong = candidate.model_copy(update={"strategy": other})
        with pytest.raises(ValueError):
            SearchState.from_candidate(wrong, MANIFEST)


# From the Codex review


def test_an_index_error_for_one_package_leaves_the_other_one_to_both() -> None:
    index = {"sample": IndexErrorResponse("made up"), "other-kit": KIT}
    both = ("sample", "other-kit")
    search = Hybrid(GIVE_UP, index=index, named=both)
    outcome = search.search(
        lambda pins: PASSED if pins == {"other-kit": "1.2"} else never(pins)
    )
    assert outcome.result.status is Termination.VERIFIED
    assert search.tried == ["1.1", "1.2"]
    # Without a repair, nobody knows what the missing versions would have changed.
    search = Hybrid(GIVE_UP, index=index, named=both)
    outcome = search.search(never)
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE
    assert search.tried == ["1.1", "1.2", "1.3"]
    assert [name for name, _ in search.case.index.calls].count("sample") == 1


def test_an_index_error_without_an_idea_of_the_ai_is_not_no_repair() -> None:
    search = Hybrid(GIVE_UP, index={"sample": IndexErrorResponse("made up")})
    outcome = search.search(never)
    assert outcome.result.status is Termination.INFRASTRUCTURE_UNAVAILABLE


def chain(pins: Pins) -> RunResult:
    """Every changed sample leads to other-kit, and every pair to third-kit."""
    names = {1: "other-kit", 2: "third-kit"}
    return failed(names[len(pins)], "1.0") if len(pins) in names else never({})


def test_no_question_follows_the_last_extra_run() -> None:
    manifest = MANIFEST + "third-kit==1.0\n"
    index = {"sample": many(12), "other-kit": KIT, "third-kit": ()}
    script = [GIVE_UP, *[GIVE_UP] * 20, http("gemini", 401)]
    search = Hybrid(*script, mode=Mode.FIXED, index=index)
    outcome = search.search(chain, manifest=manifest)
    assert outcome.used(RunKind.NORMAL) == 8 and outcome.used(RunKind.EXTRA) == 2
    # The failure of the last run was not sent: no run is left for an answer.
    assert search.case.job.usage.requests == search.requests[-1]


def test_the_failure_of_the_last_normal_run_can_still_be_asked_about() -> None:
    script = [GIVE_UP, turn(listing("other-kit")), turn(fix("1.4", "other-kit"))]
    kits = (*KIT, release("1.4", NATIVE))
    search = Hybrid(*script, index={"sample": many(8), "other-kit": kits})
    done = {"sample": "2.8", "other-kit": "1.4"}
    rules = search.strategy.rules

    def propose(targets: Any, graph: Any, category: Any, **options: Any) -> Any:
        batch = rules(targets, graph, category, **options)
        return replace(batch, candidates=()) if search.ran else batch

    search.strategy.rules = propose

    def result(pins: Pins) -> RunResult:
        if pins == done:
            return PASSED
        return failed("other-kit", "1.0") if pins == {"sample": "2.8"} else never({})

    outcome = search.search(result)
    assert outcome.result.status is Termination.VERIFIED
    assert outcome.used(RunKind.NORMAL) == 8 and outcome.used(RunKind.EXTRA) == 1


def test_a_tested_version_uses_no_place_when_it_comes_back() -> None:
    script = [
        turn(listing("other-kit")),
        turn(fix("1.1", "other-kit")),
        GIVE_UP,
    ]
    index = {"sample": RELEASES[1:2], "other-kit": KIT}
    search = Hybrid(*script, index=index, named=("sample", "other-kit"))
    outcome = search.search(
        lambda pins: (
            failed("sample", "2.0")
            if "sample" not in pins
            else failed("other-kit", "1.0")
        )
    )
    keys = [
        tuple((c["package"], c["version"]) for c in item["changes"])
        for item in search.record["candidates"]
    ]
    assert outcome.result.duplicates > 0
    assert outcome.generated == len(keys) == len(set(keys))


def test_two_spellings_of_a_version_are_one_candidate() -> None:
    index = {"sample": tuple(release(v, NATIVE) for v in ("2.1", "2.2", "2.3", "2.4"))}
    search = Hybrid(turn(listing()), turn(fix("2.4.0")), index=index)
    ai = {"sample": (release("2.4.0", NATIVE),)}
    search.case.agent._index = JobIndex(FakeIndex(ai))
    outcome = search.search(only("2.4"))
    assert outcome.result.status is Termination.VERIFIED
    assert search.tried == ["2.1", "2.2", "2.3", "2.4"]
    assert search.candidate("2.4")["changes"][0]["origins"] == [RULE, AI]
    assert search.record["first_difference"] is None


def test_every_model_that_suggested_a_change_is_recorded() -> None:
    groq = {**AI, "provider": "groq", "model": "made-up"}
    candidate = HybridCandidate({"sample": []}, {"sample": "2.5"}, {"ai"})
    for origin in (AI, groq, RULE, AI):
        candidate.add("sample", origin)
    record: Any = candidate.record()
    assert record["changes"][0]["origins"] == [RULE, AI, groq]


def test_the_agent_names_the_model_of_the_last_suggestion() -> None:
    def groq_turn(name: str, arguments: dict[str, str]) -> Step:
        function = {"name": name, "arguments": json.dumps(arguments)}
        call = {"id": f"fc_{name}", "type": "function", "function": function}
        return answer(200, groq_reply({"tool_calls": [call]}, "tool_calls"))

    case = Case(
        turn(listing()),
        turn(fix("2.1")),
        http("gemini", 401),
        providers=("gemini", "groq"),
        scripts={
            "groq": [
                groq_turn("list_versions", {"package": "sample"}),
                groq_turn("suggest_fix", {"package": "sample", "version": "2.1"}),
            ]
        },
    )
    case.propose()
    (key,) = case.agent._origins
    assert case.agent.origin_of(key)[0] == "gemini"
    case.propose()
    assert case.agent.origin_of(key)[0] == "groq"
    # The AI search still names the first one.
    assert case.agent._origins[key][0] == "gemini"


def test_a_waiting_suggestion_can_still_be_a_repair_without_the_ai() -> None:
    """The repair is real, and the job says that the AI was missing. As in the AI search."""
    script = turn(listing()), turn(fix("2.5"), fix("3.0")), http("gemini", 401)
    search = Hybrid(*script, mode=Mode.FIXED, index=BOTH)

    def result(pins: Pins) -> RunResult:
        if pins == {"sample": "3.0"}:
            return PASSED
        return failed("other-kit", "1.0") if pins == {"sample": "2.5"} else never({})

    outcome = search.search(result)
    assert outcome.result.status is Termination.VERIFIED
    assert search.tried[-1] == "3.0" and search.case.job.usage.requests == 3
    # A field of its own in the report, so no script has to read the reason.
    report = json.loads(ai_report(search.case.agent.record()).model_dump_json())
    assert report["details"]["ai"]["comparison"] == "unavailable"
