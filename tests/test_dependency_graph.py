import json
import random
from dataclasses import FrozenInstanceError
from itertools import pairwise
from typing import Any

import pytest

from reproproof.adapters.python import REQUIREMENT_LIMIT
from reproproof.dependency_graph import (
    AttributionStatus,
    Edge,
    GraphErrorReason,
    GraphInputError,
    GraphLimits,
    Node,
    build_graph,
    record_attribution,
)
from reproproof.search_control import BudgetExceeded, CapacityExceeded, Exhaustion
from reproproof.search_trace import MAX_DETAIL, Action, Reason, SearchTrace

ALLOWED = ("requirements.txt",)


def test_names_extras_and_markers_are_canonical_or_inert() -> None:
    graph = build_graph(
        'Demo_Root==1\nDemo.Pkg[Alt_Mode]>=2; python_version < "3"\n',
        {
            "demo-root": {
                "1": [
                    'Demo_Pkg[Fast_Mode,fast-mode]>=2; python_version < "3"',
                    'demo-pkg[fast-mode]>=2; python_version < "3"',
                ]
            },
            "Demo_Pkg": {"2": []},
        },
        selected_versions={"demo.root": "1", "Demo-Pkg": "2"},
        allowed_edits=ALLOWED,
    )
    assert tuple(graph) == (Node("demo-pkg", True, True), Node("demo-root", True, True))
    assert graph.edges == (
        Edge("demo-root", "demo-pkg", ">=2", 'python_version < "3"', ("fast-mode",)),
    )
    assert graph.manifest_rows[0].marker == 'python_version < "3"'
    assert graph.manifest_rows[0].extras == ("alt-mode",)
    assert graph.editable_roots("Demo.Pkg") == ("demo-root",)


@pytest.mark.parametrize(
    "text",
    [
        "sample-child @ https://example.invalid/pkg.whl",
        "sample-child @ git+https://example.invalid/repo",
        "git+https://example.invalid/repo",
        "sample-child @ file:///tmp/fixture.whl",
        "../fixture",
        "sample-child>=1,",
    ],
)
def test_unsupported_requirements_are_refused_with_typed_reason(text: str) -> None:
    with pytest.raises(GraphInputError) as error:
        build_graph(
            "sample-root\n",
            {"sample-root": {"1": [text]}},
            selected_versions={"sample-root": "1"},
        )
    assert error.value.reason is GraphErrorReason.INVALID_REQUIREMENT
    assert str(error.value) == "invalid_requirement"


def test_metadata_versions_are_explicit_and_unknown_is_distinct_from_leaf() -> None:
    metadata = {
        "sample-a": {"1": ["sample-c"], "2": []},
        "sample-b": {"1": ["unused-fixture"]},
    }
    graph = build_graph(
        "sample-a\nsample-b\n",
        metadata,
        selected_versions={"sample-a": "1", "sample-b": "2"},
        allowed_edits=ALLOWED,
    )
    assert graph.nodes == (
        Node("sample-a", True, True),
        Node("sample-b", True, False),
        Node("sample-c", False, False),
    )
    assert graph.editable_roots("sample-c") == ("sample-a",)
    assert graph.editable_roots("sample-b") == ("sample-b",)
    assert graph.ancestors("unused-fixture") == ()
    assert graph.attribute("unused-fixture").status is AttributionStatus.UNKNOWN_PACKAGE
    leaf = build_graph("sample-a\n", metadata, selected_versions={"sample-a": "2"})
    assert leaf.nodes == (Node("sample-a", True, True),) and leaf.edges == ()
    unselected = build_graph("sample-b\n", metadata)
    assert unselected.nodes == (Node("sample-b", True, False),)
    with pytest.raises(GraphInputError) as error:
        build_graph("sample-a\n", {"demo_a": {}, "demo-a": {}})
    assert error.value.reason is GraphErrorReason.AMBIGUOUS_METADATA
    with pytest.raises(GraphInputError, match="invalid_requirement"):
        build_graph(
            "sample-a\n",
            {"sample-a": {"1": "abc"}},
            selected_versions={"sample-a": "1"},
        )


