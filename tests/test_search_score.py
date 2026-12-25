import json
import random
from dataclasses import FrozenInstanceError, replace
from fractions import Fraction
from itertools import permutations
from typing import Any

import pytest
from test_repair import IMAGE, OBSERVATION, TARGET, FakeDocker
from test_search_candidates import FakeIndex, generate, graph_of, pins, release, source

from reproproof import python_candidates, search_candidates
from reproproof.environment import probe_target
from reproproof.python_candidates import _version, select_versions
from reproproof.python_index import Distribution, Release
from reproproof.search_candidates import (
    CandidateBatch,
    UnknownData,
    UnverifiedTarget,
)
from reproproof.search_control import (
    BudgetExceeded,
    CapacityExceeded,
    EmptyQueue,
    Exhaustion,
    PriorityQueue,
    Visited,
)
from reproproof.search_score import (
    DEFAULT_WEIGHTS,
    CandidateQueue,
    Origin,
    Score,
    Weights,
    score_edits,
)
from reproproof.search_state import ConstraintEdit, SearchState
from reproproof.search_structures import Candidate, WheelStatus
from reproproof.search_trace import Action, Reason, SearchTrace

WHEEL, SOURCE, UNKNOWN = WheelStatus.WHEEL, WheelStatus.SOURCE, WheelStatus.UNKNOWN
NO_RISK = replace(DEFAULT_WEIGHTS, risk=Fraction(0))


def edit(old: str, new: str, package: str = "demo-a") -> ConstraintEdit:
    return ConstraintEdit(package, f"=={old}", f"=={new}", "test")


def candidate(
    new: str,
    *wheels: WheelStatus,
    old: str = "2.0",
    package: str = "demo-a",
    origin: tuple[Any, str] = ("rule", "test"),
) -> Candidate:
    state = SearchState((edit(old, new, package),))
    return Candidate(state, *origin, wheels or (WHEEL,))


def batch(*candidates: Candidate) -> CandidateBatch:
    return CandidateBatch(candidates, ())


def cost(
    old: str, new: str, wheel: WheelStatus = WHEEL, weights: Weights = DEFAULT_WEIGHTS
) -> Fraction:
    return score_edits((edit(old, new),), (wheel,), weights).cost


def drain(queue: CandidateQueue) -> list[str]:
    popped = []
    while len(queue):
        popped += [
            item.package + item.to_constraint for item in queue.pop().state.edits
        ]
    return popped


