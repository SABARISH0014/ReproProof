from dataclasses import FrozenInstanceError
from pathlib import Path
from time import perf_counter, process_time

import pytest

from reproproof.classifier import MAX_LINE_BYTES, FailureClassification, classify
from reproproof.dependency_graph import DependencyGraph, GraphInputError, build_graph
from reproproof.failure_targets import (
    MAX_REQUIREMENTS,
    FailureEvidence,
    RequestedRequirement,
    TargetStatus,
    ToolingReason,
    extract_failure_evidence,
    repair_targets,
)
from reproproof.search_trace import SearchTrace

FIXTURES = Path(__file__).parent / "fixtures" / "classifier" / "synthetic-day12"
ALLOWED = ("requirements.txt",)


def evidence(log: str | bytes) -> FailureEvidence:
    return extract_failure_evidence(classify(log, "python"), log)


def test_resolver_terminal_names_are_canonical_and_pins_are_deduplicated() -> None:
    result = evidence((FIXTURES / "resolver.txt").read_bytes())
    assert result.category == "runtime"
    assert result.confidence == "medium" and result.precision == "exact"
    assert result.packages == ("demo-widget",)
    assert result.requirements == (RequestedRequirement("demo-widget", "==1.0"),)
    assert len({result, result}) == 1
    with pytest.raises(FrozenInstanceError):
        result.precision = "unknown"  # type: ignore[misc]


def test_resolver_canonicalizes_name_and_extracts_constraint() -> None:
    result = evidence("ERROR: No matching distribution found for Foo_Bar>=2,<3")
    assert result.requirements == (RequestedRequirement("foo-bar", "<3,>=2"),)
    assert result.packages == ("foo-bar",)
    assert result.precision == "exact"


def test_requested_requirement_record_canonicalizes_input() -> None:
    assert RequestedRequirement("Demo_Widget").package == "demo-widget"


@pytest.mark.parametrize(
    ("log", "requests"),
    [
        (
            "ERROR: No matching distribution found for Demo_Widget==1.0",
            ("demo-widget", "==1.0"),
        ),
        (
            "ERROR: Could not find a version that satisfies the requirement Demo.Widget>=1,<2 (from versions: 2.0)",
            ("demo-widget", "<2,>=1"),
        ),
        (
            "ERROR: Package 'Demo_Widget' requires a different Python: 3.11 not in '>=3.12'",
            ("demo-widget", ""),
        ),
        (
            "fetching...\r\x1b[31mERROR:\x1b[0m No matching distribution found for Demo_Widget==1.0\r\n",
            ("demo-widget", "==1.0"),
        ),
    ],
)
def test_named_pip_diagnostic_shapes(log: str, requests: tuple[str, str]) -> None:
    result = evidence(log)
    assert result.requirements == (RequestedRequirement(*requests),)
    assert result.precision == "exact"


def test_conflict_names_all_explicit_requirements_and_keeps_order_canonical() -> None:
    result = evidence((FIXTURES / "conflict.txt").read_bytes())
    assert result.category == "conflict" and result.precision == "exact"
    assert result.requirements == (
        RequestedRequirement("demo-final"),
        RequestedRequirement("demo-helper", ">=2"),
        RequestedRequirement("demo-widget", "==1.0"),
    )
    swapped = "ERROR: Cannot install Demo_Helper>=2 and Demo_Widget==1.0 and demo-final because these package versions have conflicting dependencies."
    assert evidence(swapped) == result
    ranged = "ERROR: Cannot install demo-helper>=2, <3 and demo-final because these package versions have conflicting dependencies."
    assert evidence(ranged).requirements == (
        RequestedRequirement("demo-final"),
        RequestedRequirement("demo-helper", "<3,>=2"),
    )


@pytest.mark.parametrize(
    "log",
    [
        "ERROR: ResolutionImpossible: see https://example.invalid/Demo_Widget",
        "ERROR: Ignored the following versions that require a different python version: 1.0 Requires-Python >=3.12",
        "Collecting demo-widget==1\nERROR: subprocess-exited-with-error",
        "ERROR: No matching distribution found for https://example.invalid/demo-widget",
        "ERROR: No matching distribution found for ../etc",
        "ERROR: No matching distribution found for a b",
        "ERROR: No matching distribution found for a\x00b==1",
        "ERROR: No matching distribution found for " + "a" * 130 + "==1",
        "ERROR: Failed building wheel for /tmp/demo-widget",
    ],
)
def test_absent_and_unsafe_names_are_not_guessed(log: str) -> None:
    result = evidence(log)
    assert result.packages == result.requirements == ()
    assert result.precision == "unknown"


