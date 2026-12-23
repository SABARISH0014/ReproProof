import random
import re
import shutil
import subprocess
from dataclasses import FrozenInstanceError
from itertools import repeat
from pathlib import Path
from typing import Any, cast

import pytest

from reproproof.adapters.python import ROW_LIMIT
from reproproof.contracts import RepairCandidate
from reproproof.search_control import (
    Budget,
    BudgetExceeded,
    CapacityExceeded,
    Exhaustion,
    Meter,
    Visited,
)
from reproproof.search_patch import (
    PatchAllowlistError,
    PatchLineEndingError,
    RecordedPatch,
    record_patch,
)
from reproproof.search_state import ConstraintEdit, SearchState
from reproproof.search_structures import (
    Candidate,
    SearchNode,
    SearchResult,
    Termination,
    merge_candidates,
)
from reproproof.search_trace import (
    MAX_DETAIL,
    MAX_DETAIL_INPUT,
    Action,
    Reason,
    Rejection,
    RejectionReason,
    SearchTrace,
    TraceEntry,
)

BUDGET = Budget(20, 20, 4, 60)
ALLOWED = ("requirements.txt",)


def edit(package: str = "demo-a", old: str = "==1", new: str = "==2") -> ConstraintEdit:
    return ConstraintEdit(package, old, new, "preserve-constraint")


def test_path_identity_and_tie_break_are_canonical() -> None:
    visited = Visited(12)
    root = SearchNode((), visited=visited, budget=BUDGET)
    first = SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
    second = SearchNode(
        (edit("demo-b"), edit("demo-a", "==2", "==3")),
        parent=first,
        visited=visited,
        budget=BUDGET,
    )
    third = SearchNode(
        (edit("demo-a", "==3", "==1"),), parent=second, visited=visited, budget=BUDGET
    )
    assert (root.depth, first.depth, second.depth, third.depth) == (0, 1, 2, 3)
    assert root.edit_path() == ()
    assert first.edit_path() == ((edit(),),)
    assert third.edit_path() == (
        (edit(),),
        (edit("demo-a", "==2", "==3"), edit("demo-b")),
        (edit("demo-a", "==3", "==1"),),
    )
    assert third.state.edits == (edit("demo-b"),)
    rng = random.Random(10)
    for _ in range(10):
        proposals = [edit("DEMO_A", "==1", "==3"), edit("demo-b")]
        rng.shuffle(proposals)
        other = SearchNode(
            tuple(proposals), parent=root, visited=Visited(2), budget=BUDGET
        )
        assert other == second and hash(other) == hash(second)
        assert other.node_id == second.node_id
        assert re.fullmatch(r"[0-9a-f]{64}", other.node_id)
        assert third.node_id != other.node_id
        nodes = [root, first, second, third]
        rng.shuffle(nodes)
        assert sorted(nodes, key=lambda node: node.tie_break_key) == [
            root,
            first,
            second,
            third,
        ]
    with pytest.raises(FrozenInstanceError):
        first.parent = third  # type: ignore[misc]


def test_cycle_is_rejected_even_with_a_fresh_visited_set() -> None:
    visited = Visited(5)
    root = SearchNode((), visited=visited, budget=BUDGET)
    first = SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
    with pytest.raises(ValueError, match="cycle"):
        SearchNode(
            (edit(old="==2", new="==1"),),
            parent=first,
            visited=Visited(5),
            budget=BUDGET,
        )


def test_node_id_depends_on_net_edits_across_different_paths() -> None:
    visited = Visited(3)
    root = SearchNode((), visited=visited, budget=BUDGET)
    first = SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
    two_steps = SearchNode(
        (edit("demo-b"),), parent=first, visited=visited, budget=BUDGET
    )
    one_step = SearchNode(
        (edit(), edit("demo-b")), parent=root, visited=Visited(1), budget=BUDGET
    )
    assert two_steps.node_id == one_step.node_id


def test_duplicate_is_rejected_across_siblings() -> None:
    visited = Visited(5)
    root = SearchNode((), visited=visited, budget=BUDGET)
    SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
    with pytest.raises(ValueError, match="already been visited"):
        SearchNode((edit("DEMO_A"),), parent=root, visited=visited, budget=BUDGET)