@pytest.mark.parametrize("current", ["2.4.1", "1!2.4.1", "2.4.1.post2", "2", "0.0.9"])
def test_distance_keeps_the_selector_order_for_one_wheel_status(
    current: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(python_candidates, "MAX_CANDIDATES", 10_000)
    rng = random.Random(16)
    versions = {
        rng.choice(("", "", "1!"))
        + ".".join(
            str(rng.choice((0, 1, 2, 3, 4, 9, 10, 2024, 99_999_999)))
            for _ in range(rng.randint(1, 8))
        )
        + rng.choice(("", "", ".post1", ".post3"))
        for _ in range(400)
    }
    ordered = select_versions(
        tuple(map(release, sorted(versions))), current, TARGET, wheel_only=True
    )
    assert len(ordered) > 300
    pin = _version(current)
    assert pin is not None

    def nearness(version: str) -> tuple[int, ...]:
        parsed = _version(version)
        assert parsed is not None and pin is not None
        return tuple(abs(a - b) for a, b in zip(parsed, pin, strict=True))

    for status in WheelStatus:
        costs = [cost(current, version, status, NO_RISK) for version in ordered]
        for position in range(1, len(ordered)):
            tied = nearness(ordered[position]) == nearness(ordered[position - 1])
            assert (costs[position] == costs[position - 1]) is tied
            assert costs[position] >= costs[position - 1]


@pytest.mark.parametrize(
    ("old", "new", "distance"),
    [
        ("2.0", "2.0.0", Fraction(0)),
        ("2.0", "3.0", Fraction(1, 4)),
        ("2.0", "2.1", Fraction(1, 8)),
        ("2.0", "2.0.1", Fraction(1, 16)),
        ("2.0", "1!2.0", Fraction(1, 2)),
        ("2.0", "4.0", Fraction(3, 8)),
    ],
)
def test_distance_values(old: str, new: str, distance: Fraction) -> None:
    # "2.0" and "2.0.0" are the same version but different constraint texts.
    score = score_edits((edit(old, new),), (WHEEL,))
    assert score.distance == distance
    assert score_edits((edit(new, old),), (WHEEL,)).distance == distance


def test_larger_parts_outweigh_any_change_in_smaller_ones() -> None:
    top = 99_999_999
    ladder = [
        "2.0.0.post1",
        f"2.0.{top}",
        "2.1",
        f"2.{top}.{top}",
        "3.0",
        f"{top}.{top}",
        "1!2.0",
        f"{top}!{top}.{top}.post{top}",
    ]
    distances = [score_edits((edit("2.0", new),), (WHEEL,)).distance for new in ladder]
    assert distances == sorted(set(distances))
    assert 0 < distances[0] and distances[-1] < 1


def test_install_cost_puts_every_wheel_before_any_source_build() -> None:
    far_wheel = cost("2.0", "99999999!1.0", WHEEL)
    assert far_wheel < cost("2.0", "2.0.0.post1", SOURCE)
    # Without the install cost the nearer version comes first.
    weights = replace(DEFAULT_WEIGHTS, install=Fraction(0))
    assert cost("2.0", "3.0", WHEEL, weights) > cost("2.0", "2.1", SOURCE, weights)


def test_risk_prefers_a_slightly_further_upgrade_to_a_downgrade() -> None:
    assert cost("2.5", "2.6") < cost("2.5", "2.4")
    assert cost("2.5", "2.4") - cost("2.5", "2.6") == Fraction(1, 10)
    # Risk is worth 1/4 of distance: one major version up can be tried before
    # one patch down, but not when the minor part changes as well.
    assert cost("2.5.1", "2.5.0") < cost("2.5.1", "3.0.0")
    assert cost("2.0.5", "3.0.5") < cost("2.0.5", "2.0.4") < cost("2.0.5", "4.0.5")
    assert cost("2.0.5", "2.0.4", weights=NO_RISK) < cost(
        "2.0.5", "3.0.5", weights=NO_RISK
    )
    # The same version written differently is not a downgrade.
    assert score_edits((edit("2.0.0", "2.0"),), (WHEEL,)).risk == 0


def test_each_part_adds_up_over_the_edits() -> None:
    edits = (
        edit("2.0", "3.0", "demo-a"),
        edit("2.5", "2.4", "demo-b"),
        edit("1.0", "1.0.1", "demo-c"),
        edit("4.0", "3.0", "demo-d"),
    )
    wheels = (WHEEL, SOURCE, UNKNOWN, SOURCE)
    total = score_edits(edits, wheels)
    assert (total.edits, total.install, total.risk) == (4, 3, 2)
    assert total.distance == Fraction(1, 4) * 2 + Fraction(1, 8) + Fraction(1, 16)
    singles = [
        score_edits((item,), (wheel,)).cost
        for item, wheel in zip(edits, wheels, strict=True)
    ]
    assert total.cost == sum(singles)


def test_one_edit_costs_more_than_two_only_across_an_epoch_change() -> None:
    small = (edit("2.0", "2.0.0.post1", "demo-a"), edit("2.0", "2.0.0.post1", "demo-b"))
    two = score_edits(small, (WHEEL, WHEEL)).cost
    assert 2 < two < Fraction(201, 100)
    # The worst single change within an epoch is still cheaper than any two.
    worst = cost("99999999.99999999", "0.0", SOURCE)
    assert Fraction(189, 100) < worst < Fraction(19, 10) < two
    epoch = cost("3!1.0", "1.0", SOURCE)
    assert two < epoch < Fraction(21, 10)


def test_three_wheels_can_cost_less_than_two_source_builds() -> None:
    builds = tuple(edit("2.0", "2.1", name) for name in ("demo-a", "demo-b"))
    wheels = tuple(
        edit("2.0", "2.0.1", name) for name in ("demo-a", "demo-b", "demo-c")
    )
    two = score_edits(builds, (SOURCE,) * 2).cost
    three = score_edits(wheels, (WHEEL,) * 3).cost
    assert (three, two) == (Fraction(123, 40), Fraction(33, 10))


def test_unknown_wheel_costs_a_build_but_stays_unknown() -> None:
    queue = CandidateQueue(3)
    queue.add(
        batch(
            candidate("2.1", UNKNOWN),
            candidate("2.1", SOURCE, package="demo-b"),
            candidate("9.0", WHEEL),
        )
    )
    first, second, third = (queue.pop() for _ in range(3))
    assert first.wheels == (WHEEL,)
    assert (second.wheels, third.wheels) == ((UNKNOWN,), (SOURCE,))
    assert second.score == third.score and second.score.install == 1


def test_generated_candidates_carry_their_wheel_status() -> None:
    graph = graph_of("sample-widget==2.0")
    native = "cp312-cp312-manylinux_2_36_aarch64"
    index = FakeIndex(
        {"sample-widget": (source("2.1"), release("2.2"), release("2.3", native))}
    )
    probed = probe_target(FakeDocker(observation=OBSERVATION), IMAGE, TARGET)

    def statuses(**options: Any) -> dict[str, WheelStatus]:
        result = generate(graph, index, category="version", **options)
        return dict(
            zip(
                pins(result),
                (item.wheels[0] for item in result.candidates),
                strict=True,
            )
        )

    first, second, third = (f"sample-widget==2.{number}" for number in (1, 2, 3))
    assert statuses(profile=probed, wheel_only=False) == {
        first: SOURCE,
        second: WHEEL,
        third: WHEEL,
    }
    assert statuses(profile=probed) == {second: WHEEL, third: WHEEL}
    # Without target facts, neither a match nor a missing match is certain.
    assert statuses(wheel_only=False) == {first: UNKNOWN, second: UNKNOWN}
    assert statuses() == {second: UNKNOWN}


@pytest.mark.parametrize("wheel_only", [False, True])
def test_a_wheel_for_an_unknown_python_patch_is_not_certain(wheel_only: bool) -> None:
    wheel = Distribution("sample-2.1-py3-none-any.whl", requires_python="==3.12.0")
    files = (wheel, Distribution("sample-2.1.tar.gz"))
    index = FakeIndex({"sample-widget": (Release("2.1", files),)})

    def found(*version: object) -> tuple[Candidate, ...]:
        observation = {**OBSERVATION, "version_info": list(version)}
        return generate(
            graph_of("sample-widget==2.0"),
            index,
            wheel_only=wheel_only,
            profile=probe_target(FakeDocker(observation=observation), IMAGE, TARGET),
        ).candidates

    (partial,) = found(3, 12)
    assert partial.wheels == (UNKNOWN,)
    score = score_edits(partial.state.edits, partial.wheels)
    assert (score.install, score.cost) == (1, Fraction(33, 20))
    (exact,) = found(3, 12, 0, "final", 0)
    assert exact.wheels == (WHEEL,)
    other = found(3, 12, 1, "final", 0)
    assert [item.wheels for item in other] == ([] if wheel_only else [(SOURCE,)])


def test_a_prerelease_python_is_compared_as_pip_does() -> None:
    # pip compares only the three numbers, so 3.12.0rc1 satisfies "==3.12.0".
    wheel = Distribution("sample-2.1-py3-none-any.whl", requires_python="==3.12.0")
    files = (wheel, Distribution("sample-2.1.tar.gz"))
    index = FakeIndex({"sample-widget": (Release("2.1", files),)})
    for patch, expected in ((0, WHEEL), (1, SOURCE)):
        observation = {**OBSERVATION, "version_info": [3, 12, patch, "candidate", 1]}
        (found,) = generate(
            graph_of("sample-widget==2.0"),
            index,
            wheel_only=False,
            profile=probe_target(FakeDocker(observation=observation), IMAGE, TARGET),
        ).candidates
        assert found.wheels == (expected,)


@pytest.mark.parametrize("reverse", [False, True])
def test_a_wheel_under_an_equal_version_spelling_counts(reverse: bool) -> None:
    releases = (source("2.1"), release("2.1.0"), release("2.2"), source("2.3"))
    index = FakeIndex({"sample-widget": releases[::-1] if reverse else releases})
    found = generate(
        graph_of("sample-widget==2.0"),
        index,
        category="version",
        wheel_only=False,
        profile=probe_target(FakeDocker(observation=OBSERVATION), IMAGE, TARGET),
    )
    assert dict(
        zip(pins(found), (c.wheels[0] for c in found.candidates), strict=True)
    ) == {
        "sample-widget==2.1": WHEEL,
        "sample-widget==2.2": WHEEL,
        "sample-widget==2.3": SOURCE,
    }
    queue = CandidateQueue(3)
    queue.add(found)
    assert drain(queue)[0] == "sample-widget==2.1"


@pytest.mark.parametrize(("timeout", "expired"), [(1.0, True), (1.3, False)])
def test_time_limit_covers_the_wheel_check(
    timeout: float, expired: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = FakeIndex({"sample-widget": (source("2.1"),)})
    profile = probe_target(FakeDocker(observation=OBSERVATION), IMAGE, TARGET)

    def slow(releases: Any, *args: Any, **kwargs: Any) -> tuple[str, ...]:
        if releases:
            index.clock += 0.6
        return select_versions(releases, *args, **kwargs)

    monkeypatch.setattr(search_candidates, "select_versions", slow)

    def run() -> CandidateBatch:
        return generate(
            graph_of("sample-widget==2.0"),
            index,
            wheel_only=False,
            profile=profile,
            timeout=timeout,
        )

    if expired:
        with pytest.raises(BudgetExceeded) as error:
            run()
        assert error.value.reason is Exhaustion.TIME
    else:
        assert run().candidates[0].wheels == (SOURCE,)


def test_wheel_status_must_match_the_edits() -> None:
    state = SearchState((edit("1", "2"), edit("1", "2", "demo-b")))
    assert Candidate(state, "ai", "test").wheels == (UNKNOWN, UNKNOWN)
    wrong: tuple[Any, ...] = ((WHEEL,), (WHEEL, "wheel"), (WHEEL,) * 3)
    for wheels in wrong:
        with pytest.raises(ValueError, match="one wheel status"):
            Candidate(state, "ai", "test", wheels)
    # A caller could change a list after the candidate was scored.
    changeable: tuple[Any, ...] = ([WHEEL, WHEEL], [])
    for wheels in changeable:
        with pytest.raises(ValueError, match="one wheel status"):
            Candidate(state, "ai", "test", wheels)
    with pytest.raises(ValueError, match="one wheel status"):
        score_edits(state.edits, (WHEEL,))


def test_duplicates_keep_every_origin_without_changing_the_cost() -> None:
    proposals = [
        candidate("2.1", origin=("rule", "nearest")),
        candidate("2.1", origin=("ai", "suggest")),
        candidate("2.1", origin=("rule", "another")),
        candidate("2.1", origin=("ai", "suggest")),
    ]
    alone = CandidateQueue(1)
    alone.add(batch(proposals[0]))
    expected = alone.pop().score
    for order in permutations(proposals):
        for split in (0, 2):
            queue = CandidateQueue(1)
            added = queue.add(batch(*order[:split])) + queue.add(batch(*order[split:]))
            assert (added, len(queue), queue.duplicates) == (1, 1, 3)
            item = queue.pop()
            assert item.origins == (
                Origin("ai", "suggest"),
                Origin("rule", "another"),
                Origin("rule", "nearest"),
            )
            assert item.score == expected


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ((UNKNOWN, WHEEL), WHEEL),
        ((UNKNOWN, SOURCE), SOURCE),
        ((WHEEL, SOURCE), SOURCE),
        ((WHEEL, SOURCE, UNKNOWN, WHEEL), SOURCE),
    ],
)
def test_duplicates_settle_the_wheel_status_in_any_order(
    statuses: tuple[WheelStatus, ...], expected: WheelStatus
) -> None:
    for order in permutations(statuses):
        for separate in (False, True):
            queue = CandidateQueue(2)
            proposals = [candidate("2.1", status) for status in order]
            other = candidate("2.2", WHEEL, package="demo-b")
            for part in (
                [batch(item) for item in (*proposals, other)]
                if separate
                else [batch(other, *proposals)]
            ):
                queue.add(part)
            listed = queue.ordered()
            popped = (queue.pop(), queue.pop())
            assert listed == popped
            (found,) = (
                item for item in popped if item.state.edits[0].package == "demo-a"
            )
            assert found.wheels == (expected,)
            # The waiting candidate moves when its status becomes known.
            assert (popped[0] is found) is (expected is WHEEL)


