import json
from collections.abc import Mapping
from typing import Any

import packaging.markers
import pytest
from packaging.markers import Marker, default_environment
from test_repair import IMAGE, OBSERVATION, TARGET, FakeDocker

from reproproof import search_profile
from reproproof.contracts import EnvironmentProfile, TargetSpec
from reproproof.dependency_graph import DependencyGraph, build_graph
from reproproof.environment import probe_target
from reproproof.search_control import CapacityExceeded
from reproproof.search_profile import (
    UNKNOWN_FACTS,
    ProfileRefused,
    TargetFacts,
    apply_facts,
    evaluate_marker,
    target_facts,
)

LINUX = 'sys_platform == "linux"'
WINDOWS = 'sys_platform == "win32"'
# No profile below records the kernel version unless a test adds it.
UNDECIDED = 'platform_version == "test-kernel"'
FACTS = TargetFacts(
    {"sys_platform": "linux", "platform_machine": "aarch64", "python_version": "3.12"},
    verified=True,
    files_decidable=True,
)


def probed(observation: Mapping[str, object] = OBSERVATION) -> EnvironmentProfile:
    return probe_target(FakeDocker(observation=dict(observation)), IMAGE, TARGET)


def changed(profile: EnvironmentProfile, **details: Any) -> EnvironmentProfile:
    """Replace recorded probe details. A value of None removes the detail."""
    (evidence,) = profile.provenance
    data = {**json.loads(evidence.reference), **details}
    kept = {key: value for key, value in data.items() if value is not None}
    return with_evidence(profile, reference=json.dumps(kept))


def with_evidence(profile: EnvironmentProfile, **fields: Any) -> EnvironmentProfile:
    (evidence,) = profile.provenance
    return profile.model_copy(
        update={"provenance": (evidence.model_copy(update=fields),)}
    )


def for_cpu(cpu: str, machine: str) -> tuple[EnvironmentProfile, TargetSpec]:
    """Describe the same probe on another CPU."""
    profile, target = probed(), TARGET.model_copy(update={"cpu": cpu})
    observed = profile.observed.model_copy(update={"cpu": cpu, "abi": "unknown"})
    (evidence,) = profile.provenance
    profile = with_evidence(
        profile, target=evidence.target.model_copy(update={"cpu": cpu, "abi": "any"})
    ).model_copy(update={"requested": target, "observed": observed})
    return changed(profile, uname={"system": "Linux", "machine": machine}), target


def graph_of(manifest: str, metadata: dict[str, list[str]]) -> DependencyGraph:
    return build_graph(
        manifest,
        {name: {"1": requires} for name, requires in metadata.items()},
        selected_versions=dict.fromkeys(metadata, "1"),
        allowed_edits=("requirements.txt",),
    )


def names(graph: DependencyGraph) -> list[str]:
    return [node.name for node in graph.nodes]


def test_probed_facts_become_marker_values() -> None:
    facts = target_facts(probed(), TARGET)
    assert facts.verified and facts.files_decidable
    assert dict(facts.markers) == {
        "implementation_name": "cpython",
        "implementation_version": "3.12.1",
        "os_name": "posix",
        "platform_machine": "aarch64",
        "platform_python_implementation": "CPython",
        "platform_release": "test",
        "platform_system": "Linux",
        "platform_version": "test",
        "python_full_version": "3.12.1",
        "python_version": "3.12",
        "sys_platform": "linux",
    }
    assert set(facts.markers) == set(default_environment())
    with pytest.raises(TypeError):
        facts.markers["os_name"] = "nt"  # type: ignore[index]


@pytest.mark.parametrize(
    ("cpu", "machine", "alias"),
    [
        ("arm64", "aarch64", "arm64"),
        ("amd64", "x86_64", "amd64"),
        ("ppc64le", "ppc64le", "powerpc"),
    ],
)
def test_markers_use_the_probed_cpu_spelling(
    cpu: str, machine: str, alias: str
) -> None:
    profile, target = for_cpu(cpu, machine)
    facts = target_facts(profile, target)
    assert evaluate_marker(f'platform_machine == "{machine}"', facts) is True
    assert evaluate_marker(f'platform_machine == "{alias}"', facts) is False