def test_clipped_requirement_line_cannot_manufacture_a_valid_name() -> None:
    log = (
        "ERROR: No matching distribution found for demo-widget==1 "
        + " " * MAX_LINE_BYTES
        + "/path"
    )
    assert classify(log, "python").package == "demo-widget"
    assert evidence(log).packages == ()
    retained = (
        "x" * (6 * 1024 * 1024)
        + "\rERROR: No matching distribution found for demo-widget==1"
    )
    assert evidence(retained).packages == ("demo-widget",)


@pytest.mark.parametrize(
    ("log", "reason", "category"),
    [
        (
            "ERROR: Failed building wheel for demo-widget",
            ToolingReason.WHEEL_BUILD,
            "build",
        ),
        (
            "ERROR: Could not build wheels for demo-widget, which is required to install projects",
            ToolingReason.WHEEL_BUILD,
            "build",
        ),
        ("error: subprocess-exited-with-error", ToolingReason.SUBPROCESS, "build"),
        ("error: metadata-generation-failed", ToolingReason.METADATA, "build"),
        (
            "× Getting requirements to build wheel did not run successfully.",
            ToolingReason.BUILD_REQUIREMENTS,
            "build",
        ),
        (
            "error: command 'gcc' failed with exit code 1",
            ToolingReason.COMPILER_FAILED,
            "build",
        ),
        ("ERROR: command 'gcc' not found", ToolingReason.MISSING_COMPILER, "build"),
        (
            "fatal error: Python.h: No such file or directory",
            ToolingReason.MISSING_HEADER,
            "build",
        ),
        ("/usr/bin/ld: cannot find -lfixture", ToolingReason.MISSING_LIBRARY, "build"),
        ("ERROR: pkg-config not found", ToolingReason.MISSING_BUILD_TOOL, "build"),
        ("ERROR: could not find cmake", ToolingReason.MISSING_BUILD_TOOL, "build"),
        ("/bin/sh: 1: rustc: not found", ToolingReason.MISSING_BUILD_TOOL, "build"),
        ("ERROR: cargo is not found", ToolingReason.MISSING_BUILD_TOOL, "build"),
        (
            "ERROR: unsupported platform tag: linux_fixture",
            ToolingReason.UNSUPPORTED_TAG,
            "platform",
        ),
        (
            "ERROR: this wheel is not supported on this platform",
            ToolingReason.UNSUPPORTED_WHEEL,
            "platform",
        ),
        (
            "ERROR: demo_widget-2.0-py3-none-any.whl is not a supported wheel on this platform.",
            ToolingReason.UNSUPPORTED_WHEEL,
            "platform",
        ),
    ],
)
def test_build_tooling_subreasons(
    log: str, reason: ToolingReason, category: str
) -> None:
    result = evidence(log)
    assert result.tooling is reason and result.category == category


def test_build_evidence_keeps_named_wheel_and_specific_system_failure() -> None:
    result = evidence((FIXTURES / "build-tools.txt").read_bytes())
    assert result.tooling is ToolingReason.MISSING_HEADER
    assert result.requirements == (RequestedRequirement("demo-widget"),)
    assert result.precision == "exact"
    wheel = evidence(
        "ERROR: demo_widget-2.0-py3-none-any.whl is not a supported wheel on this platform."
    )
    assert wheel.requirements == (RequestedRequirement("demo-widget", "==2.0"),)


@pytest.mark.parametrize(
    ("log", "category"),
    [
        (
            "checking whether cargo is not found... no\nERROR: unrelated failure",
            "unknown",
        ),
        (
            "test says ERROR: unsupported platform tag\nERROR: unrelated failure",
            "unknown",
        ),
        (
            "ERROR: Failed building wheel for demo-widget\nRunning setup.py install for demo-widget ... done",
            "unknown",
        ),
        (
            "ERROR: cargo not found\nERROR: Could not find a version that satisfies the requirement demo-widget==1 (from versions: 2)",
            "version",
        ),
        (
            "fatal error: invalid source\nERROR: Could not find a version that satisfies the requirement demo-widget==1 (from versions: 2)",
            "version",
        ),
    ],
)
def test_terminal_precedence_and_recovered_builds_remain_intact(
    log: str, category: str
) -> None:
    assert classify(log, "python").category == category
    result = evidence(log)
    assert result.category == category and result.tooling is None


def test_metadata_build_name_is_contextual_and_keeps_inferred_precision() -> None:
    log = (
        "Collecting Demo_Widget==2\n"
        "Preparing metadata (pyproject.toml) ... finished with status 'error'\n"
        "ERROR: metadata-generation-failed"
    )
    result = evidence(log)
    assert result.tooling is ToolingReason.METADATA
    assert result.precision == "inferred"
    assert result.requirements == (RequestedRequirement("demo-widget", "==2"),)
    graph = build_graph(
        "demo-widget==1",
        {"demo-widget": {"1": []}},
        selected_versions={"demo-widget": "1"},
        allowed_edits=ALLOWED,
    )
    targets = repair_targets(result, graph, ALLOWED)
    assert (
        targets.status is TargetStatus.TARGETS_FOUND and targets.precision == "inferred"
    )


