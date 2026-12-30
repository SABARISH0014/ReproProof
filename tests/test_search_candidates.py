from collections.abc import Mapping
from dataclasses import FrozenInstanceError, replace
from typing import Any

import pytest
from test_repair import IMAGE, OBSERVATION, TARGET, FakeDocker

from reproproof import search_profile
from reproproof.contracts import TargetSpec
from reproproof.dependency_graph import DependencyGraph, build_graph
from reproproof.environment import probe_target
from reproproof.failure_targets import (
    FailureEvidence,
    RepairTargets,
    RequestedRequirement,
    TargetStatus,
    repair_targets,
)
from reproproof.python_candidates import CandidateRefused
from reproproof.python_index import (
    INDEX_TIMEOUT,
    Distribution,
    IndexErrorResponse,
    Release,
)
from reproproof.search_candidates import (
    MAX_PACKAGES,
    SHARED_PLACES,
    CandidateBatch,
    UnknownData,
    UnverifiedTarget,
    generate_candidates,
)
from reproproof.search_control import BudgetExceeded, CapacityExceeded, Exhaustion
from reproproof.search_profile import ProfileRefused, apply_facts, target_facts
from reproproof.search_trace import SearchTrace

ALLOWED = ("requirements.txt",)


def release(version: str, tag: str = "py3-none-any") -> Release:
    return Release(version, (Distribution(f"sample-{version}-{tag}.whl"),))


def source(version: str) -> Release:
    return Release(version, (Distribution(f"sample-{version}.tar.gz"),))


class FakeIndex:
    def __init__(
        self, packages: Mapping[str, tuple[Release, ...] | Exception], cost: float = 0
    ) -> None:
        self.packages = packages
        self.cost = cost
        self.clock = 0.0
        self.calls: list[tuple[str, float]] = []

    def now(self) -> float:
        return self.clock

    def releases(
        self, package: str, *, timeout: float = INDEX_TIMEOUT
    ) -> tuple[Release, ...]:
        self.calls.append((package, timeout))
        self.clock += self.cost
        result = self.packages[package]
        if isinstance(result, Exception):
            raise result
        return result


def graph_of(
    manifest: str, metadata: dict[str, list[str]] | None = None
) -> DependencyGraph:
    """Build a graph from the dependencies of each package's selected version."""
    known = metadata or {}
    return build_graph(
        manifest,
        {name: {"1": requires} for name, requires in known.items()},
        selected_versions=dict.fromkeys(known, "1"),
        allowed_edits=ALLOWED,
    )


def rows_of(graph: DependencyGraph, *names: str) -> RepairTargets:
    rows = tuple(row for row in graph.manifest_rows if not names or row.name in names)
    return RepairTargets(TargetStatus.TARGETS_FOUND, rows, "exact", graph.complete)


def generate(
    graph: DependencyGraph,
    index: FakeIndex,
    targets: RepairTargets | None = None,
    **options: object,
) -> CandidateBatch:
    settings: dict[str, object] = {"category": "platform", "timeout": 60, **options}
    return generate_candidates(
        rows_of(graph) if targets is None else targets,
        graph,
        index,
        TARGET,
        now=index.now,
        **settings,  # type: ignore[arg-type]
    )


def pins(batch: CandidateBatch) -> list[str]:
    return [
        edit.package + edit.to_constraint
        for candidate in batch.candidates
        for edit in candidate.state.edits
    ]