def test_duplicates_settle_each_edit_separately() -> None:
    state = SearchState((edit("2.0", "2.1"), edit("2.0", "2.1", "demo-b")))
    proposals = [
        Candidate(state, "rule", "test", (UNKNOWN, SOURCE)),
        Candidate(state, "ai", "test", (WHEEL, UNKNOWN)),
    ]
    for order in permutations(proposals):
        queue = CandidateQueue(1)
        queue.add(batch(*order))
        found = queue.pop()
        assert found.wheels == (WHEEL, SOURCE)
        assert found.score.cost == Fraction(27, 10)


def test_a_full_trace_leaves_a_waiting_candidate_unchanged() -> None:
    trace = SearchTrace(1)
    queue = CandidateQueue(2, trace=trace)
    queue.add(batch(candidate("2.1", UNKNOWN)))
    before = queue.ordered()
    trace.append(Action.SKIPPED, Reason.DUPLICATE, "fills the trace")
    with pytest.raises(CapacityExceeded):
        queue.add(batch(candidate("2.1", WHEEL, origin=("ai", "late"))))
    assert queue.ordered() == before and queue.duplicates == 0
    assert queue.pop() == before[0]


def test_duplicates_must_agree_on_the_current_pin() -> None:
    first, second = candidate("2.1"), candidate("2.1", old="9.0", origin=("ai", "x"))
    assert first.state.key == second.state.key
    for order in permutations((first, second)):
        queue = CandidateQueue(3)
        with pytest.raises(ValueError, match="disagree on the current pin"):
            queue.add(batch(candidate("2.2"), *order))
        assert len(queue) == queue.duplicates == 0
        queue.add(batch(order[0]))
        before = queue.ordered()
        with pytest.raises(ValueError, match="disagree on the current pin"):
            queue.add(batch(candidate("2.2"), order[1]))
        assert queue.ordered() == before and queue.duplicates == 0