def test_graph_attribution_reports_each_status_and_rechecks_allowlist() -> None:
    log = "ERROR: No matching distribution found for demo-child==2"
    exact = evidence(log)
    metadata: dict[str, dict[str, list[str]]] = {
        "demo-root": {"1": ["demo-child"]},
        "demo-child": {"2": []},
    }
    selected = {"demo-child": "2", "demo-root": "1"}
    graph = build_graph(
        "demo-root==1", metadata, selected_versions=selected, allowed_edits=ALLOWED
    )
    trace = SearchTrace(2)
    targets = repair_targets(exact, graph, ALLOWED, trace=trace)
    assert targets.status is TargetStatus.TARGETS_FOUND
    assert [row.name for row in targets.rows] == ["demo-root"]
    assert targets.precision == "exact" and targets.complete
    blocked = repair_targets(exact, graph, (), trace=trace)
    assert blocked.status is TargetStatus.NOT_EDITABLE and blocked.rows == ()
    assert "complete=true" in trace.to_json() and "precision=exact" in trace.to_json()
    assert "demo-" not in trace.to_json() and "==2" not in trace.to_json()
    locked = build_graph(
        "demo-root==1 # retained",
        metadata,
        selected_versions=selected,
        allowed_edits=ALLOWED,
    )
    assert repair_targets(exact, locked, ALLOWED).status is TargetStatus.NOT_EDITABLE
    assert (
        repair_targets(exact, build_graph("", {}), ALLOWED).status
        is TargetStatus.UNKNOWN_PACKAGE
    )
    assert (
        repair_targets(evidence("ERROR: ResolutionImpossible"), graph, ALLOWED).status
        is TargetStatus.NO_PACKAGE_IN_EVIDENCE
    )
    incomplete = build_graph(
        "demo-root==1",
        metadata,
        selected_versions={"demo-root": "1"},
        allowed_edits=ALLOWED,
    )
    unresolved = repair_targets(exact, incomplete, ALLOWED)
    assert unresolved.status is TargetStatus.INCOMPLETE_METADATA
    assert not unresolved.complete and unresolved.rows == ()
    with pytest.raises(GraphInputError, match="invalid_allowlist"):
        repair_targets(exact, graph, "old-requirements.txt.bak")


def test_system_dependency_failure_blocks_manifest_edits_even_with_a_named_package() -> (
    None
):
    result = evidence((FIXTURES / "build-tools.txt").read_bytes())
    graph = build_graph(
        "demo-widget==1",
        {"demo-widget": {"1": []}},
        selected_versions={"demo-widget": "1"},
        allowed_edits=ALLOWED,
    )
    assert graph.editable_roots("demo-widget") == ("demo-widget",)
    targets = repair_targets(result, graph, ALLOWED)
    assert targets.status is TargetStatus.NOT_EDITABLE and targets.rows == ()


def test_attribution_order_is_stable_for_shuffled_evidence_and_graph() -> None:
    a = "demo-alpha"
    b = "demo-beta"
    graph = build_graph(
        f"{b}\n{a}",
        {b: {"1": []}, a: {"1": []}},
        selected_versions={b: "1", a: "1"},
        allowed_edits=ALLOWED,
    )
    first = RequestedRequirement(a)
    second = RequestedRequirement(b)
    for requirements in ((first, second), (second, first)):
        result = repair_targets(
            FailureEvidence("conflict", requirements, "high", "exact"), graph, ALLOWED
        )
        assert tuple(row.name for row in result.rows) == (a, b)


def test_credential_shapes_in_diagnostic_never_reach_records() -> None:
    token = "ghp_" + "Q" * 24
    for text in (
        f"{token}==1",
        f"demo-widget==={token}",
        f"https://example.invalid/example?token={token}",
        f"demo-widget==1 (from versions: {token})",
    ):
        result = evidence(f"ERROR: No matching distribution found for {text}")
        assert token not in repr(result) and "Q" * 24 not in repr(result)
        assert result.packages == ()
        trace = SearchTrace(1)
        repair_targets(result, build_graph("", {}), ALLOWED, trace=trace)
        assert "Q" * 24 not in trace.to_json()