def test_evidence_to_candidate_without_dependency_metadata() -> None:
    graph = graph_of("sample-widget==2.0\nother-kit==1.0\n")
    evidence = FailureEvidence(
        "platform",
        (RequestedRequirement("sample-widget", "==2.0"),),
        "high",
        "exact",
        fully_named=True,
    )
    targets = repair_targets(evidence, graph, ALLOWED)
    index = FakeIndex({"sample-widget": (release("2.0"), release("2.1"))})
    batch = generate(graph, index, targets)
    assert index.calls == [("sample-widget", INDEX_TIMEOUT)]
    (candidate,) = batch.candidates
    assert (
        candidate.source == "rule" and candidate.source_rule == "python.nearest-wheel"
    )
    (edit,) = candidate.state.edits
    assert (edit.package, edit.from_constraint, edit.to_constraint) == (
        "sample-widget",
        "==2.0",
        "==2.1",
    )
    assert edit.source_rule == "python.nearest-wheel"
    repaired = candidate.state.to_candidate(
        "sample-widget==2.0\nother-kit==1.0\n", candidate_id="pin-1"
    )
    assert repaired.edits[0].replacement == "sample-widget==2.1\nother-kit==1.0\n"
    with pytest.raises(FrozenInstanceError):
        batch.candidates = ()  # type: ignore[misc]


def test_nearest_release_comes_first_whatever_the_index_order() -> None:
    graph = graph_of("sample-widget==6.1.2")
    available = [release(version) for version in ("6.0.0", "6.1.1", "5.0", "6.1.0")]
    for ordered in (available, available[::-1]):
        batch = generate(graph, FakeIndex({"sample-widget": tuple(ordered)}))
        # State keys sort the other way round.
        assert pins(batch) == [
            "sample-widget==6.1.1",
            "sample-widget==6.1.0",
            "sample-widget==6.0.0",
            "sample-widget==5.0",
        ]
        keys = [candidate.state.key for candidate in batch.candidates]
        assert keys == sorted(keys, reverse=True)


def test_packages_alternate_by_nearness_and_ignore_target_order() -> None:
    graph = graph_of("demo-two==2.0\ndemo-one==1.9")
    index = FakeIndex(
        {
            "demo-one": tuple(map(release, ("1.6", "1.7", "1.8"))),
            "demo-two": tuple(map(release, ("2.1", "2.2"))),
        }
    )
    expected = [
        "demo-one==1.8",
        "demo-two==2.1",
        "demo-one==1.7",
        "demo-two==2.2",
        "demo-one==1.6",
    ]
    targets = rows_of(graph)
    backwards = RepairTargets(
        targets.status, targets.rows[::-1], targets.precision, targets.complete
    )
    assert pins(generate(graph, index, targets)) == expected
    assert pins(generate(graph, index, backwards)) == expected
    # Requests follow the same order, so a time limit cuts off the same ones.
    assert [name for name, _ in index.calls] == ["demo-one", "demo-two"] * 2


def test_known_requirements_are_applied_before_the_limit() -> None:
    graph = graph_of(
        "sample-widget==2.0\ndemo-root==1",
        {"demo-root": ["sample-widget>=2.5,<3"], "sample-widget": []},
    )
    assert graph.complete
    index = FakeIndex(
        {
            "sample-widget": tuple(
                map(release, ("2.1", "2.2", "2.3", "2.4", "2.5", "2.6", "3.0"))
            )
        }
    )
    batch = generate(graph, index, rows_of(graph, "sample-widget"))
    assert pins(batch) == ["sample-widget==2.5", "sample-widget==2.6"]


def test_every_known_requirement_applies_and_the_replaced_pin_does_not() -> None:
    graph = graph_of(
        "sample-widget==2.0\ndemo-one==1\ndemo-two==1",
        {
            "demo-one": ["sample-widget!=2.1"],
            "demo-two": ["sample-widget<2.3"],
            # A package's requirement on itself changes with its version.
            "sample-widget": ["sample-widget==2.0"],
        },
    )
    index = FakeIndex(
        {"sample-widget": tuple(map(release, ("2.1", "2.2", "2.3", "bad")))}
    )
    batch = generate(graph, index, rows_of(graph, "sample-widget"))
    assert pins(batch) == ["sample-widget==2.2"]