def test_node_checks_depth_capacity_and_edit_continuity() -> None:
    budget = Budget(3, 3, 1, 10)
    visited = Visited(2)
    root = SearchNode((), visited=visited, budget=budget)
    first = SearchNode((edit(),), parent=root, visited=visited, budget=budget)
    with pytest.raises(BudgetExceeded) as exc:
        SearchNode((edit("demo-b"),), parent=first, visited=Visited(5), budget=budget)
    assert exc.value.reason is Exhaustion.DEPTH
    with pytest.raises(CapacityExceeded, match="Visited"):
        SearchNode((edit("demo-b"),), parent=root, visited=visited, budget=budget)
    with pytest.raises(ValueError, match="parent constraint"):
        SearchNode((edit(new="==3"),), parent=first, visited=Visited(5), budget=BUDGET)
    with pytest.raises(ValueError, match="empty edit step"):
        SearchNode((), parent=root, visited=visited, budget=budget)
    with pytest.raises(ValueError, match="empty edit step"):
        SearchNode((edit(),), visited=Visited(1), budget=budget)
    with pytest.raises(ValueError, match="row limit"):
        SearchNode(tuple(repeat(edit(), ROW_LIMIT + 1)), visited=visited, budget=budget)
    with pytest.raises(ValueError, match="size limit"):
        edit("d" * 10_000)


@pytest.mark.parametrize("status", list(Termination))
def test_results_expose_a_snapshot_from_the_meter(status: Termination) -> None:
    clock = iter((20.0, 22.5, 30.0))
    meter = Meter(BUDGET, lambda: next(clock))
    visited = Visited(2)
    root = SearchNode((), visited=visited, budget=BUDGET)
    winner = (
        SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
        if status is Termination.VERIFIED
        else None
    )
    result = SearchResult(status, meter, winner, 2, 3, 4, 1, "finished")
    assert (result.winner, result.elapsed_seconds, result.reason) == (
        winner,
        2.5,
        "finished",
    )
    assert (result.expanded, result.rejected, result.duplicates, result.validated) == (
        2,
        3,
        4,
        1,
    )
    assert meter.elapsed_seconds == 10.0 and result.elapsed_seconds == 2.5
    assert len({result, result}) == 1
    with pytest.raises(FrozenInstanceError):
        result.reason = "changed"  # type: ignore[misc]


def test_result_rejects_invalid_status_winner_count_and_detail() -> None:
    meter = Meter(BUDGET, lambda: 0.0)
    root = SearchNode((), visited=Visited(1), budget=BUDGET)
    with pytest.raises(ValueError, match="requires a winning node"):
        SearchResult(Termination.VERIFIED, meter)
    with pytest.raises(ValueError, match="Only a verified result"):
        SearchResult(Termination.PARTIAL, meter, root)
    with pytest.raises(TypeError, match="termination status"):
        SearchResult(cast(Any, "other"), meter)
    for count in (-1, True, 1.5):
        with pytest.raises(ValueError, match="nonnegative integers"):
            SearchResult(Termination.NO_REPAIR, meter, validated=cast(Any, count))
    with pytest.raises(ValueError, match="input limit"):
        SearchResult(Termination.CANCELLED, meter, reason="a" * (MAX_DETAIL_INPUT + 1))
    reason = "token=" + "b" * MAX_DETAIL
    result = SearchResult(Termination.CANCELLED, meter, reason=reason)
    assert "bbbb" not in result.reason
    assert (
        len(SearchResult(Termination.CANCELLED, meter, reason="z" * 300).reason)
        == MAX_DETAIL
    )


def test_meter_records_timeout_and_ignores_invalid_clock_readings() -> None:
    clock = iter((10.0, 11.0, 72.0))
    meter = Meter(BUDGET, lambda: next(clock))
    assert meter.elapsed_seconds == 1.0
    assert meter.exhausted() is Exhaustion.TIME
    assert meter.elapsed_seconds == 62.0
    bad_clock = iter((5.0, 8.0, float("inf")))
    meter = Meter(BUDGET, lambda: next(bad_clock))
    assert meter.elapsed_seconds == meter.elapsed_seconds == 3.0