@pytest.mark.parametrize(
    ("cpu", "alias"), [("arm64", "aarch64"), ("amd64", "x86_64"), ("amd64", "X86_64")]
)
def test_cpu_aliases_match_when_comparing_profile_and_target(
    cpu: str, alias: str
) -> None:
    profile, target = for_cpu(cpu, alias.lower())
    renamed = target.model_copy(update={"cpu": alias})
    assert target_facts(profile, renamed).verified
    requested = profile.model_copy(update={"requested": renamed})
    assert target_facts(requested, target).verified


@pytest.mark.parametrize(
    "target",
    [
        TARGET.model_copy(update={"cpu": "s390x"}),
        TARGET.model_copy(update={"runtime": "python 3.13"}),
        TARGET.model_copy(update={"abi": "cp312"}),
    ],
)
def test_profile_of_another_target_is_refused(target: TargetSpec) -> None:
    with pytest.raises(ProfileRefused, match="different target"):
        target_facts(probed(), target)


def test_observation_that_differs_from_the_request_is_refused() -> None:
    profile = probed({**OBSERVATION, "version_info": [3, 11, 1, "final", 0]})
    assert profile.requested == TARGET
    with pytest.raises(ProfileRefused, match="different target"):
        target_facts(profile, TARGET)


def test_evidence_must_confirm_the_target() -> None:
    profile = probed()
    (evidence,) = profile.provenance
    contradicting = evidence.model_copy(update={"verdict": "contradicts"})
    for refused in (
        with_evidence(profile, verdict="contradicts"),
        with_evidence(profile, verdict="inconclusive"),
        # One bad record is enough, even after a good one.
        profile.model_copy(update={"provenance": (evidence, contradicting)}),
        with_evidence(
            profile, target=evidence.target.model_copy(update={"cpu": "s390x"})
        ),
        profile.model_copy(update={"execution": "unknown"}),
    ):
        with pytest.raises(ProfileRefused, match="does not confirm"):
            target_facts(refused, TARGET)
    with pytest.raises(ProfileRefused, match="exactly one"):
        target_facts(with_evidence(profile, source="manual"), TARGET)


def test_evidence_order_does_not_matter() -> None:
    profile = probed()
    (good,) = profile.provenance
    other = changed(profile, uname={"system": "Linux", "machine": "x86_64"})
    unreadable = good.model_copy(update={"reference": "not json"})
    for second in (*other.provenance, unreadable, good):
        for records in ((good, second), (second, good)):
            with pytest.raises(ProfileRefused, match="exactly one"):
                target_facts(profile.model_copy(update={"provenance": records}), TARGET)
    # Supporting evidence of another kind does not replace or block the probe.
    note = good.model_copy(update={"source": "manual", "reference": "note"})
    for records in ((good, note), (note, good)):
        both = profile.model_copy(update={"provenance": records})
        assert target_facts(both, TARGET) == target_facts(profile, TARGET)


@pytest.mark.parametrize(
    "details",
    [
        {"uname": None, "version_info": None, "implementation": None, "libc": None},
        {"uname": {"system": "Linux"}},
        {"uname": {"machine": "aarch64"}},
        {"version_info": None},
    ],
)
def test_a_verdict_needs_the_facts_behind_it(details: dict[str, Any]) -> None:
    anything = TargetSpec(os="any", cpu="any", runtime="any", abi="any")
    profile = with_evidence(changed(probed(), **details), target=anything)
    with pytest.raises(ProfileRefused, match="does not show"):
        target_facts(profile, TARGET)


