"""Static Python version constraints from the existing manifest parser."""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from reproproof.adapters.python import PythonAdapter, RequirementSource
from reproproof.interfaces import Manifest
from reproproof.search_state import can_edit_requirement, normalize_constraint


@dataclass(frozen=True)
class PythonConstraint:
    package: str
    specifier: str
    origin: Literal["direct", "transitive"]
    editable: bool = False

    def __post_init__(self) -> None:
        if self.origin not in ("direct", "transitive") or (
            self.origin == "transitive" and self.editable
        ):
            raise ValueError("Only direct constraints can be editable")
        object.__setattr__(
            self, "package", canonicalize_name(self.package, validate=True)
        )
        object.__setattr__(self, "specifier", normalize_constraint(self.specifier))


@dataclass(frozen=True)
class ManifestConstraints:
    constraints: tuple[PythonConstraint, ...]
    unsupported: tuple[RequirementSource, ...]


def parse_manifest(
    project: Path, manifest: Manifest, allowed_edits: Collection[str]
) -> ManifestConstraints:
    parsed = PythonAdapter().parse(project, manifest)
    constraints = []
    unsupported = list(parsed.unsupported)
    for dependency, source in zip(
        parsed.graph.dependencies, parsed.requirements, strict=True
    ):
        text = dependency.name
        if dependency.constraint != "*":
            text += dependency.constraint
        try:
            requirement = Requirement(text)
        except InvalidRequirement:
            unsupported.append(source)
            continue
        if requirement.marker is not None:
            # Platform-specific applicability belongs to the search caller.
            unsupported.append(source)
            continue
        constraints.append(
            PythonConstraint(
                requirement.name,
                str(requirement.specifier),
                "direct",
                editable=(
                    manifest.path == "requirements.txt"
                    and manifest.path in allowed_edits
                    and can_edit_requirement(source.text)
                ),
            )
        )
    return ManifestConstraints(tuple(constraints), tuple(unsupported))


def intersect(
    package: str,
    constraints: Iterable[PythonConstraint],
    *,
    prereleases: bool | None = None,
) -> SpecifierSet:
    """Return the conjunction for a package, with packaging's pre-release policy."""
    key = canonicalize_name(package, validate=True)
    return SpecifierSet(
        ",".join(
            item.specifier
            for item in constraints
            if item.package == key and item.specifier
        ),
        prereleases=prereleases,
    )