def test_incomplete_metadata_checks_known_requirements_and_records_the_rest() -> None:
    manifest = "sample-widget==2.0\ndemo-root==1\nother-kit==1"
    known = {"demo-root": ["sample-widget!=2.1"], "sample-widget": []}
    index = FakeIndex({"sample-widget": (release("2.1"), release("2.2"))})
    partial_trace, complete_trace = SearchTrace(1), SearchTrace(1)
    partial = graph_of(manifest, known)
    batch = generate(
        partial, index, rows_of(partial, "sample-widget"), trace=partial_trace
    )
    assert pins(batch) == ["sample-widget==2.2"]
    assert batch.unknown == (
        UnknownData.OTHER_REQUIREMENTS,
        UnknownData.CANDIDATE_DEPENDENCIES,
        UnknownData.TARGET_ONLY_PACKAGES,
        UnknownData.TARGET_PROFILE,
        UnknownData.TARGET_FILES,
    )
    assert partial_trace.entries[0].detail == (
        "1 candidates, 1 releases excluded, other requirements unknown, "
        "candidate dependencies unknown, target unverified, 0 undecided markers"
    )
    complete = graph_of(manifest, {**known, "other-kit": []})
    batch = generate(
        complete,
        index,
        rows_of(complete, "sample-widget"),
        trace=complete_trace,
        profile=probe_target(FakeDocker(observation=OBSERVATION), IMAGE, TARGET),
    )
    assert pins(batch) == ["sample-widget==2.2"]
    # Even then, the index does not say what the new version depends on, and
    # the graph does not say where its metadata came from.
    assert batch.unknown == (
        UnknownData.CANDIDATE_DEPENDENCIES,
        UnknownData.TARGET_ONLY_PACKAGES,
    )
    assert "target verified" in complete_trace.entries[0].detail
    assert "other requirements complete" in complete_trace.entries[0].detail
    for trace in (partial_trace, complete_trace):
        assert "compatible" not in trace.to_json()
        assert "sample" not in trace.to_json() and "2.2" not in trace.to_json()


@pytest.mark.parametrize(
    "line",
    [
        "sample-widget",
        "sample-widget>=2.0",
        "sample-widget==2.*",
        "sample-widget===2.0",
        "sample-widget==2.0,!=2.1",
        "sample-widget==2.0rc1",
        "sample-widget==2.0 # keep",
        "sample-widget==2.0\nsample-widget==2.0",
    ],
)
def test_only_plain_editable_pins_are_changed(line: str) -> None:
    graph = graph_of(f"{line}\nother-kit==1.0")
    index = FakeIndex({"other-kit": (release("1.1"),)})
    trace = SearchTrace(3)
    assert pins(generate(graph, index, trace=trace)) == ["other-kit==1.1"]
    assert [name for name, _ in index.calls] == ["other-kit"]
    last = trace.entries[-1]
    assert (last.action, last.reason) == ("generated", "rule")
    assert {entry.action for entry in trace.entries[:-1]} == {"skipped"}


@pytest.mark.parametrize(
    "status", [status for status in TargetStatus if status != "targets_found"]
)
def test_other_target_statuses_make_no_request(status: TargetStatus) -> None:
    graph = graph_of("sample-widget==2.0")
    index = FakeIndex({})
    targets = RepairTargets(status, graph.manifest_rows, "exact", False)
    assert generate(graph, index, targets).candidates == ()
    assert index.calls == []


def test_targets_must_belong_to_the_graph() -> None:
    index = FakeIndex({})
    with pytest.raises(ValueError, match="do not belong"):
        generate(
            graph_of("sample-widget==2.0"),
            index,
            rows_of(graph_of("sample-widget==2.1")),
        )
    assert index.calls == []


def test_index_failure_is_not_an_empty_result() -> None:
    graph = graph_of("demo-one==1.0\ndemo-two==2.0")
    index = FakeIndex(
        {
            "demo-one": (release("1.1"),),
            "demo-two": IndexErrorResponse("Package index request failed"),
        }
    )
    # The answer about the other package still counts, but the search must know the gap.
    batch = generate(graph, index)
    assert pins(batch) == ["demo-one==1.1"] and batch.index_failed
    error = IndexErrorResponse("Package index request failed")
    with pytest.raises(IndexErrorResponse, match="request failed"):
        generate(graph, FakeIndex({"demo-one": error, "demo-two": error}))
    assert generate(graph, FakeIndex({"demo-one": (), "demo-two": ()})).candidates == ()