def test_bounds_for_many_packages_long_specifiers_and_repetitive_logs() -> None:
    names = ", ".join(f"p{i:02}" for i in range(MAX_REQUIREMENTS + 1))
    conflict = f"ERROR: Cannot install {names} because these package versions have conflicting dependencies."
    assert classify(conflict, "python").category == "conflict"
    assert evidence(conflict).requirements == ()
    long_specifier = ",".join(f"!={index}" for index in range(80))
    assert (
        evidence(
            f"ERROR: No matching distribution found for demo-widget{long_specifier}"
        ).requirements
        == ()
    )
    big = (
        b"ERROR: Could not find a version that satisfies the requirement ////\n"
        * 120_000
    )
    start = process_time()
    result = evidence(big)
    assert not result.packages
    assert process_time() - start < 3


@pytest.fixture
def editable_widget_graph() -> DependencyGraph:
    return build_graph(
        "demo-widget==1\n",
        {"demo-widget": {"1": []}},
        selected_versions={"demo-widget": "1"},
        allowed_edits=ALLOWED,
    )


@pytest.mark.parametrize(
    ("diagnostic", "reason"),
    [
        (
            "src/x.c:1:10: fatal error: 'ffi.h' file not found",
            ToolingReason.MISSING_HEADER,
        ),
        ("fatal error: ffi.h: No such file or directory", ToolingReason.MISSING_HEADER),
        (
            "error: command '/usr/bin/x86_64-linux-gnu-gcc' failed with exit code 1",
            ToolingReason.COMPILER_FAILED,
        ),
        (
            "unable to execute 'x86_64-linux-gnu-gcc': No such file or directory",
            ToolingReason.MISSING_COMPILER,
        ),
        ("/bin/sh: 1: x86_64-linux-gnu-gcc: not found", ToolingReason.MISSING_COMPILER),
        (
            "error: Microsoft Visual C++ 14.0 or greater is required.",
            ToolingReason.MISSING_COMPILER,
        ),
        ("error: can't find Rust compiler", ToolingReason.MISSING_COMPILER),
        (
            "Cargo, the Rust package manager, is not installed or is not on PATH",
            ToolingReason.MISSING_BUILD_TOOL,
        ),
        (
            "Package libffi was not found in the pkg-config search path.",
            ToolingReason.MISSING_BUILD_TOOL,
        ),
        ("Error: pg_config executable not found.", ToolingReason.MISSING_BUILD_TOOL),
        (
            "CMake must be installed to build this project",
            ToolingReason.MISSING_BUILD_TOOL,
        ),
        ("error: linker \x60cc\x60 not found", ToolingReason.MISSING_COMPILER),
        ("/usr/bin/ld: cannot find -lfoo", ToolingReason.MISSING_LIBRARY),
        ("ld: library not found for -lfoo", ToolingReason.MISSING_LIBRARY),
        ("ld.lld: error: unable to find library -lfoo", ToolingReason.MISSING_LIBRARY),
        (
            "error: command 'cl.exe' failed with exit code 2",
            ToolingReason.COMPILER_FAILED,
        ),
        (
            "file.c:1:10: fatal error: Python.h: No such file or directory",
            ToolingReason.MISSING_HEADER,
        ),
        ("ERROR: could not locate cmake", ToolingReason.MISSING_BUILD_TOOL),
        ("ERROR: pkg-config was not found", ToolingReason.MISSING_BUILD_TOOL),
        (
            "path/file.c:12:8: fatal error: invalid include directive",
            ToolingReason.COMPILER_FAILED,
        ),
        (
            "error: command 'fixture-compiler' failed with exit code 1",
            ToolingReason.COMPILER_FAILED,
        ),
        ("fixture-build: not found", ToolingReason.COMPILER_FAILED),
    ],
)
def test_system_tooling_diagnostics_never_produce_edit_targets(
    diagnostic: str, reason: ToolingReason, editable_widget_graph: DependencyGraph
) -> None:
    result = evidence(f"{diagnostic}\nERROR: Failed building wheel for demo-widget")
    assert result.category == "build" and result.tooling is reason
    assert result.packages == ("demo-widget",)
    targets = repair_targets(result, editable_widget_graph, ALLOWED)
    assert targets.status is TargetStatus.NOT_EDITABLE and targets.rows == ()


def test_unexplained_wheel_build_allows_named_target(
    editable_widget_graph: DependencyGraph,
) -> None:
    result = evidence("ERROR: Failed building wheel for demo-widget")
    assert result.tooling is ToolingReason.WHEEL_BUILD
    assert result.precision == "exact"
    targets = repair_targets(result, editable_widget_graph, ALLOWED)
    assert targets.status is TargetStatus.TARGETS_FOUND
    assert [row.name for row in targets.rows] == ["demo-widget"]


def test_synthetic_pip_conflict_interleaves_explanation_and_suggestions() -> None:
    log = """\
ERROR: Cannot install alpha==1 and beta==2 because these package versions have conflicting dependencies.

The conflict is caused by:
    The user requested alpha==1
    beta 2 depends on alpha>=3

To fix this you could try to:
1. loosen the range of package versions you've specified
2. remove package versions to allow pip to attempt to solve the dependency conflict

ERROR: ResolutionImpossible: for help visit https://example.invalid/pip
"""
    result = evidence(log)
    assert result.category == "conflict" and result.precision == "exact"
    assert result.requirements == (
        RequestedRequirement("alpha", "==1"),
        RequestedRequirement("beta", "==2"),
    )