def test_verified_result_rejects_root_and_unvalidated_winner() -> None:
    meter = Meter(BUDGET, lambda: 0.0)
    visited = Visited(2)
    root = SearchNode((), visited=visited, budget=BUDGET)
    winner = SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
    with pytest.raises(ValueError, match="root"):
        SearchResult(Termination.VERIFIED, meter, root, validated=1)
    with pytest.raises(ValueError, match="at least one validation"):
        SearchResult(Termination.VERIFIED, meter, winner, validated=0)


def test_elapsed_seconds_is_float_with_an_integer_clock() -> None:
    clock = iter((10, 12, 13))
    meter = Meter(BUDGET, lambda: next(clock))
    result = SearchResult(Termination.EXHAUSTED, meter)
    assert type(result.elapsed_seconds) is float and result.elapsed_seconds == 2.0
    remaining = meter.elapsed_seconds
    assert type(remaining) is float and remaining == 3.0


def test_merge_counts_duplicates_and_keeps_first_seen_provenance() -> None:
    rule = Candidate(SearchState((edit(),)), "rule", "widen")
    ai = Candidate(SearchState((edit("DEMO_A"),)), "ai", "suggest")
    B = Candidate(SearchState((edit("demo-b"),)), "rule", "tighten")
    proposals = [B, ai, rule, ai]
    merged, duplicates = merge_candidates(proposals, limit=4)
    assert (merged, duplicates) == ((ai, B), 2)
    assert merged[0] is ai
    assert merge_candidates([rule, ai, B], limit=3)[0][0] is rule
    rng = random.Random(10)
    for _ in range(20):
        rng.shuffle(proposals)
        merged, duplicates = merge_candidates(proposals, limit=4)
        assert tuple(item.state.key for item in merged) == (rule.state.key, B.state.key)
        assert merged[0] is next(item for item in proposals if item is not B)
        assert duplicates == 2
    assert merge_candidates([], limit=4) == ((), 0)
    assert Candidate(rule.state, "rule", "widen") == rule
    assert len({rule, ai, B}) == 3
    with pytest.raises(FrozenInstanceError):
        rule.source_rule = "changed"  # type: ignore[misc]


def test_merge_and_candidates_reject_invalid_or_unbounded_input() -> None:
    state = SearchState((edit(),))
    with pytest.raises(ValueError, match="rule or ai"):
        Candidate(state, cast(Any, "other"), "valid")
    for rule in ("Invalid", "a" * 65, "with spaces"):
        with pytest.raises(ValueError, match="rule ID"):
            Candidate(state, "rule", rule)
    with pytest.raises(ValueError, match="requires an edit"):
        Candidate(SearchState(()), "ai", "valid")
    with pytest.raises(CapacityExceeded, match="merge limit"):
        merge_candidates(repeat(Candidate(state, "ai", "valid")), limit=5)
    with pytest.raises(ValueError, match="positive integer"):
        merge_candidates([], limit=0)


def test_merge_requires_ordered_proposals() -> None:
    state = SearchState((edit(),))
    first = Candidate(state, "rule", "first")
    second = Candidate(state, "ai", "second")
    by_proposal = {first: second, second: first}
    for proposals in (
        {first, second},
        frozenset((first, second)),
        by_proposal.keys(),
        by_proposal.values(),
        by_proposal.items(),
    ):
        with pytest.raises(TypeError, match="ordered iterable"):
            merge_candidates(cast(Any, proposals), limit=2)
    assert merge_candidates([second, first], limit=2) == ((second,), 1)
    assert merge_candidates(iter((second, first)), limit=2) == ((second,), 1)


@pytest.mark.parametrize(
    "reason",
    [
        Reason.NOT_ALLOWED,
        Reason.CONSTRAINT,
        Reason.DUPLICATE,
        Reason.DEPTH_LIMIT,
        Reason.BUDGET,
    ],
)
def test_pre_execution_rejection_enters_trace(reason: RejectionReason) -> None:
    rejection = Rejection(reason, "demo rejection")
    trace = SearchTrace(1)
    trace.reject(rejection)
    assert trace.entries == (TraceEntry(Action.REJECTED, reason, "demo rejection"),)
    assert len({rejection, Rejection(reason, "demo rejection")}) == 1
    with pytest.raises(FrozenInstanceError):
        rejection.detail = "changed"  # type: ignore[misc]
    with pytest.raises(CapacityExceeded):
        trace.reject(rejection)