@pytest.mark.parametrize("available", [(), (release("2.0"), source("2.1"))])
def test_empty_result_is_traced_as_skipped(available: tuple[Release, ...]) -> None:
    graph = graph_of("sample-widget==2.0")
    trace = SearchTrace(1)
    batch = generate(graph, FakeIndex({"sample-widget": available}), trace=trace)
    assert batch.candidates == ()
    (entry,) = trace.entries
    assert (entry.action, entry.reason) == ("skipped", "constraint")
    assert entry.detail.startswith("0 candidates, 0 releases excluded")


def test_package_limit_is_checked_before_any_request() -> None:
    names = [f"demo-{number}" for number in range(MAX_PACKAGES + 1)]
    graph = graph_of("\n".join(f"{name}==1.0" for name in names))
    index = FakeIndex(dict.fromkeys(names, (release("1.1"),)))
    with pytest.raises(CapacityExceeded, match="package limit"):
        generate(graph, index)
    assert index.calls == []
    assert len(generate(graph, index, rows_of(graph, *names[1:])).candidates) == 8
    # A line that cannot be changed counts too.
    lines = [f"{names[0]}==1.0", *(f"{name}==1.0rc1" for name in names[1:])]
    index.calls.clear()
    with pytest.raises(CapacityExceeded, match="package limit"):
        generate(graph_of("\n".join(lines)), index)
    assert index.calls == []
    with pytest.raises(ValueError, match="positive integer"):
        generate(graph, index, max_packages=0)


def test_package_limit_can_be_lowered_but_not_raised() -> None:
    names = [f"demo-{number}" for number in range(MAX_PACKAGES + 1)]
    graph = graph_of("\n".join(f"{name}==1.0" for name in names))
    index = FakeIndex(dict.fromkeys(names, (release("1.1"),)))
    with pytest.raises(ValueError, match="cannot exceed 8"):
        generate(graph, index, max_packages=MAX_PACKAGES + 1)
    two = rows_of(graph, *names[:2])
    with pytest.raises(CapacityExceeded, match="package limit"):
        generate(graph, index, two, max_packages=1)
    assert index.calls == []
    assert len(generate(graph, index, two, max_packages=2).candidates) == 2


def test_repeated_target_rows_are_looked_up_once() -> None:
    graph = graph_of("sample-widget==2.0")
    index = FakeIndex(
        {"sample-widget": tuple(release(f"2.{minor}") for minor in range(1, 5))}
    )
    rows = rows_of(graph, "sample-widget")
    repeated = replace(rows, rows=rows.rows * 2)
    assert generate(graph, index, repeated) == generate(graph, index, rows)
    assert len(index.calls) == 2


@pytest.mark.parametrize(("cost", "expired"), [(0.5, False), (1, True), (1.5, True)])
def test_time_limit_covers_the_last_lookup(cost: float, expired: bool) -> None:
    graph = graph_of("sample-widget==2.0")
    index = FakeIndex({"sample-widget": (release("2.1"),)}, cost=cost)
    trace = SearchTrace(1)
    if expired:
        with pytest.raises(BudgetExceeded) as caught:
            generate(graph, index, timeout=1, trace=trace)
        assert caught.value.reason is Exhaustion.TIME
        assert trace.entries == ()
    else:
        assert len(generate(graph, index, timeout=1, trace=trace).candidates) == 1


