import json
import random
from dataclasses import FrozenInstanceError
from decimal import Decimal
from fractions import Fraction
from itertools import repeat
from pathlib import Path
from typing import Any

import pytest

from reproproof import search_state, search_trace
from reproproof.adapters.python import requirement_rows
from reproproof.interfaces import Manifest
from reproproof.search_constraints import PythonConstraint, intersect, parse_manifest
from reproproof.search_control import (
    Budget,
    BudgetExceeded,
    CapacityExceeded,
    EmptyQueue,
    Exhaustion,
    Meter,
    PriorityQueue,
    Visited,
)
from reproproof.search_state import ConstraintEdit, SearchState
from reproproof.search_trace import Action, Reason, SearchTrace


def state(number: int) -> SearchState:
    return SearchState((ConstraintEdit(f"fixture-{number}", "==1", "==2", "upgrade"),))


def test_state_identity_and_contract_round_trip() -> None:
    first = ConstraintEdit("Fixture_A", " == 1 ", ">=2,<3", "range")
    second = ConstraintEdit("fixture-b", "*", "==2", "pin")
    original = SearchState((first, second))
    reordered = SearchState(
        (
            second,
            ConstraintEdit("fixture-a", "==1", "<3,>=2", "other-rule"),
        )
    )
    assert original == reordered and hash(original) == hash(reordered)
    assert original.key == (("fixture-a", "<3,>=2"), ("fixture-b", "==2"))
    with pytest.raises(FrozenInstanceError):
        original.edits = ()  # type: ignore[misc]
    baseline = "Fixture_A == 1\r\nfixture-b\r\n# preserve this\r\n"
    candidate = original.to_candidate(baseline, candidate_id="example")
    assert candidate.edits[0].replacement == (
        "fixture-a<3,>=2\r\nfixture-b==2\r\n# preserve this\r\n"
    )
    restored = SearchState.from_candidate(candidate, baseline)
    assert restored.edits == original.edits
    with pytest.raises(ValueError, match="baseline"):
        SearchState.from_candidate(candidate, baseline.replace("\r\n", "\n"))


def test_candidate_rejects_ambiguous_or_unrepresentable_edits() -> None:
    first = state(1).edits[0]
    with pytest.raises(ValueError, match="at most once"):
        SearchState((first, first))
    with pytest.raises(ValueError, match="requires a change"):
        ConstraintEdit("fixture-a", "==1", "==1", "no-op")
    with pytest.raises(ValueError, match="plain"):
        state(1).to_candidate("fixture-1==1 # keep\n", candidate_id="example")
    with pytest.raises(ValueError, match="plain"):
        state(1).to_candidate(
            'fixture-1==1; python_version >= "3.12"\n', candidate_id="example"
        )
    with pytest.raises(ValueError, match="one baseline line"):
        state(1).to_candidate("fixture-1==8\n", candidate_id="example")
    with pytest.raises(ValueError, match="plain"):
        state(1).to_candidate(
            "fixture-1==1\nfixture-1==1 # duplicate\n", candidate_id="example"
        )


def test_visited_bound_and_duplicate() -> None:
    visited = Visited(1)
    assert visited.add(state(1).key)
    assert state(1).key in visited and not visited.add(state(1).key)
    with pytest.raises(CapacityExceeded, match="Visited"):
        visited.add(state(2).key)
    assert state(2).key not in visited


@pytest.mark.parametrize(
    "arguments", [(0, 1, 1, 1), (1, 0, 1, 1), (1, 1, 0, 1), (1, 1, 1, float("inf"))]
)
def test_invalid_budget(arguments: tuple[int, int, int, float]) -> None:
    with pytest.raises(ValueError):
        Budget(*arguments)