def test_repeated_keys_in_evidence_are_refused() -> None:
    profile = probed()
    machine = '"machine": "aarch64"'
    reference = profile.provenance[0].reference
    assert machine in reference
    twice = reference.replace(machine, f'"machine": "x86_64", {machine}')
    with pytest.raises(ProfileRefused, match="not readable"):
        target_facts(with_evidence(profile, reference=twice), TARGET)


@pytest.mark.parametrize("reference", ["not json", "[" * 4000, "[]", '"text"'])
def test_unreadable_evidence_is_refused(reference: str) -> None:
    with pytest.raises(ProfileRefused, match="not readable"):
        target_facts(with_evidence(probed(), reference=reference), TARGET)


@pytest.mark.parametrize(
    "details",
    [
        {"uname": {"system": "Linux", "machine": "x86_64"}},
        {"uname": {"system": "Linux", "machine": "never-seen"}},
        {"uname": {"system": "Windows", "machine": "aarch64"}},
        {"version_info": [3, 11, 1, "final", 0]},
    ],
)
def test_details_that_contradict_the_observation_are_refused(
    details: dict[str, Any],
) -> None:
    with pytest.raises(ProfileRefused, match="does not show"):
        target_facts(changed(probed(), **details), TARGET)


@pytest.mark.parametrize(
    "details",
    [
        {"uname": "Linux"},
        {"uname": {"machine": 64}},
        {"libc": ["glibc"]},
        {"libc": {"name": "glibc", "version": 2.36}},
        {"implementation": 3},
        {"version_info": "3.12.1"},
        {"version_info": [3]},
        {"version_info": [3, True, 1]},
        {"version_info": [3, 12, "1", "final", 0]},
    ],
)
def test_malformed_details_are_refused(details: dict[str, Any]) -> None:
    with pytest.raises(ProfileRefused, match="Profile field"):
        target_facts(changed(probed(), **details), TARGET)


@pytest.mark.parametrize(
    ("info", "full"),
    [
        ([3, 12, 1, "final", 0], "3.12.1"),
        ([3, 12, 0, "candidate", 2], "3.12.0rc2"),
        ([3, 12, 0, "beta", 1], "3.12.0b1"),
        # The release level is needed to tell 3.12.0 from its previews.
        ([3, 12, 0], None),
        ([3, 12, 0, "candidate"], None),
        ([3, 12, 0, "beta", -1], None),
        ([3, 12, 0, ["final"]], None),
    ],
)
def test_full_version_needs_the_release_level(
    info: list[object], full: str | None
) -> None:
    facts = target_facts(changed(probed(), version_info=info), TARGET)
    assert facts.markers["python_version"] == "3.12"
    assert facts.markers.get("python_full_version") == full
    assert facts.files_decidable is (full is not None)


@pytest.mark.parametrize(
    "libc",
    [
        None,
        {"name": "unknown", "version": "2.36"},
        {"name": "glibc"},
        {"name": "glibc", "version": "abc"},
        {"name": "other", "version": "2.36"},
    ],
)
def test_missing_libc_leaves_file_choice_undecided(
    libc: dict[str, str] | None,
) -> None:
    facts = target_facts(changed(probed(), libc=libc), TARGET)
    assert facts.verified and not facts.files_decidable


def test_other_implementations_are_not_named_cpython() -> None:
    facts = target_facts(changed(probed(), implementation="pypy"), TARGET)
    for name in ("implementation_name", "platform_python_implementation"):
        assert evaluate_marker(f'{name} == "cpython"', facts) is None


@pytest.mark.parametrize("name", sorted(default_environment()))
def test_missing_facts_never_come_from_the_host(name: str) -> None:
    host = default_environment()[name]  # type: ignore[literal-required]
    marker = f'{name} == "{host}"'
    # The host would answer True here, and False to the opposite question.
    assert Marker(marker).evaluate() is True
    partial = TargetFacts({}, verified=True, files_decidable=True)
    assert evaluate_marker(marker, partial) is None
    assert evaluate_marker(f'{name} != "{host}"', partial) is None