def test_diamond_tie_break_self_dependency_and_cycle() -> None:
    metadata = {
        "sample-root": {"1": ["sample-right", "sample-left", "sample-root"]},
        "sample-right": {"1": ["sample-leaf"]},
        "sample-left": {"1": ["sample-leaf", "sample-leaf"]},
        "sample-leaf": {"1": ["sample-root"]},
    }
    # Also test the ordering without inspecting the order produced by Python sets.
    graph = build_graph(
        "sample-root\n",
        metadata,
        selected_versions=dict.fromkeys(metadata, "1"),
        allowed_edits=ALLOWED,
    )
    assert len(graph.nodes) == 4
    assert len(graph.edges) == 6
    assert graph.shortest_path("sample-root", "sample-leaf") == (
        "sample-root",
        "sample-left",
        "sample-leaf",
    )
    assert graph.shortest_path("sample-leaf", "sample-right") == (
        "sample-leaf",
        "sample-root",
        "sample-right",
    )
    assert graph.shortest_path("sample-root", "sample-root") == ("sample-root",)
    assert graph.shortest_path("sample-root", "missing-fixture") is None
    assert graph.ancestors("sample-root") == ("sample-root",)
    assert graph.editable_roots("sample-leaf") == ("sample-root",)


def test_deep_chain_is_iterative_and_depth_is_inclusive() -> None:
    names = [f"demo-{i:04}" for i in range(3002)]
    metadata = {parent: {"1": [child]} for parent, child in pairwise(names)}
    selected = dict.fromkeys(metadata, "1")
    graph = build_graph(
        "demo-0000\n",
        metadata,
        selected_versions=selected,
        limits=GraphLimits(max_depth=3001),
    )
    assert graph.shortest_path(names[0], names[-1]) == tuple(names)
    assert graph.ancestors(names[-1]) == (names[0],)
    assert graph.shortest_path(names[-1], names[0]) is None
    with pytest.raises(BudgetExceeded) as error:
        build_graph(
            "demo-0000\n",
            metadata,
            selected_versions=selected,
            limits=GraphLimits(max_depth=3000),
        )
    assert error.value.reason is Exhaustion.DEPTH


def test_generated_graphs_serialize_in_canonical_order() -> None:
    rng = random.Random(291)
    for _ in range(320):
        names = [f"demo-{n:02}" for n in range(rng.randint(2, 15))]
        roots = rng.sample(names, rng.randint(1, len(names)))
        requirements = {name: rng.choices(names, k=rng.randint(0, 5)) for name in names}
        original = build_graph(
            "\n".join(f"{name}==1" for name in roots),
            {name: {"1": requirements[name], "2": []} for name in names},
            selected_versions=dict.fromkeys(names, "1"),
            allowed_edits=ALLOWED,
        )
        rng.shuffle(roots)
        rng.shuffle(names)
        for children in requirements.values():
            rng.shuffle(children)
        shuffled = build_graph(
            "\n".join(f"{name}==1" for name in roots),
            {name.upper(): {"2": [], "1": requirements[name]} for name in names},
            selected_versions=dict.fromkeys(names, "1"),
            allowed_edits=ALLOWED,
        )
        assert tuple(original) == tuple(shuffled)
        assert tuple(node.name for node in original) == tuple(
            sorted(node.name for node in original)
        )
        assert original.edges == shuffled.edges
        assert original.to_json() == shuffled.to_json()
        for package in names:
            assert original.editable_roots(package) == shuffled.editable_roots(package)