@pytest.mark.parametrize("reason", list(Exhaustion))
def test_meter_exhausts_at_exact_limits(reason: Exhaustion) -> None:
    clock = [20.0]
    meter = Meter(Budget(1, 1, 1, 1), lambda: clock[0])
    depth = 1
    operation = meter.generate
    if reason is Exhaustion.GENERATED:
        meter.generate(depth)
    elif reason is Exhaustion.EXECUTED:
        meter.execute(depth)
        operation = meter.execute
    elif reason is Exhaustion.DEPTH:
        depth += 1
    else:
        clock[0] += 1
    assert meter.exhausted(depth) is reason
    with pytest.raises(BudgetExceeded) as failure:
        operation(depth)
    assert failure.value.reason is reason


def test_heap_order_for_1000_shuffles() -> None:
    items = [state(index) for index in range(12)]
    scores = {item.key: index % 3 for index, item in enumerate(items)}
    expected = sorted(items, key=lambda value: (scores[value.key], value.key))
    randomizer = random.Random(9)
    for _ in range(1000):
        randomizer.shuffle(items)
        queue = PriorityQueue(
            len(items), Visited(len(items)), lambda item: scores[item.key]
        )
        for item in items:
            assert queue.push(item)
        assert [queue.pop() for _ in items] == expected


def test_queue_rejects_duplicates_overflow_and_nonfinite_scores() -> None:
    visited = Visited(3)
    queue = PriorityQueue(
        1, visited, lambda item: 0 if item == state(1) else float("nan")
    )
    assert queue.push(state(1))
    assert not queue.push(state(1))
    with pytest.raises(CapacityExceeded, match="Priority"):
        queue.push(state(2))
    assert len(queue) == 1 and state(2).key not in visited
    assert queue.pop() == state(1) and not queue.push(state(1))
    with pytest.raises(ValueError, match="finite"):
        queue.push(state(2))
    assert state(2).key not in visited


def test_hostile_duplicate_source_stops_even_without_clock_progress() -> None:
    meter = Meter(Budget(5, 10, 2, 10), lambda: 0)
    queue = PriorityQueue(2, Visited(2), lambda _: 0)
    source = repeat(state(1))
    # The test guard makes an unbudgeted regression fail without hanging pytest.
    for _ in range(100):
        try:
            meter.generate(1)
        except BudgetExceeded as error:
            assert error.reason is Exhaustion.GENERATED
            break
        if queue.push(next(source)):
            meter.execute(1)
            queue.pop()
    else:
        pytest.fail("Hostile generation exceeded its budget")
    assert (meter.generated, meter.executed) == (5, 1)


def test_final_generated_candidate_can_execute_only_within_execution_limit() -> None:
    meter = Meter(Budget(1, 1, 1, 10), lambda: 0)
    meter.generate(1)
    meter.execute(1)
    with pytest.raises(BudgetExceeded) as failure:
        meter.execute(1)
    assert failure.value.reason is Exhaustion.EXECUTED


@pytest.mark.parametrize(
    ("clauses", "version", "prereleases", "accepted"),
    [
        ((">=1,<3", "!=2"), "2", None, False),
        ((">=1,<3", "!=2"), "2.1", None, True),
        (("~=1.4", "<1.8"), "1.8", None, False),
        (("~=1.4", "<1.8"), "1.7", None, True),
        (("==1.2",), "1.2+local", None, True),
        (("==1.2+local",), "1.2+other", None, False),
        ((">=1,<2",), "1.5rc1", False, False),
        ((">=1,<2",), "1.5rc1", True, True),
        ((">=1.5rc1,<2",), "1.5rc2", None, True),
        (("===legacy",), "legacy", None, True),
        (("===legacy",), "different", None, False),
    ],
)
def test_constraint_conjunction(
    clauses: tuple[str, ...], version: str, prereleases: bool | None, accepted: bool
) -> None:
    constraints = [PythonConstraint("fixture-a", clauses[0], "direct")]
    constraints.extend(
        PythonConstraint("Fixture_A", spec, "transitive") for spec in clauses[1:]
    )
    constraints.append(PythonConstraint("fixture-other", "==999", "direct"))
    assert (
        intersect("fixture-a", constraints, prereleases=prereleases).contains(version)
        is accepted
    )