def test_real_metadata_log_agrees_on_explicitly_collected_package() -> None:
    raw = (FIXTURES.parent / "real-source-fallback-1.log").read_bytes()
    original = classify(raw, "python")
    assert original.rule_id == "pip.metadata-generation-failed"
    assert original.package is not None
    result = extract_failure_evidence(original, raw)
    assert result.precision == "inferred"
    assert result.packages == (original.package,)
    assert result.requirements[0].specifier.startswith("==")


@pytest.mark.parametrize(
    "requirement",
    ["demo-widget>=2 (from parent-fixture==1)", "(from -r demo-widget (line 1))"],
)
def test_collecting_suffix_never_names_the_origin(requirement: str) -> None:
    log = (
        f"Collecting {requirement}\n"
        "Preparing metadata (pyproject.toml): finished with status 'error'\n"
        "ERROR: metadata-generation-failed"
    )
    failure = FailureClassification(
        "build", "medium", "pip.metadata-generation-failed", package="demo-widget"
    )
    assert extract_failure_evidence(failure, log).packages == ()


@pytest.mark.parametrize("detail", ["", "\n╰─> demo-other", "\nâ•°â”€> demo-other"])
def test_pip_new_wheel_summary_takes_its_name_from_the_headline(detail: str) -> None:
    result = evidence(f"× Failed to build demo-widget{detail}")
    assert result.tooling is ToolingReason.WHEEL_BUILD and result.precision == "exact"
    assert result.packages == ("demo-widget",)
    assert evidence(detail).packages == ()


def test_f7_partially_valid_conflict_line_is_not_attributed() -> None:
    result = evidence(
        "ERROR: Cannot install -r requirements.txt (line 1) and demo==2 "
        "because these package versions have conflicting dependencies."
    )
    assert result.category == "conflict" and result.precision == "unknown"
    assert result.requirements == ()


def test_f8_inferred_collection_must_match_classifier_package() -> None:
    log = (
        "Collecting alpha==1\n"
        "Preparing metadata (pyproject.toml): finished with status 'error'\n"
        "Collecting beta>=2\n"
        "Preparing metadata (pyproject.toml): finished with status 'error'\n"
        "error: metadata-generation-failed"
    )
    failure = classify(log, "python")
    assert failure.package == "alpha"
    result = extract_failure_evidence(failure, log)
    assert result.precision == "unknown" and result.packages == ()


def test_f9_system_diagnostic_can_precede_the_end_of_build_output(
    editable_widget_graph: DependencyGraph,
) -> None:
    log = (
        "fatal error: Python.h: No such file or directory\n"
        "[end of output]\nERROR: Failed building wheel for demo-widget"
    )
    result = evidence(log)
    assert result.tooling is ToolingReason.MISSING_HEADER
    assert (
        repair_targets(result, editable_widget_graph, ALLOWED).status
        is TargetStatus.NOT_EDITABLE
    )


def test_f10_recovered_system_diagnostic_does_not_block_later_wheel_target(
    editable_widget_graph: DependencyGraph,
) -> None:
    log = (
        "src/legacy.c:1:10: fatal error: 'ffi.h' file not found\n"
        "Running setup.py install for other ... done\n"
        "ERROR: Failed building wheel for demo-widget"
    )
    result = evidence(log)
    assert result.tooling is ToolingReason.WHEEL_BUILD
    assert (
        repair_targets(result, editable_widget_graph, ALLOWED).status
        is TargetStatus.TARGETS_FOUND
    )


def test_f12_resolver_names_are_limited_to_the_terminal_block() -> None:
    log = (
        "ERROR: No matching distribution found for alpha==1\n"
        "Collecting beta==2\n"
        "ERROR: No matching distribution found for beta==2"
    )
    assert evidence(log).requirements == (RequestedRequirement("beta", "==2"),)


@pytest.mark.parametrize(
    "log",
    [
        "ERROR: Failed to build installable wheels for some pyproject.toml based projects",
        "ERROR: failed-wheel-build-for-install",
    ],
)
def test_installable_wheel_summary_lacks_a_package(log: str) -> None:
    result = evidence(log)
    assert result.tooling is ToolingReason.WHEEL_BUILD
    assert result.precision == "unknown" and result.packages == ()


def test_other_spelling_of_unsupported_platform_tag() -> None:
    result = evidence("ERROR: platform tag linux_fixture is not supported")
    assert (
        result.tooling is ToolingReason.UNSUPPORTED_TAG
        and result.category == "platform"
    )
    assert result.precision == "unknown" and result.packages == ()