def test_attribution_only_returns_allowlisted_unambiguous_plain_rows() -> None:
    manifest = (
        "sample-zeta==1\nsample-alpha==1\nsample-locked[extra]==1\n"
        "sample-repeat==1\nsample_repeat==1\n"
    )
    metadata = {
        "sample-zeta": {"1": ["sample-shared"]},
        "sample-alpha": {"1": ["sample-shared", "sample-single"]},
        "sample-locked": {"1": ["sample-shared", "sample-blocked"]},
    }
    graph = build_graph(
        manifest,
        metadata,
        selected_versions=dict.fromkeys(metadata, "1"),
        allowed_edits=ALLOWED,
    )
    assert graph.ancestors("sample-shared") == (
        "sample-alpha",
        "sample-locked",
        "sample-zeta",
    )
    assert graph.editable_roots("sample-alpha") == ("sample-alpha",)
    assert graph.editable_roots("sample-single") == ("sample-alpha",)
    assert graph.editable_roots("sample-repeat") == ()
    assert graph.editable_roots("sample-shared") == ("sample-alpha", "sample-zeta")
    assert graph.ancestors("sample-blocked") == ("sample-locked",)
    assert graph.attribute("sample-blocked").status is AttributionStatus.NOT_EDITABLE
    assert [
        row.source.line_number for row in graph.attribute("sample-shared").rows
    ] == [2, 1]
    for path, allowed in (("requirements.txt", ()), ("dev.txt", ("dev.txt",))):
        blocked = build_graph(manifest, {}, manifest_path=path, allowed_edits=allowed)
        assert (
            blocked.attribute("sample-alpha").status is AttributionStatus.NOT_EDITABLE
        )


def test_constraints_include_each_parent_and_direct_row() -> None:
    graph = build_graph(
        "sample-a\nsample-b\nsample-child==3\nsample-free\nsample-pre>=2rc1\n",
        {
            "sample-a": {"1": ["sample-child>=2"]},
            "sample-b": {"1": ['sample-child<3; python_version < "3"']},
        },
        selected_versions={"sample-a": "1", "sample-b": "1"},
    )
    assert graph.which_constraints("sample-child").constraints == (
        (None, "==3"),
        ("sample-a", ">=2"),
        ("sample-b", "<3"),
    )
    assert graph.which_constraints("sample-free").constraints == ((None, ""),)
    assert graph.which_constraints("missing-fixture").constraints == ()
    assert not graph.satisfies("sample-child", "3")
    assert not graph.satisfies("sample-child", "2.9")
    assert graph.satisfies("sample-free", "2")
    assert not graph.satisfies("sample-free", "2rc2")
    assert not graph.satisfies("missing-fixture", "2rc2")
    assert graph.satisfies("sample-free", "2rc2", prereleases=True)
    assert not graph.satisfies("sample-pre", "2rc2")
    assert graph.satisfies("sample-pre", "2rc2", prereleases=True)
    with pytest.raises(GraphInputError) as error:
        Edge("sample-a", "sample-b", "potato")
    assert error.value.reason is GraphErrorReason.INVALID_SPECIFIER


def test_limits_bound_raw_fanout_nodes_names_and_edge_text() -> None:
    with pytest.raises(CapacityExceeded, match="edge limit"):
        build_graph(
            "sample-root\n",
            {"sample-root": {"1": ["sample-child"] * 5000}},
            selected_versions={"sample-root": "1"},
        )
    with pytest.raises(CapacityExceeded, match="node limit"):
        build_graph(
            "sample-root\n",
            {"sample-root": {"1": ["sample-a", "sample-b"]}},
            selected_versions={"sample-root": "1"},
            limits=GraphLimits(max_nodes=2),
        )
    with pytest.raises(CapacityExceeded, match="name limit"):
        build_graph("sample-root\n", {}, limits=GraphLimits(max_name_length=5))
    with pytest.raises(CapacityExceeded, match="requirement limit"):
        Edge("sample-a", "sample-b", "", "a" * (REQUIREMENT_LIMIT + 1))
    with pytest.raises(GraphInputError) as error:
        Node("a/b", False, False)
    assert error.value.reason is GraphErrorReason.INVALID_NAME
    with pytest.raises(ValueError):
        GraphLimits(max_edges=0)


def test_graph_is_immutable_hashable_and_detached_from_metadata() -> None:
    requirements = ["sample-b>=1"]
    metadata = {"sample-a": {"1": requirements}}
    graph = build_graph("sample-a\n", metadata, selected_versions={"sample-a": "1"})
    twin = build_graph("sample-a\n", metadata, selected_versions={"sample-a": "1"})
    serialized = graph.to_json()
    requirements.clear()
    assert graph == twin and len({graph, twin}) == 1
    assert graph.to_json() == serialized
    assert json.loads(serialized)["edges"][0]["specifier"] == ">=1"
    with pytest.raises(FrozenInstanceError):
        graph.edges = ()  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        graph.nodes[0].direct = False  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        graph.edges[0].specifier = ""  # type: ignore[misc]