def test_duplicates_store_the_same_edit_in_any_order() -> None:
    proposals = [
        Candidate(
            SearchState((ConstraintEdit("demo-a", "==2.0", "==2.1", rule),)),
            "rule",
            rule,
            (WHEEL,),
        )
        for rule in ("b-rule", "a-rule", "c-rule")
    ]
    for order in permutations(proposals):
        queue = CandidateQueue(1)
        queue.add(batch(*order))
        assert queue.pop().state.edits[0].source_rule == "a-rule"


def test_order_is_exact_and_ignores_arrival() -> None:
    # Binary floats give 0.1 + 0.2 != 0.3, so these would not tie.
    weights = Weights(Fraction(1, 10), Fraction(1, 5), Fraction(0), Fraction(3, 10))
    proposals = [
        candidate("2.1", SOURCE, package="demo-c"),
        candidate("2.10", SOURCE, package="demo-a"),
        candidate("2.9", SOURCE, package="demo-a"),
        candidate("2.1", WHEEL, package="demo-z"),
        candidate("1.0", WHEEL, package="demo-b"),
    ]
    expected = [
        "demo-z==2.1",
        # Equal costs follow the text of the state key, so "==2.10" is first.
        "demo-a==2.10",
        "demo-a==2.9",
        "demo-c==2.1",
        "demo-b==1.0",
    ]
    for order in permutations(proposals):
        together, apart = (CandidateQueue(5, weights=weights) for _ in range(2))
        together.add(batch(*order))
        for item in order:
            apart.add(batch(item))
        listed = [item.state.key[0] for item in apart.ordered()]
        assert [package + text for package, text in listed] == expected
        assert drain(together) == drain(apart) == expected


