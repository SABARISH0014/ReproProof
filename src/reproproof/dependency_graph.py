"""Offline dependency attribution from manifest rows and supplied metadata."""

import json
from collections import Counter, defaultdict, deque
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from enum import StrEnum

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import InvalidName, canonicalize_name
from packaging.version import InvalidVersion, Version

from reproproof.adapters.python import (
    READ_LIMIT,
    REQUIREMENT_LIMIT,
    ROW_LIMIT,
    RequirementSource,
    parse_requirement,
    requirement_rows,
)
from reproproof.search_control import (
    BudgetExceeded,
    CapacityExceeded,
    Exhaustion,
    require_positive_count,
)
from reproproof.search_patch import DESTINATION, is_edit_allowlist
from reproproof.search_state import can_edit_requirement
from reproproof.search_trace import Action, Reason, SearchTrace

Metadata = Mapping[str, Mapping[str, Sequence[str]]]


class GraphErrorReason(StrEnum):
    INVALID_NAME = "invalid_name"
    INVALID_REQUIREMENT = "invalid_requirement"
    INVALID_SPECIFIER = "invalid_specifier"
    INVALID_VERSION = "invalid_version"
    INVALID_METADATA = "invalid_metadata"
    INVALID_ALLOWLIST = "invalid_allowlist"
    AMBIGUOUS_METADATA = "ambiguous_metadata"


class GraphInputError(ValueError):
    def __init__(
        self, reason: GraphErrorReason, *, line_number: int | None = None
    ) -> None:
        self.reason = reason
        self.line_number = line_number
        message = (
            reason.value
            if line_number is None
            else f"{reason.value} at line {line_number}"
        )
        super().__init__(message)


def _name(value: str, limit: int = REQUIREMENT_LIMIT) -> str:
    if not isinstance(value, str):
        raise GraphInputError(GraphErrorReason.INVALID_NAME)
    if len(value) > REQUIREMENT_LIMIT:
        raise CapacityExceeded("Dependency name limit reached")
    try:
        canonical = canonicalize_name(value, validate=True)
    except InvalidName:
        raise GraphInputError(GraphErrorReason.INVALID_NAME) from None
    if len(canonical) > limit:
        raise CapacityExceeded("Dependency name limit reached")
    return canonical


def _version(value: str) -> Version:
    if not isinstance(value, str):
        raise GraphInputError(GraphErrorReason.INVALID_VERSION)
    if len(value) > REQUIREMENT_LIMIT:
        raise CapacityExceeded("Dependency version limit reached")
    try:
        return Version(value)
    except InvalidVersion:
        raise GraphInputError(GraphErrorReason.INVALID_VERSION) from None


@dataclass(frozen=True)
class GraphLimits:
    max_nodes: int = ROW_LIMIT
    max_edges: int = ROW_LIMIT
    max_depth: int = ROW_LIMIT
    max_name_length: int = 255

    def __post_init__(self) -> None:
        for value in (
            self.max_nodes,
            self.max_edges,
            self.max_depth,
            self.max_name_length,
        ):
            require_positive_count(value)


@dataclass(frozen=True)
class Node:
    name: str
    direct: bool
    dependencies_known: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _name(self.name))


@dataclass(frozen=True)
class Edge:
    parent: str
    child: str
    specifier: str
    marker: str | None = None
    extras: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            len(self.specifier) > REQUIREMENT_LIMIT
            or (self.marker is not None and len(self.marker) > REQUIREMENT_LIMIT)
            or len(self.extras) > REQUIREMENT_LIMIT
        ):
            raise CapacityExceeded("Dependency requirement limit reached")
        try:
            specifier = str(SpecifierSet(self.specifier))
        except InvalidSpecifier:
            raise GraphInputError(GraphErrorReason.INVALID_SPECIFIER) from None
        object.__setattr__(self, "parent", _name(self.parent))
        object.__setattr__(self, "child", _name(self.child))
        object.__setattr__(self, "specifier", specifier)
        object.__setattr__(
            self, "extras", tuple(sorted({_name(extra) for extra in self.extras}))
        )


