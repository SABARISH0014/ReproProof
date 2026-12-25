"""Limit a dependency graph to what applies on a probed target."""

import re
from collections import defaultdict, deque
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from packaging.markers import Marker, UndefinedComparison, UndefinedEnvironmentName

from reproproof.adapters.python import MARKER_ATOM
from reproproof.contracts import EnvironmentProfile, TargetSpec
from reproproof.dependency_graph import DependencyGraph, Edge
from reproproof.environment import CPU, OS, _decode_probe
from reproproof.search_control import CapacityExceeded

MAX_EVALUATIONS = 100_000
LIBC_VERSION = re.compile(r"\d{1,5}\.\d{1,5}(?:\.|\Z)", re.ASCII)
RELEASE_LEVELS = {"alpha": "a", "beta": "b", "candidate": "rc"}
TOKEN = re.compile(
    rf"\s*(?:(?P<open>\()|(?P<close>\))|(?P<word>and|or)\b|(?P<atom>{MARKER_ATOM.pattern}))"
)

# True, False, or None when the target facts do not decide it.
Truth = bool | None


class ProfileRefused(ValueError):
    """The profile does not describe the requested target."""


@dataclass(frozen=True)
class TargetFacts:
    """Marker values probed on the target. A missing name is an unknown fact."""

    markers: Mapping[str, str]
    # Whether a probed profile of this target was supplied.
    verified: bool
    # Whether libc and the exact Python version are known, for choosing files.
    files_decidable: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "markers", MappingProxyType(dict(self.markers)))


UNKNOWN_FACTS = TargetFacts({}, verified=False, files_decidable=False)


def _canonical_cpu(target: TargetSpec) -> TargetSpec:
    cpu = CPU.get(target.cpu.lower(), target.cpu)
    return target.model_copy(update={"cpu": cpu})


def _known(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key, "unknown")
    if not isinstance(value, str):
        raise ProfileRefused(f"Profile field {key} is not text")
    return None if value in ("", "unknown") else value