def test_costs_stay_exact_for_extreme_versions_and_weights() -> None:
    weights = Weights(Fraction(1, 7), Fraction(2, 3), Fraction(5, 11), Fraction(1, 13))
    top = 99_999_999
    old = f"{top}!" + ".".join([str(top)] * 8) + f".post{top}"
    near = f"{top}!" + ".".join([str(top)] * 8) + f".post{top - 1}"
    nearer_tie = f"{top}!" + ".".join([str(top)] * 7) + f".{top - 1}.post{top}"
    queue = CandidateQueue(3, weights=weights)
    queue.add(
        batch(
            candidate("0", old=old),
            candidate(nearer_tie, old=old),
            candidate(near, old=old),
        )
    )
    assert drain(queue) == [f"demo-a=={version}" for version in (near, nearer_tie, "0")]


def test_costs_too_close_for_floats_are_still_ordered() -> None:
    near, far = "99999999.9", "99999999.10"
    assert cost("2.0", near) < cost("2.0", far)
    assert float(cost("2.0", near)) == float(cost("2.0", far))
    queue = CandidateQueue(2)
    queue.add(batch(candidate(far), candidate(near)))
    # A tie would put "==99999999.10" first.
    assert drain(queue) == [f"demo-a=={near}", f"demo-a=={far}"]