def test_attribution_trace_bounds_details_without_leaking_raw_metadata() -> None:
    # Build credential-like test data without putting a complete signature in source.
    name = "ghp_" + "n" * 25
    specifier_value = "xoxb-" + "s" * 30
    roots = [f"demo-{index:03}" for index in range(300)]
    graph = build_graph(
        "\n".join(roots),
        {root: {"1": [f"{name}==={specifier_value}"]} for root in roots},
        selected_versions=dict.fromkeys(roots, "1"),
        allowed_edits=ALLOWED,
    )
    attribution = graph.attribute(name)
    assert len(attribution.rows) == len(roots)
    trace = SearchTrace(2)
    record_attribution(trace, attribution)
    record_attribution(trace, graph.attribute("absent-fixture"))
    assert [entry.action for entry in trace.entries] == [
        Action.SELECTED,
        Action.SKIPPED,
    ]
    assert [entry.reason for entry in trace.entries] == [
        Reason.CONSTRAINT,
        Reason.NOT_ALLOWED,
    ]
    assert (
        trace.entries[0].detail
        == "dependency attribution editable, 300 rows, complete=false"
    )
    assert all(len(entry.detail) <= MAX_DETAIL for entry in trace.entries)
    assert "n" * 25 not in trace.to_json()
    assert "s" * 30 not in trace.to_json()
    with pytest.raises(CapacityExceeded, match="trace limit"):
        record_attribution(trace, attribution)


@pytest.mark.parametrize("complete", [False, True])
def test_attribution_and_constraints_report_graph_completeness(complete: bool) -> None:
    metadata: dict[str, dict[str, list[str]]] = {"a": {"1": ["c>=2"]}, "c": {"1": []}}
    selected = {"a": "1", "c": "1"}
    if complete:
        metadata["b"] = {"1": []}
        selected["b"] = "1"
    graph = build_graph(
        "a\nb\n", metadata, selected_versions=selected, allowed_edits=ALLOWED
    )
    assert graph.nodes == (
        Node("a", True, True),
        Node("b", True, complete),
        Node("c", False, True),
    )
    attribution = graph.attribute("c")
    assert attribution.status is AttributionStatus.EDITABLE
    assert graph.editable_roots("c") == ("a",)
    assert attribution.complete is complete
    assert graph.attribute("d").complete is complete
    constraints = graph.which_constraints("c")
    assert constraints.constraints == (("a", ">=2"),)
    assert constraints.complete is complete
    assert graph.satisfies("c", "2")
    trace = SearchTrace(1)
    record_attribution(trace, attribution)
    assert trace.entries[0].detail == (
        f"dependency attribution editable, 1 rows, complete={str(complete).lower()}"
    )


def test_unselected_leaf_keeps_attribution_incomplete() -> None:
    graph = build_graph(
        "a\nb\n",
        {"a": {"1": ["c"]}},
        selected_versions={"a": "1"},
        allowed_edits=ALLOWED,
    )
    assert graph.editable_roots("c") == ("a",)
    assert not graph.attribute("c").complete
    assert not graph.which_constraints("c").complete
    assert graph.nodes[-1] == Node("c", False, False)


@pytest.mark.parametrize("version", ["not a version", 1])
def test_invalid_versions_are_typed_on_every_input(version: Any) -> None:
    graph = build_graph("p\n", {})
    with pytest.raises(GraphInputError) as proposed:
        graph.satisfies("p", version)
    with pytest.raises(GraphInputError) as selected:
        build_graph("p\n", {}, selected_versions={"unused": version})
    with pytest.raises(GraphInputError) as release:
        build_graph("p\n", {"unused": {version: []}})
    assert all(
        error.value.reason is GraphErrorReason.INVALID_VERSION
        for error in (proposed, selected, release)
    )