def test_rejection_reason_and_redaction_bounds() -> None:
    for reason in (Reason.RULE, Reason.VERIFIED, Reason.FAILED, "duplicate"):
        with pytest.raises(ValueError, match="pre-execution"):
            Rejection(cast(Any, reason))
    with pytest.raises(ValueError, match="input limit"):
        Rejection(Reason.CONSTRAINT, "x" * (MAX_DETAIL_INPUT + 1))
    # Truncating first drops the @, which would hide the credential from the scanner.
    detail = "https://abc:secret" + "x" * MAX_DETAIL + "@example.invalid/"
    rejection = Rejection(Reason.CONSTRAINT, detail)
    assert "secret" not in rejection.detail
    assert len(Rejection(Reason.CONSTRAINT, "z" * 300).detail) == MAX_DETAIL


def apply_diff(original: bytes, diff: bytes) -> bytes:
    """Independent strict applier for the unified diff format used here."""
    if not diff:
        return original
    source = original.splitlines(keepends=True)
    header, destination, *lines = diff.splitlines(keepends=True)
    assert (header, destination) == (
        b"--- a/requirements.txt\n",
        b"+++ b/requirements.txt\n",
    )
    normalized: list[bytes] = []
    for line in lines:
        if line == b"\\ No newline at end of file\n":
            normalized[-1] = normalized[-1].removesuffix(b"\n")
        else:
            normalized.append(line)
    cursor = 0
    result = []
    for line in normalized:
        if line.startswith(b"@@"):
            match = re.fullmatch(rb"@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@\n", line)
            assert match
            start = int(match[1]) - 1
            assert start >= cursor
            result.extend(source[cursor:start])
            cursor = start
        else:
            prefix = line[:1]
            assert prefix in (b" ", b"-", b"+")
            if prefix in (b" ", b"-"):
                assert source[cursor] == line[1:]
                cursor += 1
            if prefix in (b" ", b"+"):
                result.append(line[1:])
    return b"".join(result + source[cursor:])


def test_patch_round_trips_320_generated_sets_with_fixed_headers_and_order() -> None:
    rng = random.Random(2026)
    for index in range(320):
        visited = Visited(4)
        root = SearchNode((), visited=visited, budget=BUDGET)
        packages = [f"demo-{i:02}" for i in range(rng.randint(3, 25))]
        rng.shuffle(packages)
        choices = rng.sample(packages, rng.randint(2, len(packages)))
        before = {p: f"=={rng.randint(1, 9)}" for p in packages}
        updated = dict(before)
        steps = [edit(p, before[p], f"=={rng.randint(10, 90)}") for p in choices]
        updated.update((step.package, step.to_constraint) for step in steps)
        ending = "\n" if index % 2 else ""
        baseline = "# baseline\n" + "\n".join(p + before[p] for p in packages) + ending
        expected = "# baseline\n" + "\n".join(p + updated[p] for p in packages) + ending
        first = SearchNode(
            tuple(steps[:1]), parent=root, visited=visited, budget=BUDGET
        )
        final = SearchNode(
            tuple(steps[1:]), parent=first, visited=visited, budget=BUDGET
        )
        rng.shuffle(steps)
        alternate = SearchNode(
            tuple(steps), parent=root, visited=Visited(1), budget=BUDGET
        )
        for newline in ("\n", "\r\n"):
            text = baseline.replace("\n", newline)
            original = text.encode()
            patch = record_patch(text, final, allowed_edits=ALLOWED)
            assert (
                patch.updated_text.encode() == expected.replace("\n", newline).encode()
            )
            assert (
                apply_diff(original, patch.diff.encode()) == patch.updated_text.encode()
            )
            assert record_patch(text, alternate, allowed_edits=ALLOWED) == patch
    assert len({patch, RecordedPatch(patch.updated_text, patch.diff)}) == 1
    with pytest.raises(FrozenInstanceError):
        patch.diff = ""  # type: ignore[misc]