@pytest.mark.parametrize("allow", [True, False])
def test_manifest_constraints_follow_adapter_and_allowlist(
    tmp_path: Path, allow: bool
) -> None:
    name = "requirements.txt"
    (tmp_path / name).write_text(
        'Fixture_A >= 1\n-r other.txt\nfixture-b; python_version < "3.12"\n',
        encoding="utf-8",
    )
    parsed = parse_manifest(
        tmp_path, Manifest(path=name), [name] if allow else ["pyproject.toml"]
    )
    assert parsed.constraints == (
        PythonConstraint("fixture-a", ">=1", "direct", allow),
    )
    assert {row.line_number for row in parsed.unsupported} == {2, 3}
    with pytest.raises(ValueError, match="Only direct"):
        PythonConstraint("fixture-a", ">=1", "transitive", editable=True)


def test_trace_redacts_before_truncation_and_rejects_overflow() -> None:
    trace = SearchTrace(2)
    secret = "private-fixture-value"
    trace.append(Action.GENERATED, Reason.RULE, f"token={secret} " + "x" * 1000)
    trace.append(Action.SKIPPED, Reason.DUPLICATE)
    records = json.loads(trace.to_json())
    assert [record["action"] for record in records] == ["generated", "skipped"]
    assert records[1]["reason"] == "duplicate"
    assert secret not in trace.to_json()
    assert "redacted" in records[0]["detail"].lower()
    assert len(records[0]["detail"]) == 256
    with pytest.raises(CapacityExceeded, match="trace"):
        trace.append(Action.REJECTED, Reason.BUDGET)
    assert len(trace.entries) == 2


@pytest.mark.parametrize(
    "constraint",
    [
        "===x\\",
        "===x\\\n",
        "===x y",
        "== 2",
        "===x\t",
        "===x\x00",
        "===x\x1b",
        "===x\u202e",
    ],
)
def test_unsafe_destination_is_rejected_before_writing(constraint: str) -> None:
    with pytest.raises(ValueError, match="Unsafe characters"):
        SearchState(
            (ConstraintEdit("fixture-a", "==1", constraint, "rule"),)
        ).to_candidate("fixture-a==1\nfixture-other==3\n", candidate_id="example")


@pytest.mark.parametrize(
    "rule",
    [
        "",
        "Bearer text",
        "gsk_" + "x" * 24,
        "password=fixture",
        "/home/fixture",
        "D:\\fixture",
        "Rule",
        "x" * 65,
    ],
)
def test_rule_id_rejects_free_text(rule: str) -> None:
    with pytest.raises(ValueError, match="rule ID"):
        ConstraintEdit("fixture-a", "==1", "==2", rule)


@pytest.mark.parametrize(
    ("destination", "other_rows"),
    [
        ("===x", "fixture-other==3\n"),
        ("~=2.1,!=2.2", "# comment\n--unsupported\nfixture-other==3"),
        ("==2+local", "fixture-other==3\r\nfixture-third[extra]>=1\r\n"),
        ("", "\nfixture-other>=3; python_version >= '3.12'\n"),
    ],
)
def test_accepted_edits_keep_all_other_rows(destination: str, other_rows: str) -> None:
    baseline = "# header\nfixture-a==1\n" + other_rows
    original = SearchState(
        (ConstraintEdit("fixture-a", "==1", destination, "r.id_1-x"),)
    )
    candidate = original.to_candidate(baseline, candidate_id="example")
    replacement = candidate.edits[0].replacement
    assert replacement is not None
    assert replacement.endswith(other_rows)
    assert (
        list(requirement_rows(replacement))[1:] == list(requirement_rows(baseline))[1:]
    )
    assert SearchState.from_candidate(candidate, baseline).edits == original.edits