@dataclass(frozen=True)
class ManifestRow:
    name: str
    specifier: str
    marker: str | None
    extras: tuple[str, ...]
    source: RequirementSource
    editable: bool


class AttributionStatus(StrEnum):
    EDITABLE = "editable"
    NOT_EDITABLE = "not_editable"
    UNKNOWN_PACKAGE = "unknown_package"


@dataclass(frozen=True)
class Attribution:
    status: AttributionStatus
    complete: bool
    rows: tuple[ManifestRow, ...] = ()


Constraint = tuple[str | None, str]


@dataclass(frozen=True)
class ConstraintResult:
    constraints: tuple[Constraint, ...]
    complete: bool


@dataclass(frozen=True)
class DependencyGraph:
    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]
    manifest_rows: tuple[ManifestRow, ...]
    max_name_length: int

    @property
    def complete(self) -> bool:
        return all(node.dependencies_known for node in self.nodes)

    def __iter__(self) -> Iterator[Node]:
        return iter(self.nodes)

    def to_json(self) -> str:
        """Serialize the graph without manifest spelling or physical row positions."""
        return json.dumps(
            {
                "nodes": [asdict(node) for node in self.nodes],
                "edges": [asdict(edge) for edge in self.edges],
                "direct_requirements": sorted(
                    (
                        row.name,
                        row.specifier,
                        row.marker or "",
                        row.extras,
                        row.editable,
                    )
                    for row in self.manifest_rows
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    def _neighbors(self, *, reverse: bool = False) -> dict[str, list[str]]:
        neighbors: dict[str, set[str]] = defaultdict(set)
        for edge in self.edges:
            start, end = (
                (edge.child, edge.parent) if reverse else (edge.parent, edge.child)
            )
            neighbors[start].add(end)
        return {name: sorted(adjacent) for name, adjacent in neighbors.items()}

    def ancestors(self, package: str) -> tuple[str, ...]:
        """Return the direct declarations reachable over the known edges."""
        name = _name(package, self.max_name_length)
        reverse = self._neighbors(reverse=True)
        visited = {name}
        queue = deque([name])
        while queue:
            for parent in reverse.get(queue.popleft(), ()):
                if parent not in visited:
                    visited.add(parent)
                    queue.append(parent)
        return tuple(
            sorted({row.name for row in self.manifest_rows if row.name in visited})
        )

    def editable_roots(self, package: str) -> tuple[str, ...]:
        return tuple(row.name for row in self.attribute(package).rows)

    def attribute(self, package: str) -> Attribution:
        """Return the eligible manifest rows for a failing package."""
        name = _name(package, self.max_name_length)
        if not any(node.name == name for node in self.nodes):
            return Attribution(AttributionStatus.UNKNOWN_PACKAGE, self.complete)
        ancestors = set(self.ancestors(name))
        rows = tuple(
            row for row in self.manifest_rows if row.name in ancestors and row.editable
        )
        status = AttributionStatus.EDITABLE if rows else AttributionStatus.NOT_EDITABLE
        return Attribution(status, self.complete, rows)

    def shortest_path(self, root: str, package: str) -> tuple[str, ...] | None:
        start = _name(root, self.max_name_length)
        end = _name(package, self.max_name_length)
        names = {node.name for node in self.nodes}
        if start not in names or end not in names:
            return None
        neighbors = self._neighbors()
        previous: dict[str, str | None] = {start: None}
        queue = deque([start])
        while queue and end not in previous:
            current = queue.popleft()
            for child in neighbors.get(current, ()):
                if child not in previous:
                    previous[child] = current
                    queue.append(child)
        if end not in previous:
            return None
        path = []
        step: str | None = end
        while step is not None:
            path.append(step)
            step = previous[step]
        return tuple(reversed(path))

    def which_constraints(self, package: str) -> ConstraintResult:
        """Return the direct specifiers first (parent None), then parent constraints."""
        name = _name(package, self.max_name_length)
        direct = sorted(
            {row.specifier for row in self.manifest_rows if row.name == name}
        )
        incoming = sorted(
            {(edge.parent, edge.specifier) for edge in self.edges if edge.child == name}
        )
        constraints = tuple((None, specifier) for specifier in direct) + tuple(incoming)
        return ConstraintResult(constraints, self.complete)

    def satisfies(
        self, package: str, version: str, *, prereleases: bool = False
    ) -> bool:
        """Check known constraints only, including those with unevaluated markers."""
        proposed = _version(version)
        result = self.which_constraints(package)
        if proposed.is_prerelease and not prereleases:
            return False
        return all(
            SpecifierSet(specifier).contains(proposed, prereleases=prereleases)
            for _, specifier in result.constraints
        )


def _parse(text: str | None, *, line_number: int | None = None) -> Requirement:
    if text is not None and len(text) > REQUIREMENT_LIMIT:
        raise CapacityExceeded("Dependency requirement limit reached")
    parsed = parse_requirement(text, "runtime") if text is not None else None
    if parsed is None:
        raise GraphInputError(
            GraphErrorReason.INVALID_REQUIREMENT, line_number=line_number
        )
    constraint = "" if parsed.constraint == "*" else parsed.constraint
    try:
        return Requirement(parsed.name + constraint)
    except InvalidRequirement:
        raise GraphInputError(
            GraphErrorReason.INVALID_REQUIREMENT, line_number=line_number
        ) from None


def _marker_text(requirement: Requirement, text: str | None) -> str | None:
    if requirement.marker is None:
        return None
    original = (text or "").partition(";")[2].strip()
    # str(Marker) does not restore escapes, so it could be read back differently.
    return original if "\\" in original else str(requirement.marker)


def _metadata_index[T](entries: Mapping[str, T], limits: GraphLimits) -> dict[str, T]:
    if not isinstance(entries, Mapping):
        raise GraphInputError(GraphErrorReason.INVALID_METADATA)
    if len(entries) > limits.max_nodes:
        raise CapacityExceeded("Dependency metadata name limit reached")
    normalized = {}
    for name, value in entries.items():
        key = _name(name, limits.max_name_length)
        if key in normalized:
            raise GraphInputError(GraphErrorReason.AMBIGUOUS_METADATA)
        normalized[key] = value
    return normalized


def _validate_releases(metadata: Metadata) -> None:
    # This caps validation of supplied data independently of the traversal
    # budget, which charges the raw edges of selected, reachable releases.
    remaining = READ_LIMIT
    for releases in metadata.values():
        if not isinstance(releases, Mapping):
            raise GraphInputError(GraphErrorReason.INVALID_METADATA)
        remaining -= len(releases)
        if remaining < 0:
            raise CapacityExceeded("Dependency metadata validation limit reached")
        for version, requires in releases.items():
            _version(version)
            if not isinstance(requires, Sequence) or isinstance(
                requires, (str, bytes, bytearray)
            ):
                raise GraphInputError(GraphErrorReason.INVALID_REQUIREMENT)
            remaining -= len(requires)
            if remaining < 0:
                raise CapacityExceeded("Dependency metadata validation limit reached")
            if any(not isinstance(text, str) for text in requires):
                raise GraphInputError(GraphErrorReason.INVALID_REQUIREMENT)


def _manifest_rows(
    manifest: str, *, allow_replacement: bool, limits: GraphLimits
) -> tuple[ManifestRow, ...]:
    if len(manifest) > READ_LIMIT or len(manifest.encode("utf-8")) > READ_LIMIT:
        raise CapacityExceeded("Dependency manifest size limit reached")
    rows = []
    for index, (source, text, _) in enumerate(requirement_rows(manifest), 1):
        if index > ROW_LIMIT:
            raise CapacityExceeded("Dependency manifest row limit reached")
        req = _parse(text, line_number=source.line_number)
        rows.append(
            ManifestRow(
                _name(req.name, limits.max_name_length),
                str(req.specifier),
                _marker_text(req, text),
                tuple(sorted({_name(extra) for extra in req.extras})),
                source,
                allow_replacement and can_edit_requirement(source.text),
            )
        )
    counts = Counter(row.name for row in rows)
    return tuple(
        replace(row, editable=False) if counts[row.name] > 1 else row
        for row in sorted(
            rows, key=lambda item: (item.name, item.source.line_number or 0)
        )
    )


def build_graph(
    manifest: str,
    metadata: Metadata,
    *,
    selected_versions: Mapping[str, str] | None = None,
    allowed_edits: Collection[str] = (),
    manifest_path: str = DESTINATION,
    limits: GraphLimits = GraphLimits(),
) -> DependencyGraph:
    """Expand only the exact metadata versions selected by the caller."""
    if not is_edit_allowlist(allowed_edits):
        raise GraphInputError(GraphErrorReason.INVALID_ALLOWLIST)
    releases = _metadata_index(metadata, limits)
    versions = _metadata_index(
        {} if selected_versions is None else selected_versions, limits
    )
    _validate_releases(releases)
    for selected_version in versions.values():
        _version(selected_version)
    rows = _manifest_rows(
        manifest,
        allow_replacement=manifest_path == DESTINATION
        and manifest_path in allowed_edits,
        limits=limits,
    )
    roots = {row.name for row in rows}
    if len(roots) > limits.max_nodes:
        raise CapacityExceeded("Dependency node limit reached")
    depths = dict.fromkeys(roots, 0)
    queue = deque(sorted(roots))
    nodes = {}
    edges: set[Edge] = set()
    remaining = limits.max_edges
    while queue:
        parent = queue.popleft()
        version = versions.get(parent)
        requires = (
            releases.get(parent, {}).get(version) if version is not None else None
        )
        nodes[parent] = Node(parent, parent in roots, requires is not None)
        if requires is None:
            continue
        if len(requires) > remaining:
            raise CapacityExceeded("Dependency edge limit reached")
        remaining -= len(requires)
        children = set()
        for text in requires:
            req = _parse(text)
            child = _name(req.name, limits.max_name_length)
            edges.add(
                Edge(
                    parent,
                    child,
                    str(req.specifier),
                    _marker_text(req, text),
                    tuple(req.extras),
                )
            )
            children.add(child)
        for child in sorted(children):
            if child in depths:
                continue
            depth = depths[parent] + 1
            if depth > limits.max_depth:
                raise BudgetExceeded(Exhaustion.DEPTH)
            if len(depths) >= limits.max_nodes:
                raise CapacityExceeded("Dependency node limit reached")
            depths[child] = depth
            queue.append(child)
    return DependencyGraph(
        tuple(nodes[name] for name in sorted(nodes)),
        tuple(
            sorted(
                edges,
                key=lambda edge: (
                    edge.parent,
                    edge.child,
                    edge.specifier,
                    edge.marker or "",
                    edge.extras,
                ),
            )
        ),
        rows,
        limits.max_name_length,
    )


def record_attribution(trace: SearchTrace, attribution: Attribution) -> None:
    """Record only the status, row count, and completeness flag."""
    detail = (
        f"dependency attribution {attribution.status.value}, "
        f"{len(attribution.rows)} rows, complete={str(attribution.complete).lower()}"
    )
    if attribution.status is AttributionStatus.EDITABLE:
        trace.append(Action.SELECTED, Reason.CONSTRAINT, detail)
    else:
        trace.append(Action.SKIPPED, Reason.NOT_ALLOWED, detail)