def test_partial_profile_does_not_use_host_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = changed(
        probed(),
        uname={"system": "Linux", "machine": "aarch64"},
        version_info=[3, 12],
        implementation=None,
    )
    facts = target_facts(profile, TARGET)
    host = {
        "sys_platform": "win32",
        "platform_release": "host-kernel",
        "python_full_version": "3.12.0",
        "implementation_name": "pypy",
    }
    environment = {**default_environment(), **host}
    monkeypatch.setattr(
        packaging.markers, "default_environment", lambda: dict(environment)
    )
    marker = 'platform_release == "host-kernel"'
    assert Marker(marker).evaluate(dict(facts.markers)) is True
    assert evaluate_marker(marker, facts) is None
    assert evaluate_marker('python_full_version < "3.12.1"', facts) is None
    assert evaluate_marker('implementation_name == "pypy"', facts) is None
    # A recorded fact still wins over the host value.
    assert evaluate_marker(WINDOWS, facts) is False


@pytest.mark.parametrize(
    ("marker", "expected"),
    [
        (f"{LINUX} or {UNDECIDED}", True),
        (f"{UNDECIDED} or {LINUX}", True),
        (f"{WINDOWS} or {UNDECIDED}", None),
        (f"{WINDOWS} and {UNDECIDED}", False),
        (f"{UNDECIDED} and {WINDOWS}", False),
        (f"{LINUX} and {UNDECIDED}", None),
        (f"{UNDECIDED} or {UNDECIDED}", None),
        # "and" binds tighter than "or".
        (f"{LINUX} or {UNDECIDED} and {WINDOWS}", True),
        (f"({LINUX} or {UNDECIDED}) and {WINDOWS}", False),
        (f"({WINDOWS} or {UNDECIDED}) and {LINUX}", None),
        (f"(({WINDOWS} and {UNDECIDED}) or ({LINUX}))", True),
        ('python_version >= "3.10"', True),
        ('"3.9" > python_version', False),
        ('sys_platform in "linux darwin"', True),
        ('sys_platform not in "linux darwin"', False),
        # The value contains words and brackets of the marker syntax.
        ("sys_platform == 'x\") or (y'", False),
        ("sys_platform == 'win32\" or sys_platform == \"linux'", False),
        # There is no such comparison between plain texts.
        ('sys_platform ~= "linux"', None),
        ('"docs" in extras', None),
        # Only a name against a quoted value has a defined meaning.
        ("sys_platform == platform_release", None),
        ("platform_release == sys_platform", None),
        ("sys_platform == python_version", None),
        ('"linux" == "sys_platform"', None),
        (f"  {LINUX}  ", True),
    ],
)
def test_unknown_facts_follow_three_valued_logic(
    marker: str, expected: bool | None
) -> None:
    assert evaluate_marker(marker, FACTS) is expected


@pytest.mark.parametrize("machine", ["aarch64", "x86_64"])
@pytest.mark.parametrize("version", ["3.9", "3.12"])
def test_known_facts_agree_with_packaging(machine: str, version: str) -> None:
    environment = {
        **{name: "x" for name in default_environment()},
        "platform_machine": machine,
        "python_version": version,
        "sys_platform": "linux",
    }
    facts = TargetFacts(environment, verified=True, files_decidable=True)
    first, second, third = (
        'platform_machine == "aarch64"',
        'python_version >= "3.10"',
        'extra == "Fancy_Extra"',
    )
    for marker in (
        f"{first} and {second} or {third}",
        f"{first} and ({second} or {third})",
        f"{first} or {second} and {third}",
        f"({first} or {second}) and {third}",
        f"({first} or ({second} and ({third} or {WINDOWS})))",
    ):
        for extra in ("", "fancy-extra"):
            expected = Marker(marker).evaluate({**environment, "extra": extra})
            assert evaluate_marker(marker, facts, extra=extra) is expected


