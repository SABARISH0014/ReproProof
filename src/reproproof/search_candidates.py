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
from reproproof.python_index import INDEX_TIMEOUT, IndexClient, Release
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
    # The index gave no answer about another package that the strategy asked for.
    index_failed: bool = False

    @property
    def target_verified(self) -> bool:
        return UnknownData.TARGET_PROFILE not in self.unknown

    def for_execution(self) -> tuple[Candidate, ...]:
        """Return the candidates only if they were chosen for a probed target."""
        if not self.target_verified:
            raise UnverifiedTarget("A probed target profile is required")
        return self.candidates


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


def generate_candidates(
    targets: RepairTargets,
    graph: DependencyGraph,
    index: IndexClient,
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
    """Propose replacement pins, nearest first for each package.

    Packages alternate: every package's nearest release comes before any
    package's second nearest. An index failure is raised, never reported as
    an empty result. A profile of another target is refused before any index
    request. Pass the graph from apply_facts to repair_targets as well, so that
    requirements that do not apply on the target are not blamed.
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
    if len(pins) > max_packages:
        raise CapacityExceeded("Candidate package limit reached")
    if pins:
        # Refuse an unsupported target before any index request.
        select_versions((), pins[0][1], target)

    ranked: list[tuple[int, str, Candidate]] = []
    rule = WHEEL_RULE if wheel_only else RELEASE_RULE
    scope = "complete" if graph.complete else "unknown"
    verified = "verified" if facts.verified else "unverified"
    for row, pin in pins:
        remaining = _time_left(deadline, now)
        releases = index.releases(row.name, timeout=min(INDEX_TIMEOUT, remaining))
        _time_left(deadline, now)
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
        )
        _time_left(deadline, now)
        for rank, version in enumerate(versions):
            edit = ConstraintEdit(row.name, row.specifier, f"=={version}", rule)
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
            _time_left(deadline, now)
            candidate = Candidate(SearchState((edit,)), "rule", rule, (wheel,))
            ranked.append((rank, row.name, candidate))
        if trace is not None:
            trace.append(
                Action.GENERATED if versions else Action.SKIPPED,
                Reason.RULE if versions else Reason.CONSTRAINT,
                f"{len(versions)} candidates, {len(releases) - len(allowed)} releases "
                f"excluded, other requirements {scope}, "
                f"candidate dependencies unknown, target {verified}, "
                f"{applicable.undecided} undecided markers",
            )
    # merge_candidates sorts by state key and would lose the nearest-first order.
    ranked.sort(key=lambda item: item[:2])
    return CandidateBatch(
        tuple(candidate for _, _, candidate in ranked),
        unknown_data(applicable, facts),
    )