def test_duplicate_edges_charge_the_shared_limit_across_nodes() -> None:
    metadata = {"r": {"1": ["a", "a", "a"]}, "a": {"1": ["r", "r"]}}
    selected = {"r": "1", "a": "1"}
    with pytest.raises(CapacityExceeded, match="edge limit"):
        build_graph(
            "r\n", metadata, selected_versions=selected, limits=GraphLimits(max_edges=4)
        )
    graph = build_graph(
        "r\n", metadata, selected_versions=selected, limits=GraphLimits(max_edges=5)
    )
    assert graph.edges == (Edge("a", "r", ""), Edge("r", "a", ""))


@pytest.mark.parametrize(
    "allowlist", ["old-requirements.txt.bak", ("requirements.txt", 1)]
)
def test_graph_refuses_invalid_edit_allowlist(allowlist: Any) -> None:
    with pytest.raises(GraphInputError) as error:
        build_graph("a\n", {}, allowed_edits=allowlist)
    assert error.value.reason is GraphErrorReason.INVALID_ALLOWLIST


@pytest.mark.parametrize("allowlist", [ALLOWED, list(ALLOWED), frozenset(ALLOWED)])
def test_graph_accepts_exact_requirements_path_in_allowlist(allowlist: Any) -> None:
    assert build_graph("a\n", {}, allowed_edits=allowlist).editable_roots("a") == ("a",)


def test_name_limits_apply_to_normalized_manifest_metadata_edges_and_queries() -> None:
    spelling = "a" + "-" * 300 + "b"
    graph = build_graph(
        f"{spelling}\n",
        {spelling: {"1": ["c" + "." * 300 + "d"]}, "c-d": {"1": []}},
        selected_versions={spelling: "1", "c-d": "1"},
        allowed_edits=ALLOWED,
        limits=GraphLimits(max_name_length=3),
    )
    assert graph.nodes == (Node("a-b", True, True), Node("c-d", False, True))
    assert graph.ancestors(spelling) == ("a-b",)
    assert graph.editable_roots(spelling) == ("a-b",)
    assert graph.shortest_path(spelling, "c-d") == ("a-b", "c-d")
    assert graph.which_constraints(spelling).complete
    for long_name in ("abcd", "a" + "-" * REQUIREMENT_LIMIT + "b"):
        for query in (graph.ancestors, graph.attribute, graph.which_constraints):
            with pytest.raises(CapacityExceeded, match="name limit"):
                query(long_name)
        with pytest.raises(CapacityExceeded, match="name limit"):
            graph.shortest_path("a-b", long_name)
        with pytest.raises(CapacityExceeded, match="name limit"):
            graph.satisfies(long_name, "1")


@pytest.mark.parametrize(
    ("metadata", "selected", "reason"),
    [
        ([], {}, GraphErrorReason.INVALID_METADATA),
        ({"a": []}, {}, GraphErrorReason.INVALID_METADATA),
        ({}, [], GraphErrorReason.INVALID_METADATA),
        ({"a": {"1": b"bc"}}, {"a": "1"}, GraphErrorReason.INVALID_REQUIREMENT),
        ({"a": {"2": [4]}}, {"a": "1"}, GraphErrorReason.INVALID_REQUIREMENT),
    ],
)
def test_bad_metadata_shapes_are_rejected_up_front(
    metadata: Any, selected: Any, reason: GraphErrorReason
) -> None:
    with pytest.raises(GraphInputError) as error:
        build_graph("p\n", metadata, selected_versions=selected)
    assert error.value.reason is reason


@pytest.mark.parametrize(
    "row",
    [
        "-r nested.txt",
        "a --hash=sha256:abc",
        "-e ./dev",
        "a @ https://example.invalid/wheel",
        "./local",
    ],
)
def test_unsupported_manifest_row_reports_only_the_original_line_number(
    row: str,
) -> None:
    with pytest.raises(GraphInputError) as error:
        build_graph(f"# comment\n\nsafe==1\n{row}\n", {})
    assert error.value.reason is GraphErrorReason.INVALID_REQUIREMENT
    assert error.value.line_number == 4
    assert str(error.value) == "invalid_requirement at line 4"