@pytest.mark.parametrize(
    "baseline", ["fixture-1==1\nfixture-1==1\n", "fixture-other==3\n"]
)
def test_manifest_must_have_exactly_one_matching_baseline_line(baseline: str) -> None:
    with pytest.raises(ValueError, match="one baseline line"):
        state(1).to_candidate(baseline, candidate_id="example")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("strategy", "rule-based"),
        ("extra-lines", "line count"),
        ("duplicate-key", "Duplicate rule"),
        ("padding", "baseline and typed edits"),
        ("extra-rule", "baseline and typed edits"),
    ],
)
def test_candidate_decode_refuses_noncanonical_edits(change: str, message: str) -> None:
    baseline = "fixture-1==1\n"
    candidate = state(1).to_candidate(baseline, candidate_id="example")
    if change == "strategy":
        candidate = candidate.model_copy(update={"strategy": "agentic"})
    elif change == "duplicate-key":
        candidate = candidate.model_copy(
            update={"rationale": '{"fixture-1":"upgrade","fixture-1":"upgrade"}'}
        )
    elif change == "extra-rule":
        candidate = candidate.model_copy(
            update={"rationale": '{"fixture-1":"upgrade","fixture-2":"upgrade"}'}
        )
    else:
        replacement = (
            "fixture-1==2\n\n" if change == "extra-lines" else "fixture-1 ==2\n"
        )
        edit = candidate.edits[0].model_copy(update={"replacement": replacement})
        candidate = candidate.model_copy(update={"edits": (edit,)})
    with pytest.raises(ValueError, match=message):
        SearchState.from_candidate(candidate, baseline)


def test_encoder_checks_parsed_rows_before_publishing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def inconsistent(text: str) -> Any:
        rows = list(requirement_rows(text))
        return iter(rows[:-1] if text.startswith("fixture-1==2\n") else rows)

    monkeypatch.setattr(search_state, "requirement_rows", inconsistent)
    with pytest.raises(ValueError, match="parsed manifest rows"):
        state(1).to_candidate(
            "fixture-1==1\nfixture-other==3\n", candidate_id="example"
        )


def test_encoder_checks_round_trip_before_publishing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(SearchState, "from_candidate", lambda *_: state(2))
    with pytest.raises(ValueError, match="round-trip"):
        state(1).to_candidate("fixture-1==1\n", candidate_id="example")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 9.5])
def test_bad_clock_is_sticky(bad: float) -> None:
    clock = iter([9.0, 10.0, bad, 10.1])
    meter = Meter(Budget(2, 2, 2, 10), lambda: next(clock))
    assert meter.exhausted() is None
    assert meter.exhausted() is Exhaustion.TIME
    assert meter.exhausted() is Exhaustion.TIME


def test_initial_nonfinite_clock_and_elapsed_limit_are_sticky() -> None:
    initial = iter([float("nan"), 10.0])
    assert (
        Meter(Budget(2, 2, 2, 10), lambda: next(initial)).exhausted() is Exhaustion.TIME
    )
    elapsed = iter([9.0, 10.0, 9.0])
    meter = Meter(Budget(2, 2, 2, 1), lambda: next(elapsed))
    assert meter.exhausted() is Exhaustion.TIME
    assert meter.exhausted() is Exhaustion.TIME


@pytest.mark.parametrize("value", [True, Decimal(1), Fraction(1, 2), "1"])
def test_seconds_and_scores_require_builtin_numbers(value: Any) -> None:
    with pytest.raises(ValueError, match="wall-clock"):
        Budget(1, 1, 1, value)
    visited = Visited(1)
    queue = PriorityQueue(1, visited, lambda _: value)
    with pytest.raises(ValueError, match="score"):
        queue.push(state(1))
    assert state(1).key not in visited