def test_pip23_wheel_failure_can_refine_unknown_classification() -> None:
    log = "ERROR: Could not build wheels for demo-widget, which is required to install projects"
    failure = classify(log, "python")
    assert (failure.category, failure.rule_id) == ("unknown", "evidence.insufficient")
    result = extract_failure_evidence(failure, log)
    assert (result.category, result.precision, result.packages) == (
        "build",
        "exact",
        ("demo-widget",),
    )


def pip24_build_tail(diagnostic: str, *, indent: str = "    ") -> str:
    return (
        "error: subprocess-exited-with-error\n"
        "× Building wheel for demo-widget (pyproject.toml) did not run successfully.\n"
        "│ exit code: 1\n"
        "╰─> [1 line of output]\n"
        f"{indent}{diagnostic}\n"
        "    [end of output]\n"
        "note: This error originates from a subprocess.\n"
    )


@pytest.mark.parametrize("wrapped", [False, True], ids=["terminal", "pip24"])
@pytest.mark.parametrize(
    ("diagnostic", "reason"),
    [
        (
            "x.c(1): fatal error C1083: Cannot open include file: 'ffi.h': No such file or directory",
            ToolingReason.MISSING_HEADER,
        ),
        (
            "LINK : fatal error LNK1181: cannot open input file 'ssl.lib'",
            ToolingReason.MISSING_LIBRARY,
        ),
        (
            "error: Microsoft Visual C++ 14.0 is required.",
            ToolingReason.MISSING_COMPILER,
        ),
        (
            "error: Microsoft Visual C++ 14.0 or greater is required.",
            ToolingReason.MISSING_COMPILER,
        ),
        ("error: Unable to find vcvarsall.bat", ToolingReason.MISSING_COMPILER),
        ("ld: library 'ssl' not found", ToolingReason.MISSING_LIBRARY),
        ("/bin/sh: 1: mysql_config: not found", ToolingReason.COMPILER_FAILED),
        ("OSError: mysql_config not found", ToolingReason.COMPILER_FAILED),
        ("/bin/sh: 1: make: not found", ToolingReason.COMPILER_FAILED),
        (
            "error: [Errno 2] No such file or directory: 'cmake'",
            ToolingReason.COMPILER_FAILED,
        ),
        (
            'CMake Error: CMake was unable to find a build program corresponding to "Ninja".',
            ToolingReason.MISSING_BUILD_TOOL,
        ),
        (
            "Package 'libffi', required by 'virtual:world', not found",
            ToolingReason.MISSING_BUILD_TOOL,
        ),
        (
            "configure: error: no acceptable C compiler found in $PATH",
            ToolingReason.MISSING_COMPILER,
        ),
        ("xcrun: error: invalid active developer path", ToolingReason.MISSING_COMPILER),
        ("error: linker \x60link.exe\x60 not found", ToolingReason.COMPILER_FAILED),
        ("/bin/sh: gfortran: command not found", ToolingReason.COMPILER_FAILED),
        ("/bin/sh: icc: command not found", ToolingReason.COMPILER_FAILED),
        (
            "error: library dfftpack has Fortran sources but no Fortran compiler found",
            ToolingReason.MISSING_COMPILER,
        ),
        (
            "../meson.build:1:0: ERROR: Unknown compiler(s)",
            ToolingReason.MISSING_COMPILER,
        ),
        (
            "fixture-tool, the build helper, is not installed or is not on PATH",
            ToolingReason.MISSING_BUILD_TOOL,
        ),
        (
            "FileNotFoundError: [Errno 2] No such file or directory: '/usr/local/bin/fixture-tool'",
            ToolingReason.COMPILER_FAILED,
        ),
    ],
)
def test_system_tooling_families_in_terminal_and_pip24_body(
    diagnostic: str,
    reason: ToolingReason,
    wrapped: bool,
    editable_widget_graph: DependencyGraph,
) -> None:
    body = pip24_build_tail(diagnostic) if wrapped else diagnostic + "\n"
    result = evidence(body + "ERROR: Failed building wheel for demo-widget")
    assert (result.tooling, result.precision, result.packages) == (
        reason,
        "exact",
        ("demo-widget",),
    )
    targets = repair_targets(result, editable_widget_graph, ALLOWED)
    assert targets.status is TargetStatus.NOT_EDITABLE and targets.rows == ()