def test_expired_lookup_is_not_processed(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = graph_of("sample-widget==2.0")
    index = FakeIndex({"sample-widget": (release("2.1"),)}, cost=2)
    selected = []

    def record(releases: Any, *args: Any, **kwargs: Any) -> tuple[str, ...]:
        selected.append(releases)
        return ()

    monkeypatch.setattr("reproproof.search_candidates.select_versions", record)
    with pytest.raises(BudgetExceeded):
        generate(graph, index, timeout=1)
    # Only the target check that comes before any request.
    assert selected == [()]


def test_time_limit_covers_the_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = graph_of("sample-widget==2.0")
    index = FakeIndex({"sample-widget": (release("2.1"),)}, cost=0.5)

    def slow(releases: Any, *args: Any, **kwargs: Any) -> tuple[str, ...]:
        index.clock += 1 if releases else 0
        return ("2.1",)

    monkeypatch.setattr("reproproof.search_candidates.select_versions", slow)
    with pytest.raises(BudgetExceeded):
        generate(graph, index, timeout=1)


def test_the_shared_list_has_eighteen_places() -> None:
    graph = graph_of("sample-widget==2.0")
    index = FakeIndex(
        {"sample-widget": tuple(release(f"2.{minor}") for minor in range(1, 30))}
    )
    assert len(generate(graph, index).candidates) == SHARED_PLACES == 18


def test_time_limit_is_shared_by_all_packages() -> None:
    names = ("demo-1", "demo-2", "demo-3")
    graph = graph_of("\n".join(f"{name}==1.0" for name in names))
    index = FakeIndex(dict.fromkeys(names, (release("1.1"),)), cost=10)
    with pytest.raises(BudgetExceeded) as caught:
        generate(graph, index, timeout=20)
    assert caught.value.reason is Exhaustion.TIME
    assert index.calls == [("demo-1", INDEX_TIMEOUT), ("demo-2", 10)]
    for timeout in (0, -1, float("nan")):
        untouched = FakeIndex({})
        with pytest.raises(BudgetExceeded):
            generate(graph, untouched, timeout=timeout)
        assert untouched.calls == []


def test_unsupported_target_is_refused_before_any_request() -> None:
    graph = graph_of("sample-widget==2.0")
    index = FakeIndex({"sample-widget": (release("2.1"),)})
    with pytest.raises(CandidateRefused):
        generate_candidates(
            rows_of(graph),
            graph,
            index,
            TargetSpec(os="windows", cpu="arm64", runtime="python 3.12", abi="any"),
            category="platform",
            timeout=60,
        )
    assert index.calls == []


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        ("platform", ["2.2", "2.1"]),
        ("build", ["2.2", "2.1"]),
        ("version", ["2.1", "2.2"]),
    ],
)
def test_install_policy_and_wheel_preference(
    category: str, expected: list[str]
) -> None:
    graph = graph_of("sample-widget==2.0")
    index = FakeIndex({"sample-widget": (source("2.1"), release("2.2"))})
    batch = generate(graph, index, category=category, wheel_only=False)
    assert pins(batch) == [f"sample-widget=={version}" for version in expected]
    assert {item.source_rule for item in batch.candidates} == {"python.nearest-release"}
    assert pins(generate(graph, index, category=category)) == ["sample-widget==2.2"]


def test_observed_profile_reaches_the_selector() -> None:
    graph = graph_of("sample-widget==2.0")
    index = FakeIndex(
        {"sample-widget": (release("2.1", "cp312-cp312-manylinux_2_36_aarch64"),)}
    )
    profile = probe_target(FakeDocker(observation=OBSERVATION), IMAGE, TARGET)
    assert pins(generate(graph, index, profile=profile)) == ["sample-widget==2.1"]
    assert generate(graph, index).candidates == ()


def test_candidates_for_an_unprobed_target_cannot_be_executed() -> None:
    graph = graph_of("sample-widget==2.0")
    index = FakeIndex({"sample-widget": (release("2.1"),)})
    batch = generate(graph, index)
    assert pins(batch) == ["sample-widget==2.1"]
    assert not batch.target_verified
    with pytest.raises(UnverifiedTarget):
        batch.for_execution()
    profile = probe_target(FakeDocker(observation=OBSERVATION), IMAGE, TARGET)
    batch = generate(graph, index, profile=profile)
    assert batch.target_verified and batch.for_execution() == batch.candidates != ()


def test_profile_of_another_target_is_refused_before_any_request() -> None:
    index = FakeIndex({"sample-widget": (release("2.1"),)})
    profile = probe_target(FakeDocker(observation=OBSERVATION), IMAGE, TARGET)
    other = TARGET.model_copy(update={"cpu": "s390x"})
    with pytest.raises(ProfileRefused):
        generate(
            graph_of("sample-widget==2.0"),
            index,
            profile=profile.model_copy(update={"requested": other}),
        )
    assert index.calls == []