def test_bool_count_negative_depth_and_empty_queue() -> None:
    with pytest.raises(ValueError, match="integer"):
        Budget(True, 1, 1, 1)
    with pytest.raises(ValueError, match="depth"):
        Meter(Budget(1, 1, 1, 1), lambda: 0).generate(-1)
    with pytest.raises(EmptyQueue, match="empty"):
        PriorityQueue(1, Visited(1), lambda _: 0).pop()


@pytest.mark.parametrize(
    "allowlist",
    [
        ["./requirements.txt"],
        ["Requirements.txt"],
        ["sub/requirements.txt"],
        ["requirements.txt"],
    ],
)
def test_allowlist_is_exact_and_extras_are_read_only(
    tmp_path: Path, allowlist: list[str]
) -> None:
    name = "requirements.txt"
    (tmp_path / name).write_text(
        "fixture-a==1\nfixture-b[extra]==2\n", encoding="utf-8"
    )
    parsed = parse_manifest(tmp_path, Manifest(path=name), allowlist)
    assert [constraint.editable for constraint in parsed.constraints] == [
        name in allowlist,
        False,
    ]


@pytest.mark.parametrize(
    ("action", "reason"), [("generated", Reason.RULE), (Action.GENERATED, "rule")]
)
def test_trace_rejects_untyped_enums(action: Any, reason: Any) -> None:
    with pytest.raises(TypeError, match="typed trace"):
        SearchTrace(1).append(action, reason)


def test_writer_checks_constraint_again_before_constructing_the_line() -> None:
    candidate_state = state(1)
    # Emulate a future caller that constructs typed edits without the initializer.
    object.__setattr__(candidate_state.edits[0], "to_constraint", "===x\\")
    with pytest.raises(ValueError, match="Unsafe characters"):
        candidate_state.to_candidate(
            "fixture-1==1\nfixture-other==3\n", candidate_id="example"
        )


def test_trace_input_limit_precedes_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    accepted = "x" * 8192
    seen = []

    def observe(detail: str) -> str:
        assert detail == accepted
        seen.append(detail)
        return "redacted"

    monkeypatch.setattr(search_trace, "redact", observe)
    trace = SearchTrace(2)
    trace.append(Action.GENERATED, Reason.RULE, accepted)
    assert trace.entries[0].detail == "redacted"
    with pytest.raises(ValueError, match="input limit"):
        trace.append(Action.GENERATED, Reason.RULE, "x" * 8193)
    assert seen == [accepted] and len(trace.entries) == 1


def test_trace_input_limit_is_8192_characters() -> None:
    assert search_trace.MAX_DETAIL_INPUT == 8192


def test_trace_requires_string_detail() -> None:
    trace = SearchTrace(1)
    with pytest.raises(
        (TypeError, ValueError), match=r"^Search trace detail must be a string\.$"
    ):
        trace.append(Action.GENERATED, Reason.RULE, 42)  # type: ignore[arg-type]
    assert not trace.entries


def test_allowlisted_pyproject_rows_remain_read_only(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies = ["fixture-a==1"]\n', encoding="utf-8"
    )
    (tmp_path / "requirements.txt").write_text("fixture-a==1\n", encoding="utf-8")
    allowed = {"pyproject.toml", "requirements.txt"}
    project = parse_manifest(tmp_path, Manifest(path="pyproject.toml"), allowed)
    requirements = parse_manifest(tmp_path, Manifest(path="requirements.txt"), allowed)
    assert project.constraints == (PythonConstraint("fixture-a", "==1", "direct"),)
    assert requirements.constraints == (
        PythonConstraint("fixture-a", "==1", "direct", editable=True),
    )


def test_trace_entries_are_immutable_snapshots() -> None:
    trace = SearchTrace(2)
    trace.append(Action.GENERATED, Reason.RULE)
    snapshot = trace.entries
    with pytest.raises(FrozenInstanceError):
        snapshot[0].detail = "altered"  # type: ignore[misc]
    trace.append(Action.EXECUTED, Reason.VERIFIED)
    assert len(snapshot) == 1 and len(trace.entries) == 2