@pytest.mark.parametrize(
    ("position", "expected"),
    [
        ("terminal", TargetStatus.NOT_EDITABLE),
        ("pip24", TargetStatus.NOT_EDITABLE),
        ("earlier", TargetStatus.NOT_EDITABLE),
        ("earlier-recovered", TargetStatus.TARGETS_FOUND),
    ],
)
def test_structural_command_failure_is_independent_of_position(
    position: str, expected: TargetStatus, editable_widget_graph: DependencyGraph
) -> None:
    diagnostic = "error: command 'swig' failed: No such file or directory"
    body = pip24_build_tail(diagnostic) if position == "pip24" else f"{diagnostic}\n"
    if position.startswith("earlier"):
        body = f"Building wheel for other-package\n{body}ERROR: Failed building wheel for other-package\n"
        if position == "earlier-recovered":
            body += "Running setup.py install for other-package ... done\n"
        body += "Collecting demo-widget==1\n"
    result = evidence(body + "ERROR: Failed building wheel for demo-widget")
    assert result.packages == ("demo-widget",)
    assert result.precision == "exact"
    assert repair_targets(result, editable_widget_graph, ALLOWED).status is expected


@pytest.mark.parametrize(
    "diagnostic",
    [
        "",
        "Collecting not-found==1.2",
        "Downloading https://example.invalid/?description=not found",
        "versions available: 1.0 (not found), 2.0",
        "    File 'setup.py', line 17, in <module>\nModuleNotFoundError: No module named 'fixture_helper'",
    ],
    ids=["unexplained", "package-name", "url", "version-list", "python-exception"],
)
def test_unclassified_build_output_still_yields_exact_named_target(
    diagnostic: str, editable_widget_graph: DependencyGraph
) -> None:
    log = pip24_build_tail(diagnostic) if diagnostic else ""
    result = evidence(log + "ERROR: Failed building wheel for demo-widget")
    assert result.tooling not in {
        ToolingReason.COMPILER_FAILED,
        ToolingReason.MISSING_COMPILER,
        ToolingReason.MISSING_HEADER,
        ToolingReason.MISSING_LIBRARY,
        ToolingReason.MISSING_BUILD_TOOL,
    }
    targets = repair_targets(result, editable_widget_graph, ALLOWED)
    assert targets.status is TargetStatus.TARGETS_FOUND and targets.precision == "exact"


