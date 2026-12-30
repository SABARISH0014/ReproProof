"""Ordered single-pin search candidates from repair targets and index releases."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic

from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from reproproof.classifier import FailureCategory
from reproproof.contracts import EnvironmentProfile, TargetSpec
from reproproof.dependency_graph import DependencyGraph, ManifestRow
from reproproof.failure_targets import RepairTargets, TargetStatus
from reproproof.python_candidates import STABLE, _version, select_versions
from reproproof.python_index import (
    IndexClient,
    IndexErrorResponse,
    JobIndex,
    Release,
)
from reproproof.search_control import (
    BudgetExceeded,
    CapacityExceeded,
    Exhaustion,
    require_positive_count,
)
from reproproof.search_profile import (
    ApplicableGraph,
    TargetFacts,
    apply_facts,
    target_facts,
)
from reproproof.search_state import ConstraintEdit, SearchState
from reproproof.search_structures import Candidate, WheelStatus
from reproproof.search_trace import Action, Reason, SearchTrace

MAX_PACKAGES = 8
# All places of the list that every search gets for one failure. It is the size of the first
# batch since Day 14, and was fixed before anybody knew which version repairs which case.
SHARED_PLACES = 18
WHEEL_RULE = "python.nearest-wheel"
RELEASE_RULE = "python.nearest-release"
PIN = re.compile(r"==([^=*,]+)")


class UnknownData(StrEnum):
    """What the candidates were not checked against."""

    # Some package's dependencies are unknown, so it may restrict the version.
    OTHER_REQUIREMENTS = "other_requirements"
    # The index does not list the dependencies of the proposed version.
    CANDIDATE_DEPENDENCIES = "candidate_dependencies"
    # The graph holds only supplied metadata. It is not resolved on the target,
    # so packages needed only there may be missing.
    TARGET_ONLY_PACKAGES = "target_only_packages"
    # No probed profile was supplied, so no target fact is known.
    TARGET_PROFILE = "target_profile"
    # The libc or exact Python version is unknown, so usable files may be left out.
    TARGET_FILES = "target_files"
    # Some requirements are kept although their markers could not be decided.
    MARKERS = "markers"


class UnverifiedTarget(ValueError):
    """The candidates were chosen without a probed profile of the target."""


@dataclass(frozen=True)
class CandidateBatch:
    """Candidates in the order to try them. None is known to be compatible."""

    candidates: tuple[Candidate, ...]
    unknown: tuple[UnknownData, ...]
    # The index gave no answer about another package that the failure names.
    index_failed: bool = False

    @property
    def target_verified(self) -> bool:
        return UnknownData.TARGET_PROFILE not in self.unknown

    def for_execution(self) -> tuple[Candidate, ...]:
        """Return the candidates only if they were chosen for a probed target."""
        if not self.target_verified:
            raise UnverifiedTarget("A probed target profile is required")
        return self.candidates


@dataclass(frozen=True)
class PackageVersions:
    """The part of the shared list for one package."""

    row: ManifestRow
    pin: str
    # Nearest first, with the kind of file that would be installed.
    versions: tuple[tuple[str, WheelStatus], ...]
    # Installable, but the list had no place left.
    left_out: frozenset[str]
    listed: frozenset[str]
    # Refused by a known requirement of another package.
    excluded: frozenset[str]


@dataclass(frozen=True)
class SharedList:
    """The versions that a search may try after one failure. Every search gets the same."""

    packages: tuple[PackageVersions, ...]
    # The package and version of each place, the nearest of each package in turn.
    order: tuple[tuple[str, str], ...]
    # Packages about which the index gave no answer.
    missing: tuple[str, ...]
    unknown: tuple[UnknownData, ...]


def _pin(row: ManifestRow) -> str | None:
    match = PIN.fullmatch(row.specifier)
    if not row.editable or match is None or not STABLE.fullmatch(match[1]):
        return None
    return match[1]


def _allowed_releases(
    package: str, releases: tuple[Release, ...], graph: DependencyGraph
) -> tuple[Release, ...]:
    """Drop releases that break a known requirement of another package."""
    # The manifest's own pin (parent None) is what the edit replaces.
    known = [
        SpecifierSet(specifier)
        for parent, specifier in graph.which_constraints(package).constraints
        if parent is not None and parent != package
    ]
    allowed = []
    for release in releases:
        try:
            version = Version(release.version)
        except InvalidVersion:
            continue
        # The selector applies the pre-release policy.
        if all(item.contains(version, prereleases=True) for item in known):
            allowed.append(release)
    return tuple(allowed)


def unknown_data(
    applicable: ApplicableGraph, facts: TargetFacts
) -> tuple[UnknownData, ...]:
    """Say what candidates for this graph and target are not checked against."""
    unchecked = {
        UnknownData.OTHER_REQUIREMENTS: not applicable.graph.complete,
        UnknownData.CANDIDATE_DEPENDENCIES: True,
        UnknownData.TARGET_ONLY_PACKAGES: True,
        UnknownData.TARGET_PROFILE: not facts.verified,
        UnknownData.TARGET_FILES: not facts.files_decidable,
        UnknownData.MARKERS: applicable.undecided > 0,
    }
    return tuple(item for item, applies in unchecked.items() if applies)


def _time_left(deadline: float, now: Callable[[], float]) -> float:
    remaining = deadline - now()
    if not remaining > 0:
        raise BudgetExceeded(Exhaustion.TIME)
    return remaining


def shared_versions(
    targets: RepairTargets,
    graph: DependencyGraph,
    index: IndexClient | JobIndex,
    target: TargetSpec,
    *,
    category: FailureCategory,
    timeout: float,
    profile: EnvironmentProfile | None = None,
    wheel_only: bool = True,
    max_packages: int = MAX_PACKAGES,
    trace: SearchTrace | None = None,
    now: Callable[[], float] = monotonic,
) -> SharedList:
    """List the nearest installable versions of the packages that the failure names.

    The rules, the tools of the AI and the hybrid search all use this list, and nothing
    else. It is cut once, here: every package's nearest version comes before any package's
    second nearest. An index failure is raised if no package got an answer, and
    otherwise recorded in `missing`, so that it never looks like an empty result.
    """
    require_positive_count(max_packages)
    if max_packages > MAX_PACKAGES:
        raise ValueError(f"max_packages cannot exceed {MAX_PACKAGES}")
    if not set(targets.rows) <= set(graph.manifest_rows):
        raise ValueError("Repair targets do not belong to this graph")
    deadline = now() + timeout
    facts = target_facts(profile, target)
    applicable = apply_facts(graph, facts, check_time=lambda: _time_left(deadline, now))
    graph = applicable.graph
    pins: list[tuple[ManifestRow, str]] = []
    if targets.status is TargetStatus.TARGETS_FOUND:
        for row in sorted(set(targets.rows), key=lambda item: item.name):
            pin = _pin(row)
            if pin is not None:
                pins.append((row, pin))
            elif trace is not None:
                trace.append(
                    Action.SKIPPED, Reason.NOT_ALLOWED, "requirement is not a plain pin"
                )
    # Every named line counts, also one that cannot be changed.
    if len({row.name for row in targets.rows}) > max_packages:
        raise CapacityExceeded("Candidate package limit reached")
    if pins:
        # Refuse an unsupported target before any index request.
        select_versions((), pins[0][1], target)

    missing: list[str] = []
    try:
        return _list_versions(
            pins,
            missing,
            applicable,
            JobIndex.of(index),
            target,
            facts=facts,
            category=category,
            profile=profile,
            wheel_only=wheel_only,
            trace=trace,
            time_left=lambda: _time_left(deadline, now),
        )
    except BudgetExceeded as error:
        # The end of the time must not hide what is already known about the index.
        error.index_failed = bool(missing)
        raise


def _list_versions(
    pins: list[tuple[ManifestRow, str]],
    missing: list[str],
    applicable: ApplicableGraph,
    index: JobIndex,
    target: TargetSpec,
    *,
    facts: TargetFacts,
    category: FailureCategory,
    profile: EnvironmentProfile | None,
    wheel_only: bool,
    trace: SearchTrace | None,
    time_left: Callable[[], float],
) -> SharedList:
    """Ask the index and choose. `missing` gets each package without an answer at once."""
    graph = applicable.graph
    found: list[tuple[ManifestRow, str, tuple[Release, ...], tuple[Release, ...]]] = []
    ranked: list[tuple[int, str, str]] = []
    for row, pin in pins:
        try:
            releases = index.ask(row.name, time_left)
        except IndexErrorResponse:
            missing.append(row.name)
            continue
        time_left()
        # Filter before selecting, so refused releases do not use up the limit.
        allowed = _allowed_releases(row.name, releases, graph)
        versions = select_versions(
            allowed,
            pin,
            target,
            # A wheel may also avoid a failing source build.
            platform_failure=category in ("platform", "build"),
            profile=profile,
            wheel_only=wheel_only,
            limit=None,
        )
        time_left()
        found.append((row, pin, releases, allowed))
        ranked += [(rank, row.name, version) for rank, version in enumerate(versions)]
    if missing and not found:
        raise IndexErrorResponse("The package index request failed")
    ranked.sort(key=lambda item: item[:2])
    order = tuple((name, version) for _, name, version in ranked[:SHARED_PLACES])

    scope = "complete" if graph.complete else "unknown"
    verified = "verified" if facts.verified else "unverified"
    packages = []
    for row, pin, releases, allowed in found:
        kept = []
        for name, version in order:
            if name != row.name:
                continue
            if not facts.files_decidable:
                # The missing facts could rule this wheel out or allow another.
                wheel = WheelStatus.UNKNOWN
            elif wheel_only or select_versions(
                # A pin on 2.1 also installs files listed under 2.1.0.
                tuple(
                    release
                    for release in allowed
                    if _version(release.version) == _version(version)
                ),
                pin,
                target,
                profile=profile,
                wheel_only=True,
            ):
                wheel = WheelStatus.WHEEL
            else:
                wheel = WheelStatus.SOURCE
            time_left()
            kept.append((version, wheel))
        left_out = frozenset(
            version for _, name, version in ranked[SHARED_PLACES:] if name == row.name
        )
        listed = frozenset(release.version for release in releases)
        excluded = listed - {release.version for release in allowed}
        packages.append(
            PackageVersions(row, pin, tuple(kept), left_out, listed, excluded)
        )
        if trace is not None:
            trace.append(
                Action.GENERATED if kept else Action.SKIPPED,
                Reason.RULE if kept else Reason.CONSTRAINT,
                f"{len(kept)} candidates, {len(releases) - len(allowed)} releases "
                f"excluded, other requirements {scope}, "
                f"candidate dependencies unknown, target {verified}, "
                f"{applicable.undecided} undecided markers",
            )
            if left_out:
                trace.append(
                    Action.SKIPPED,
                    Reason.BUDGET,
                    f"{len(left_out)} versions had no place in the shared list",
                )
    return SharedList(
        tuple(packages), order, tuple(missing), unknown_data(applicable, facts)
    )


def generate_candidates(
    targets: RepairTargets,
    graph: DependencyGraph,
    index: IndexClient | JobIndex,
    target: TargetSpec,
    *,
    category: FailureCategory,
    timeout: float,
    profile: EnvironmentProfile | None = None,
    wheel_only: bool = True,
    max_packages: int = MAX_PACKAGES,
    trace: SearchTrace | None = None,
    now: Callable[[], float] = monotonic,
) -> CandidateBatch:
    """Propose every version of the shared list, in its order. This is the rule search.

    A profile of another target is refused before any index request. Pass the graph from
    apply_facts to repair_targets as well, so that requirements that do not apply on the
    target are not blamed.
    """
    shared = shared_versions(
        targets,
        graph,
        index,
        target,
        category=category,
        timeout=timeout,
        profile=profile,
        wheel_only=wheel_only,
        max_packages=max_packages,
        trace=trace,
        now=now,
    )
    rule = WHEEL_RULE if wheel_only else RELEASE_RULE
    rows = {item.row.name: item.row for item in shared.packages}
    wheels = {
        (item.row.name, version): wheel
        for item in shared.packages
        for version, wheel in item.versions
    }
    # merge_candidates sorts by state key and would lose the nearest-first order.
    return CandidateBatch(
        tuple(
            Candidate(
                SearchState(
                    (ConstraintEdit(name, rows[name].specifier, f"=={version}", rule),)
                ),
                "rule",
                rule,
                (wheels[name, version],),
            )
            for name, version in shared.order
        ),
        shared.unknown,
        bool(shared.missing),
    )