def test_only_requirements_that_apply_on_the_target_filter_releases() -> None:
    graph = graph_of(
        "sample-widget==2.0\ndemo-root==1",
        {
            "demo-root": [
                'sample-widget!=2.1; sys_platform == "win32"',
                'sample-widget!=2.2; platform_machine == "aarch64"',
                'shim; sys_platform == "win32"',
            ],
            "sample-widget": [],
        },
    )
    index = FakeIndex({"sample-widget": tuple(map(release, ("2.1", "2.2", "2.3")))})
    targets = rows_of(graph, "sample-widget")
    # Without a profile, nothing shows that a requirement does not apply.
    batch = generate(graph, index, targets)
    assert pins(batch) == ["sample-widget==2.3"]
    assert UnknownData.MARKERS in batch.unknown
    assert UnknownData.OTHER_REQUIREMENTS in batch.unknown
    profile = probe_target(FakeDocker(observation=OBSERVATION), IMAGE, TARGET)
    batch = generate(graph, index, targets, profile=profile)
    assert pins(batch) == ["sample-widget==2.1", "sample-widget==2.3"]
    # "shim" has unknown dependencies but is not needed on this target.
    assert batch.unknown == (
        UnknownData.CANDIDATE_DEPENDENCIES,
        UnknownData.TARGET_ONLY_PACKAGES,
    )


def test_unknown_libc_is_reported_when_choosing_files() -> None:
    observation = {**OBSERVATION, "libc": {"name": "", "version": ""}}
    profile = probe_target(FakeDocker(observation=observation), IMAGE, TARGET)
    index = FakeIndex(
        {"sample-widget": (release("2.1", "cp312-cp312-manylinux_2_36_aarch64"),)}
    )
    batch = generate(graph_of("sample-widget==2.0"), index, profile=profile)
    assert batch.candidates == () and batch.target_verified
    assert UnknownData.TARGET_FILES in batch.unknown


def test_applicable_graph_does_not_blame_a_line_for_another_platform() -> None:
    graph = graph_of(
        "sample-widget==2.0\ndemo-root==1",
        {
            "demo-root": ['broken-kit; sys_platform == "win32"'],
            "sample-widget": ["broken-kit"],
            "broken-kit": [],
        },
    )
    evidence = FailureEvidence(
        "platform", (RequestedRequirement("broken-kit", ""),), "high", "exact"
    )
    blamed = repair_targets(evidence, graph, ALLOWED).rows
    assert [row.name for row in blamed] == ["demo-root", "sample-widget"]
    profile = probe_target(FakeDocker(observation=OBSERVATION), IMAGE, TARGET)
    applicable = apply_facts(graph, target_facts(profile, TARGET)).graph
    targets = repair_targets(evidence, applicable, ALLOWED)
    assert [row.name for row in targets.rows] == ["sample-widget"]
    index = FakeIndex({"sample-widget": (release("2.1"),)})
    batch = generate(applicable, index, targets, profile=profile)
    assert pins(batch) == ["sample-widget==2.1"]


def test_time_limit_covers_marker_evaluation(monkeypatch: pytest.MonkeyPatch) -> None:
    requires = [f'kit-{number}; python_version > "3.{number}"' for number in range(10)]
    graph = graph_of("sample-widget==2.0", {"sample-widget": requires})
    index = FakeIndex({"sample-widget": (release("2.1"),)})
    evaluated = []

    def slow(marker: str, *args: Any, **kwargs: Any) -> bool:
        evaluated.append(marker)
        index.clock += 1
        return True

    monkeypatch.setattr(search_profile, "evaluate_marker", slow)
    with pytest.raises(BudgetExceeded) as error:
        generate(graph, index, timeout=2.5)
    assert error.value.reason is Exhaustion.TIME
    assert len(evaluated) == 3 and index.calls == []