@pytest.mark.parametrize(
    ("family", "line"),
    [
        ("msvc-header", b"x.c(99999999,99999999): fatal error C108"),
        ("msvc-link", b"LINK : fatal error LNK118"),
        ("msvc-version", b"error: Microsoft Visual C++ 14.0 may be required"),
        ("msvc-env", b"error: Unable to find vcvarsall.txt"),
        ("linker-quoted", b"ld: library 'fixture' not loaded"),
        ("linker-flag", b"ld.lld: error: unable to find libraries"),
        ("shell-short", b"/bin/sh: 1: cc: not configured"),
        ("shell-path", b"/bin/sh: 1: " + b"x" * 165 + b": not found"),
        ("shell-status", b"/bin/sh: 00000000000: make: command not found"),
        ("python-oserror", b"OSError: fixture-tool not loaded"),
        ("python-errno", b"error: [Errno 2] No such file or directory: 'fixture"),
        ("python-import", b"ModuleNotFoundError: No module named 'fixture_helper'"),
        ("cmake", b"CMake Error: CMake was unable to identify a build program"),
        ("pkgconf", b"Package 'fixture', required by 'virtual:world', not usable"),
        ("configure", b"configure: error: no acceptable C compiler detected"),
        (
            "fortran",
            b"error: library fixture has Fortran sources but no Fortran compiler configured",
        ),
        ("xcode", b"xcrun: error: active developer path is valid"),
        ("meson", b"../meson.build:99999999:0: ERROR: Unrecognized compiler(s)"),
        (
            "path-not-installed",
            b"fixture-tool, helper, is not installed or is present on PATH",
        ),
        (
            "command-failed",
            b"error: command '/usr/local/bin/fixture' has returned status 1",
        ),
        ("url", b"https://example.invalid/" + b"a" * 160 + b"/not%20found"),
        (
            "resolver-near-match",
            b"ERROR: Could not find a version that satisfies the requiremen"
            + b"x" * 240,
        ),
        ("escape", b"\xc2\x9d\xc2\x90" * 500),
        ("short-progress", b"x"),
        ("long-line", b"x" * (6 * 1024 * 1024)),
        ("repeated-colons", (b"error: " + b"fixture: " * 200)),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_tooling_hostile_log_timing(family: str, line: bytes) -> None:
    unit = line + b"\n"
    size = 6 * 1024 * 1024
    raw = (unit * ((size // len(unit)) + 1))[
        :size
    ] + b"\nERROR: Failed building wheel for demo-widget"
    start = perf_counter()
    result = evidence(raw)
    seconds = perf_counter() - start
    print(f"{family}: {seconds:.4f} s")
    assert seconds < 1.0
    assert result.packages == ("demo-widget",)


BUILD_OUTPUT_POSITIONS = ("terminal", "end-of-output", "pip24")


def build_output_at(diagnostic: str, position: str, *, pip_indent: str = "    ") -> str:
    if position == "pip24":
        output = pip24_build_tail(diagnostic, indent=pip_indent)
    else:
        output = diagnostic + "\n"
        if position == "end-of-output":
            output += (
                "[end of output]\nnote: This error originates from a subprocess.\n"
            )
    return output + "ERROR: Failed building wheel for demo-widget"


@pytest.mark.parametrize("position", BUILD_OUTPUT_POSITIONS)
@pytest.mark.parametrize(
    "diagnostic",
    [
        (
            "Traceback (most recent call last):\n  File 'setup.py', line 12, in <module>\n"
            "FileNotFoundError: [Errno 2] No such file or directory: 'README.md'"
        ),
        "FileNotFoundError: [Errno 2] No such file or directory: 'requirements.txt'",
        "FileNotFoundError: [Errno 2] No such file or directory: 'src/demo/_version.py'",
        "OSError: version.txt not found",
        "FileNotFoundError: VERSION not found",
        "error: demo_widget/data.json: not found",
    ],
    ids=[
        "readme",
        "requirements",
        "version-module",
        "version-txt",
        "version-file",
        "json-data",
    ],
)
def test_missing_package_data_falls_through_to_exact_wheel_target(
    diagnostic: str, position: str, editable_widget_graph: DependencyGraph
) -> None:
    result = evidence(build_output_at(diagnostic, position))
    targets = repair_targets(result, editable_widget_graph, ALLOWED)
    assert targets.status is TargetStatus.TARGETS_FOUND and targets.precision == "exact"
    assert [row.name for row in targets.rows] == ["demo-widget"]


@pytest.mark.parametrize("position", BUILD_OUTPUT_POSITIONS)
@pytest.mark.parametrize(
    "diagnostic",
    [
        "/bin/sh: 1: mysql_config: not found",
        "OSError: mysql_config not found",
        "/bin/sh: 1: make: not found",
        "error: [Errno 2] No such file or directory: 'cmake'",
        "error: command 'git' failed: No such file or directory",
        "error: command 'swig' failed: No such file or directory",
        "gfortran: command not found",
        "icc: command not found",
    ],
)
def test_missing_executable_still_blocks_wheel_target(
    diagnostic: str, position: str, editable_widget_graph: DependencyGraph
) -> None:
    result = evidence(build_output_at(diagnostic, position))
    assert result.packages == ("demo-widget",)
    assert (
        repair_targets(result, editable_widget_graph, ALLOWED).status
        is TargetStatus.NOT_EDITABLE
    )


@pytest.mark.parametrize("position", BUILD_OUTPUT_POSITIONS)
@pytest.mark.parametrize("indent", ["", "    "], ids=["unindented", "indented"])
@pytest.mark.parametrize(
    ("diagnostic", "reason"),
    [
        (
            r"C:\b\src\x.c(12,3): fatal error C1083: Cannot open include file: 'ffi.h': No such file or directory",
            ToolingReason.MISSING_HEADER,
        ),
        (
            r"c:\python\include\pyconfig.h(59): fatal error C1083: Cannot open include file: 'basetsd.h': No such file or directory",
            ToolingReason.MISSING_HEADER,
        ),
        (
            r"D:\a\x.c(1): fatal error LNK1181: cannot open input file 'ssl.lib'",
            ToolingReason.MISSING_LIBRARY,
        ),
        (
            "LINK : fatal error LNK1181: cannot open input file 'ssl.lib'",
            ToolingReason.MISSING_LIBRARY,
        ),
        (
            r"\\server\share\x.c(1): fatal error C1083: Cannot open include file: 'ffi.h': No such file or directory",
            ToolingReason.MISSING_HEADER,
        ),
        (
            r"src\x.c(1): fatal error C1083: Cannot open include file: 'ffi.h': No such file or directory",
            ToolingReason.MISSING_HEADER,
        ),
        (
            r"C:\b\src\x.c(12): fatal error C9999: compiler could not continue",
            ToolingReason.COMPILER_FAILED,
        ),
    ],
    ids=[
        "drive-header",
        "lowercase-drive-header",
        "drive-link",
        "link",
        "unc",
        "relative",
        "drive-fallback",
    ],
)
def test_msvc_locations_allow_drives_and_unc_paths(
    diagnostic: str,
    reason: ToolingReason,
    indent: str,
    position: str,
    editable_widget_graph: DependencyGraph,
) -> None:
    result = evidence(build_output_at(indent + diagnostic, position, pip_indent=""))
    assert result.tooling is reason
    assert (
        repair_targets(result, editable_widget_graph, ALLOWED).status
        is TargetStatus.NOT_EDITABLE
    )