def _section(data: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ProfileRefused(f"Profile field {key} is not an object")
    return value


def _python_versions(data: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Return the short and the full version, each None when not recorded."""
    info = data.get("version_info", "unknown")
    if info == "unknown":
        return None, None
    if (
        not isinstance(info, list)
        or len(info) < 2
        or any(type(part) is not int or part < 0 for part in info[:3])
    ):
        raise ProfileRefused("Profile field version_info is not a version")
    short = f"{info[0]}.{info[1]}"
    if len(info) < 4:
        return short, None
    full = f"{short}.{info[2]}"
    if info[3] == "final":
        return short, full
    level = RELEASE_LEVELS.get(info[3]) if isinstance(info[3], str) else None
    if level is None or len(info) < 5 or type(info[4]) is not int or info[4] < 0:
        return short, None
    return short, f"{full}{level}{info[4]}"


def target_facts(profile: EnvironmentProfile | None, target: TargetSpec) -> TargetFacts:
    """Read marker values from a probed profile of this target.

    CPU aliases are equal only when matching the profile to the target. Marker
    values keep the probed spelling, as pip on the target would see them.
    """
    if profile is None:
        return UNKNOWN_FACTS
    wanted, observed = _canonical_cpu(target), _canonical_cpu(profile.observed)
    if _canonical_cpu(profile.requested) != wanted or not wanted.accepts(observed):
        raise ProfileRefused("The profile describes a different target")
    if profile.execution == "unknown" or any(
        item.verdict != "supports" or not _canonical_cpu(item.target).accepts(observed)
        for item in profile.provenance
    ):
        raise ProfileRefused("The probe evidence does not confirm the target")
    # The file selector reads the first record, so a second could disagree unseen.
    probes = [item for item in profile.provenance if item.source == "docker"]
    if len(probes) != 1:
        raise ProfileRefused("Expected exactly one container probe record")
    try:
        data = _decode_probe(probes[0].reference.encode())
    except (TypeError, ValueError, RecursionError):
        raise ProfileRefused("The probe evidence is not readable") from None

    uname, libc = _section(data, "uname"), _section(data, "libc")
    system, machine = _known(uname, "system"), _known(uname, "machine")
    implementation = _known(data, "implementation")
    short, full = _python_versions(data)
    # A verdict alone proves nothing: the record must hold the facts behind it.
    if None in (system, machine, short) or (
        OS.get(str(system).lower()) != observed.os
        or CPU.get(str(machine).lower()) != observed.cpu
        or f"python {short}" != observed.runtime
    ):
        raise ProfileRefused("The probe evidence does not show the observed target")

    cpython = implementation is not None and implementation.lower() == "cpython"
    linux = system == "Linux"
    values = {
        "platform_system": system,
        "platform_machine": machine,
        "platform_release": _known(uname, "release"),
        "platform_version": _known(uname, "version"),
        # Python on Linux always reports these two names.
        "sys_platform": "linux" if linux else None,
        "os_name": "posix" if linux else None,
        "python_version": short,
        "python_full_version": full,
        "implementation_name": "cpython" if cpython else None,
        "platform_python_implementation": "CPython" if cpython else None,
        "implementation_version": full if cpython else None,
    }
    # The file selector reads only these two names and a numeric version.
    libc_known = (_known(libc, "name") or "").lower() in ("glibc", "musl") and bool(
        LIBC_VERSION.match(_known(libc, "version") or "")
    )
    return TargetFacts(
        {name: value for name, value in values.items() if value is not None},
        verified=True,
        files_decidable=libc_known and full is not None,
    )


def _all(values: Collection[Truth]) -> Truth:
    if False in values:
        return False
    return None if None in values else True


def _any(values: Collection[Truth]) -> Truth:
    if True in values:
        return True
    return None if None in values else False


def _atom(text: str, environment: Mapping[str, str]) -> Truth:
    if (text[0] in "'\"") == (text[-1] in "'\""):
        # Only a name against a quoted value has a defined meaning. packaging
        # would read the second of two names as plain text.
        return None
    try:
        # Unlike evaluate(), this never fills a missing name from the host.
        return Marker(text).evaluate_prepared(environment)
    except (UndefinedEnvironmentName, UndefinedComparison):
        return None


def evaluate_marker(marker: str, facts: TargetFacts, *, extra: str = "") -> Truth:
    """Evaluate a marker for the target, or return None if it is undecided."""
    environment = {**facts.markers, "extra": extra}
    Marker(marker)  # Refuses invalid syntax.
    # The original text is split, because str(Marker) does not restore escapes.
    text = marker.strip()
    # Each open parenthesis holds alternatives ("or") of conjunctions ("and").
    levels: list[list[list[Truth]]] = [[[]]]
    position = 0
    while position < len(text):
        token = TOKEN.match(text, position)
        if token is None:
            return None
        position = token.end()
        if token["open"]:
            levels.append([[]])
        elif token["close"]:
            if len(levels) == 1:
                return None
            inner = levels.pop()
            levels[-1][-1].append(_any([_all(group) for group in inner]))
        elif token["word"] == "or":
            levels[-1].append([])
        elif token["atom"]:
            levels[-1][-1].append(_atom(token["atom"], environment))
    if len(levels) != 1 or not all(levels[0]):
        return None
    return _any([_all(group) for group in levels[0]])


@dataclass(frozen=True)
class ApplicableGraph:
    graph: DependencyGraph
    # Requirements kept because the target facts do not decide their marker.
    undecided: int


def apply_facts(
    graph: DependencyGraph,
    facts: TargetFacts,
    *,
    check_time: Callable[[], object] = lambda: None,
) -> ApplicableGraph:
    """Drop requirements that do not apply on the target.

    Packages needed only through them are dropped too. An undecided
    requirement is kept, with everything reachable through it. A package's
    optional dependencies count only if a kept requirement asks for that extra.
    `check_time` runs before each new evaluation and may raise to stop the work.
    """
    known: dict[tuple[str, str], Truth] = {}
    evaluations = 0

    def truth(marker: str | None, extra: str) -> Truth:
        nonlocal evaluations
        if marker is None:
            return True
        evaluations += 1
        if evaluations > MAX_EVALUATIONS:
            raise CapacityExceeded("Marker evaluation limit reached")
        key = (marker, extra)
        if key not in known:
            check_time()
            known[key] = evaluate_marker(marker, facts, extra=extra)
        return known[key]

    outgoing: dict[str, list[Edge]] = defaultdict(list)
    for edge in graph.edges:
        outgoing[edge.parent].append(edge)
    requested: dict[str, set[str]] = {}
    queue: deque[tuple[str, str]] = deque()

    def request(package: str, extras: Iterable[str]) -> None:
        # The empty extra stands for the package's ordinary requirements.
        for extra in ("", *extras):
            if extra not in requested.setdefault(package, set()):
                requested[package].add(extra)
                queue.append((package, extra))

    row_truths = [truth(row.marker, "") for row in graph.manifest_rows]
    rows = tuple(
        row
        for row, value in zip(graph.manifest_rows, row_truths, strict=True)
        if value is not False
    )
    for row in rows:
        request(row.name, row.extras)
    edge_truths: dict[Edge, Truth] = {}
    while queue:
        parent, extra = queue.popleft()
        for edge in outgoing.get(parent, ()):
            before = edge_truths.get(edge, False)
            if before is True:
                continue
            after = _any((before, truth(edge.marker, extra)))
            edge_truths[edge] = after
            if before is False and after is not False:
                request(edge.child, edge.extras)

    roots = {row.name for row in rows}
    kept = replace(
        graph,
        nodes=tuple(
            replace(node, direct=node.name in roots)
            for node in graph.nodes
            if node.name in requested
        ),
        edges=tuple(
            edge for edge in graph.edges if edge_truths.get(edge, False) is not False
        ),
        manifest_rows=rows,
    )
    undecided = [*row_truths, *edge_truths.values()].count(None)
    return ApplicableGraph(kept, undecided)