def test_requirements_for_other_platforms_are_dropped_with_their_dependencies() -> None:
    graph = graph_of(
        f"root==1\nonly-windows==1; {WINDOWS}\nonly-linux==1; {LINUX}\n",
        {
            "root": [f"shared<2; {WINDOWS}", "shared<3", f"shim; {WINDOWS}"],
            "shim": ["shared<1"],
            "shared": [],
            "only-windows": ["shared!=2.5", "deep"],
            "only-linux": [],
        },
    )
    # The dropped packages were the only ones with unknown dependencies.
    assert not graph.complete
    result = apply_facts(graph, FACTS)
    assert result.undecided == 0
    assert names(result.graph) == ["only-linux", "root", "shared"]
    assert [row.name for row in result.graph.manifest_rows] == ["only-linux", "root"]
    assert result.graph.which_constraints("shared").constraints == (("root", "<3"),)
    assert result.graph.complete
    assert apply_facts(result.graph, FACTS) == result


@pytest.mark.parametrize(
    ("value", "probed_value", "applies"),
    [
        (r'"kernel\\test"', r"kernel\test", True),
        (r'"kernel\\test"', "kernel\test", False),
        (r'"kernel\ntag"', "kernel-tag", False),
        (r'"kernel\x22tag"', 'kernel"tag', True),
        # packaging cannot turn a value with both quote characters into text.
        (r"""'both\x27and"'""", "both'and\"", True),
    ],
)
def test_escaped_marker_values_keep_their_meaning(
    value: str, probed_value: str, applies: bool
) -> None:
    line = f"child<2; platform_version == {value} and {LINUX}"
    graph = graph_of(f"root==1\n{line}\n", {"root": [line], "child": []})
    facts = TargetFacts(
        {**FACTS.markers, "platform_version": probed_value},
        verified=True,
        files_decidable=True,
    )
    result = apply_facts(graph, facts)
    assert result.undecided == 0
    assert ("child" in names(result.graph)) is applies
    assert len(result.graph.edges) == len(result.graph.manifest_rows) - 1 == applies


def test_a_comparison_of_two_names_keeps_the_requirement() -> None:
    requires = ["child<2; sys_platform == platform_release"]
    result = apply_facts(graph_of("root==1\n", {"root": requires}), FACTS)
    assert names(result.graph) == ["child", "root"]
    assert result.undecided == 1


def test_a_dropped_direct_line_can_remain_a_transitive_package() -> None:
    graph = graph_of(
        f"root==1\nshared==1; {WINDOWS}\n", {"root": ["shared"], "shared": []}
    )
    result = apply_facts(graph, FACTS).graph
    assert {node.name: node.direct for node in result.nodes} == {
        "root": True,
        "shared": False,
    }


def test_undecided_requirements_are_kept_with_everything_below_them() -> None:
    graph = graph_of(
        f"root==1\nmaybe-row==1; {UNDECIDED}\n",
        {
            "root": [f"maybe; {UNDECIDED}", f"never; {WINDOWS} and {UNDECIDED}"],
            "maybe": ["below<2"],
            "below": ["bottom<5"],
            "maybe-row": ["row-child"],
        },
    )
    result = apply_facts(graph, FACTS)
    assert result.undecided == 2
    assert names(result.graph) == [
        "below",
        "bottom",
        "maybe",
        "maybe-row",
        "root",
        "row-child",
    ]
    assert result.graph.which_constraints("bottom").constraints == (("below", "<5"),)


def test_without_a_profile_every_platform_requirement_is_kept() -> None:
    assert target_facts(None, TARGET) is UNKNOWN_FACTS
    assert not UNKNOWN_FACTS.verified and not UNKNOWN_FACTS.files_decidable
    graph = graph_of("root==1\n", {"root": [f"a; {WINDOWS}", f"b; {LINUX}", "c"]})
    result = apply_facts(graph, UNKNOWN_FACTS)
    assert result.graph == graph
    assert result.undecided == 2