def test_patch_is_empty_at_root_and_preserves_a_reverted_line() -> None:
    visited = Visited(4)
    root = SearchNode((), visited=visited, budget=BUDGET)
    first = SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
    final = SearchNode(
        (edit(old="==2", new="==1"), edit("demo-b")),
        parent=first,
        visited=visited,
        budget=BUDGET,
    )
    baseline = "Demo_A ==1\r\ndemo-b==1\r\n"
    assert record_patch(baseline, root, allowed_edits=ALLOWED) == RecordedPatch(
        baseline, ""
    )
    assert record_patch(baseline, final, allowed_edits=ALLOWED).updated_text == (
        "Demo_A ==1\r\ndemo-b==2\r\n"
    )


@pytest.mark.parametrize(
    ("baseline", "reason"),
    [
        ("demo-b==1\rdemo-a==1\n", "Lone CR"),
        ("demo-b==1\r\ndemo-a==1\n", "Mixed LF and CRLF"),
    ],
)
def test_patch_refuses_unsupported_line_endings(baseline: str, reason: str) -> None:
    visited = Visited(2)
    root = SearchNode((), visited=visited, budget=BUDGET)
    node = SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
    with pytest.raises(PatchLineEndingError, match=reason):
        record_patch(baseline, node, allowed_edits=ALLOWED)


def test_crlf_patch_preserves_unedited_bytes_and_checks_exact_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = b"# preserve this  \r\n\r\ndemo-a==1\r\ndemo-b == 3"
    expected = baseline.replace(b"demo-a==1", b"demo-a==2")
    visited = Visited(2)
    root = SearchNode((), visited=visited, budget=BUDGET)
    node = SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
    bridge = SearchState.to_candidate
    checked = []

    def check_text(
        state: SearchState, text: str, *, candidate_id: str
    ) -> RepairCandidate:
        checked.append(text.encode())
        return bridge(state, text, candidate_id=candidate_id)

    monkeypatch.setattr(SearchState, "to_candidate", check_text)
    patch = record_patch(baseline.decode(), node, allowed_edits=ALLOWED)
    assert checked == [baseline]
    assert patch.updated_text.encode() == expected
    assert apply_diff(baseline, patch.diff.encode()) == expected


def test_git_apply_check_accepts_crlf_patch(tmp_path: Path) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is required for git apply --check")
    baseline = b"# LF in the patch headers only\r\ndemo-a==1\r\ndemo-b==3"
    (tmp_path / "requirements.txt").write_bytes(baseline)
    visited = Visited(2)
    root = SearchNode((), visited=visited, budget=BUDGET)
    node = SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
    patch = record_patch(baseline.decode(), node, allowed_edits=ALLOWED)
    result = subprocess.run(
        [git, "apply", "--check", "-"],
        cwd=tmp_path,
        input=patch.diff.encode(),
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert (tmp_path / "requirements.txt").read_bytes() == baseline


def test_patch_refuses_disallowed_destinations_and_invalid_intermediate_edits() -> None:
    visited = Visited(4)
    root = SearchNode((), visited=visited, budget=BUDGET)
    first = SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
    final = SearchNode(
        (edit(old="==2", new="==1"), edit("demo-b")),
        parent=first,
        visited=visited,
        budget=BUDGET,
    )
    for path, allowed in (("requirements.txt", ()), ("other.txt", ("other.txt",))):
        with pytest.raises(ValueError, match="destination"):
            record_patch("demo-a==1\n", first, destination=path, allowed_edits=allowed)
    with pytest.raises(ValueError, match="plain requirement"):
        record_patch(
            "demo-a==1 # unsupported\ndemo-b==1\n", final, allowed_edits=ALLOWED
        )
    with pytest.raises(ValueError, match="baseline line"):
        record_patch("demo-a==8\n", first, allowed_edits=ALLOWED)


def test_patch_requires_a_collection_of_exact_file_paths() -> None:
    visited = Visited(2)
    root = SearchNode((), visited=visited, budget=BUDGET)
    first = SearchNode((edit(),), parent=root, visited=visited, budget=BUDGET)
    for invalid in ("old-requirements.txt.bak", ("requirements.txt", 1)):
        with pytest.raises(PatchAllowlistError, match="allowlist"):
            record_patch("demo-a==1\n", first, allowed_edits=cast(Any, invalid))
    for allowed in (ALLOWED, list(ALLOWED), frozenset(ALLOWED)):
        assert (
            record_patch("demo-a==1\n", first, allowed_edits=allowed).updated_text
            == "demo-a==2\n"
        )