def test_scores_record_exact_parts_and_weights() -> None:
    queue = CandidateQueue(1)
    queue.add(batch(candidate("1.0", UNKNOWN)))
    score = queue.pop().score
    assert json.loads(json.dumps(score.record())) == {
        "cost": "9/5",
        "edits": 1,
        "install": 1,
        "distance": "1/4",
        "risk": 1,
        "weights": {"edits": "1", "install": "3/5", "distance": "2/5", "risk": "1/10"},
    }
    other = CandidateQueue(1, weights=NO_RISK)
    other.add(batch(candidate("1.0", UNKNOWN)))
    changed = other.pop().score
    assert changed != score and changed.weights == NO_RISK
    assert changed.record()["weights"] != score.record()["weights"]
    with pytest.raises(FrozenInstanceError):
        score.edits = 2  # type: ignore[misc]


@pytest.mark.parametrize("value", [0.4, 1, "1", Fraction(-1, 10), float("nan"), True])
def test_weights_must_be_exact_and_nonnegative(value: Any) -> None:
    for name in ("edits", "install", "distance", "risk"):
        with pytest.raises(ValueError, match="Fraction weights"):
            replace(DEFAULT_WEIGHTS, **{name: value})


def test_accepted_weights_can_always_be_recorded() -> None:
    for name in ("edits", "install", "distance", "risk"):
        for value in (Fraction(10**6 + 1), Fraction(1, 10**6 + 1), Fraction(10**4300)):
            with pytest.raises(ValueError, match="Fraction weights"):
                replace(DEFAULT_WEIGHTS, **{name: value})
    # The largest accepted terms, on a state with as many edits as allowed.
    weights = Weights(*(Fraction(10**6 - number, 10**6 - 7) for number in range(4)))
    top = "99999999!" + ".".join(["99999999"] * 8)
    edits = tuple(
        edit("0", f"{top}.post{number}", f"p{number}") for number in range(4096)
    )
    score = score_edits(SearchState(edits).edits, (SOURCE,) * 4096, weights)
    assert Fraction(str(score.record()["cost"])) == score.cost


@pytest.mark.parametrize("constraint", ["", ">=2", "==2.*", "==2.0rc1", "==2,!=3"])
def test_only_plain_stable_pins_are_scored(constraint: str) -> None:
    change = ConstraintEdit("demo-a", "==1", constraint, "test")
    bad = Candidate(SearchState((change,)), "ai", "test")
    queue = CandidateQueue(3)
    queue.add(batch(candidate("2.1")))
    with pytest.raises(ValueError, match="plain stable pins"):
        queue.add(batch(candidate("2.2"), candidate("2.1", UNKNOWN), bad))
    assert drain(queue) == ["demo-a==2.1"] and queue.duplicates == 0


def test_a_batch_that_does_not_fit_changes_nothing() -> None:
    queue = CandidateQueue(2)
    queue.add(batch(candidate("2.1", UNKNOWN)))
    before = queue.ordered()
    with pytest.raises(CapacityExceeded, match="queue limit"):
        queue.add(batch(candidate("2.1", WHEEL), candidate("2.2"), candidate("2.3")))
    assert queue.ordered() == before and queue.duplicates == 0
    # Duplicates need no room.
    assert queue.add(batch(candidate("2.2"), candidate("2.1"), candidate("2.2"))) == 1
    # Popping does not free room, so the total number of states is bounded.
    assert drain(queue) == ["demo-a==2.1", "demo-a==2.2"]
    with pytest.raises(CapacityExceeded, match="queue limit"):
        queue.add(batch(candidate("2.3")))
    assert (len(queue), queue.ordered(), queue.first_positions()) == (0, (), {})
    with pytest.raises(EmptyQueue):
        queue.pop()