def test_extras_count_only_when_requested() -> None:
    metadata = {
        "root": ["base", 'fast; extra == "speed-up"', 'docs; extra == "docs"'],
        "base": [],
        "fast": [],
        "docs": [],
    }
    plain = apply_facts(graph_of("root==1\n", metadata), FACTS)
    assert names(plain.graph) == ["base", "root"]
    # The extra is asked for in another spelling.
    asked = apply_facts(graph_of("root[Speed_Up]==1\n", metadata), FACTS)
    assert names(asked.graph) == ["base", "fast", "root"]
    assert plain.undecided == asked.undecided == 0


def test_extras_requested_by_dependencies_apply_whatever_the_order() -> None:
    metadata = {
        "a": ["shared"],
        # The second request arrives after "shared" was first visited.
        "b": ["c"],
        "c": ["shared[more]"],
        "d": [f"shared[never]; {WINDOWS}"],
        "shared": ['x; extra == "more"', 'y; extra == "never"', "shared[self]"],
        "x": [],
    }
    metadata["shared"].append('z; extra == "self"')
    graph = graph_of("a==1\nb==1\nd==1\n", metadata)
    kept = names(apply_facts(graph, FACTS).graph)
    assert {"x", "z"} <= set(kept) and "y" not in kept


def test_extra_combined_with_platform_facts() -> None:
    requires = [
        f'one; extra == "e" and {LINUX}',
        f'two; extra == "e" and {WINDOWS}',
        f'three; extra == "e" and {UNDECIDED}',
        f'four; extra == "other" and {UNDECIDED}',
    ]
    result = apply_facts(graph_of("root[e]==1\n", {"root": requires}), FACTS)
    assert names(result.graph) == ["one", "root", "three"]
    assert result.undecided == 1


def test_another_extra_does_not_settle_an_undecided_requirement() -> None:
    requires = [f'three<2; extra == "e" and {UNDECIDED}']
    result = apply_facts(graph_of("root[e,f]==1\n", {"root": requires}), FACTS)
    assert names(result.graph) == ["root", "three"]
    assert result.graph.which_constraints("three").constraints == (("root", "<2"),)
    assert result.undecided == 1


def test_ordinary_requirements_still_count_when_an_extra_is_requested() -> None:
    requires = ['plain; extra != "e"', 'more; extra == "e"']
    result = apply_facts(graph_of("root[e]==1\n", {"root": requires}), FACTS)
    assert names(result.graph) == ["more", "plain", "root"]


def test_an_edge_undecided_for_one_extra_can_be_decided_by_another() -> None:
    marker = f'{UNDECIDED} or extra == "e"'
    graph = graph_of("root[e]==1\n", {"root": [f"child; {marker}"], "child": []})
    result = apply_facts(graph, FACTS)
    assert names(result.graph) == ["child", "root"]
    assert result.undecided == 0


def test_dependency_loops_end_and_unreachable_loops_are_dropped() -> None:
    graph = graph_of(
        "root==1\n",
        {
            "root": ["a", f"x; {WINDOWS}"],
            "a": ["b[loop]"],
            "b": ['a[loop]; extra == "loop"'],
            "x": ["y"],
            "y": ["x"],
        },
    )
    assert names(apply_facts(graph, FACTS).graph) == ["a", "b", "root"]


def test_marker_evaluation_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = graph_of("root==1\n", {"root": [f"a; {LINUX}", f"b; {LINUX}"]})
    monkeypatch.setattr(search_profile, "MAX_EVALUATIONS", 2)
    apply_facts(graph, FACTS)
    monkeypatch.setattr(search_profile, "MAX_EVALUATIONS", 1)
    with pytest.raises(CapacityExceeded, match="Marker evaluation"):
        apply_facts(graph, FACTS)