def test_a_popped_state_is_not_queued_again() -> None:
    trace = SearchTrace(1)
    queue = CandidateQueue(2, trace=trace)
    queue.add(batch(candidate("2.1")))
    popped = queue.pop()
    assert queue.add(batch(candidate("2.1", origin=("ai", "late")))) == 0
    assert (len(queue), queue.duplicates) == (0, 1)
    assert popped.origins == (Origin("rule", "test"),)
    (entry,) = trace.entries
    assert (entry.action, entry.reason) == ("skipped", "duplicate")
    assert entry.detail == "1 duplicate candidates"
    # A trace without room stops the call before anything is queued.
    with pytest.raises(CapacityExceeded):
        queue.add(batch(candidate("2.2"), candidate("2.1")))
    assert (len(queue), queue.duplicates) == (0, 1)


def test_unverified_targets_are_not_queued() -> None:
    queue = CandidateQueue(1)
    unverified = CandidateBatch((candidate("2.1"),), (UnknownData.TARGET_PROFILE,))
    with pytest.raises(UnverifiedTarget):
        queue.add(unverified)
    assert len(queue) == 0


def test_first_positions_show_when_each_package_is_reached() -> None:
    graph = graph_of("sample-widget==2.0\nother-kit==1.0")
    near = tuple(map(release, ("2.0.1", "2.0.2", "2.0.3")))
    index = FakeIndex({"sample-widget": near, "other-kit": (release("3.0"),)})
    profile = probe_target(FakeDocker(observation=OBSERVATION), IMAGE, TARGET)
    found = generate(graph, index, profile=profile)
    # The batch alternates between packages. Pure cost order does not.
    assert pins(found)[:2] == ["other-kit==3.0", "sample-widget==2.0.1"]
    queue = CandidateQueue(4)
    assert queue.add(found) == 4
    assert queue.first_positions() == {"sample-widget": 1, "other-kit": 4}
    queue.pop()
    assert queue.first_positions() == {"sample-widget": 1, "other-kit": 3}
    assert drain(queue)[-1] == "other-kit==3.0"
    assert queue.first_positions() == {}


def test_first_positions_cover_every_edit_of_a_state() -> None:
    both = SearchState((edit("2.0", "2.1"), edit("2.0", "2.1", "demo-b")))
    queue = CandidateQueue(1)
    queue.add(batch(Candidate(both, "rule", "test")))
    assert queue.first_positions() == {"demo-a": 1, "demo-b": 1}


def test_a_refused_rescore_keeps_the_order_and_popped_states() -> None:
    states = [candidate(f"2.{number}").state for number in range(1, 5)]
    scores: dict[Any, float] = {s.key: n for n, s in enumerate(states)}
    now: dict[Any, float] = {}
    for bad in states:
        queue = PriorityQueue(4, Visited(4), lambda state: now[state.key])
        now.update(scores)
        for state in states:
            queue.push(state)
        # The other scores change too, so a half-finished rescore would show.
        now.update({key: -value for key, value in scores.items()})
        now[bad.key] = float("nan")
        with pytest.raises(ValueError, match="finite"):
            queue.rescore()
        assert [queue.pop() for _ in states] == states


def test_rescore_does_not_forget_popped_states() -> None:
    first, second = (candidate(new).state for new in ("2.1", "2.2"))
    queue = PriorityQueue(2, Visited(2), lambda state: 1)
    queue.push(first)
    queue.push(second)
    assert queue.pop() == first
    queue.rescore()
    assert queue.push(first) is False and len(queue) == 1


def test_rescore_reorders_waiting_states_or_changes_nothing() -> None:
    first, second = (candidate(new).state for new in ("2.1", "2.2"))
    scores: dict[Any, float] = {first.key: 1, second.key: 2}
    queue = PriorityQueue(2, Visited(2), lambda state: scores[state.key])
    queue.push(first)
    queue.push(second)
    scores[first.key] = float("nan")
    with pytest.raises(ValueError, match="finite"):
        queue.rescore()
    scores[first.key] = 3
    queue.rescore()
    assert [queue.pop(), queue.pop()] == [second, first]


def test_score_is_built_from_the_weights_it_holds() -> None:
    weights = Weights(Fraction(2), Fraction(3), Fraction(5), Fraction(7))
    score = Score(
        edits=1, install=10, distance=Fraction(100), risk=1000, weights=weights
    )
    assert score.cost == 2 + 30 + 500 + 7000
