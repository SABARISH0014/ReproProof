"""The 13 cases of the comparison. Nothing is used before its hash was compared."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from reproproof.case_input import CaseInputError, case_settings
from reproproof.cases import CaseSpec
from reproproof.contracts import TargetSpec
from reproproof.fixed_versions import (
    FixedVersions,
    FixedVersionsError,
    load_fixed_versions,
)
from reproproof.jobs import CASE_ROOT, FIXED_HASHES
from reproproof.repair import EMULATED_STEP_SECONDS, NATIVE_STEP_SECONDS
from reproproof.source_tree import SourceMismatch, snapshot, tree_hash
from scripts import measure_harder_cases as measuring
from scripts.comparison.private import Stop

Kind = Literal["harder", "easy", "control"]
OTHERS: dict[str, Kind] = {
    "py-psutil-arm64-repair": "easy",
    "py-ormsgpack-arm64-repair": "easy",
    "py-orjson-ppc64le-compatible": "control",
}
HARDER_STEP_SECONDS = 120


@dataclass(frozen=True)
class ComparisonCase:
    id: str
    kind: Kind
    folder: Path
    target: TargetSpec
    image: str

    @property
    def step_timeout(self) -> int | None:
        """The step limit that a job gets. None keeps the one of the product."""
        return HARDER_STEP_SECONDS if self.kind == "harder" else None

    @property
    def install_seconds(self) -> float:
        """The same limit for a single install, without a job."""
        return {
            "harder": float(HARDER_STEP_SECONDS),
            "easy": NATIVE_STEP_SECONDS,
            "control": EMULATED_STEP_SECONDS,
        }[self.kind]

    def pins(self) -> dict[str, str]:
        """Return the exact versions of the project before any repair."""
        path = self.folder / "project" / "requirements.txt"
        return pins(path.read_text("utf-8").splitlines())


def pins(lines: Iterable[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in lines:
        try:
            requirement = Requirement(line.partition(" #")[0].strip())
        except InvalidRequirement:
            continue
        for item in requirement.specifier:
            if item.operator == "==":
                found[canonicalize_name(requirement.name)] = item.version
    return found


def load_cases() -> list[ComparisonCase]:
    """Return all cases in a fixed order, or stop if a file is not the frozen one."""
    try:
        frozen = measuring.load_frozen(measuring.CASES)[0]
        for case in frozen:
            # The hashes of the single files would not show an added one.
            measuring.check_files(case, measuring.CASES)
        return [
            *(_case(measuring.CASES, case.id, "harder") for case in frozen),
            *(_case(CASE_ROOT, name, kind) for name, kind in OTHERS.items()),
        ]
    except (
        measuring.MeasuringStopped,
        CaseInputError,
        SourceMismatch,
        OSError,
        ValueError,
        KeyError,
    ):
        raise Stop("The files of the cases are not the frozen ones") from None


def _case(root: Path, name: str, kind: Kind) -> ComparisonCase:
    folder = root / name
    project, target, image, _, _ = case_settings(folder / "case.json", root)
    spec = CaseSpec.model_validate_json((folder / "case.json").read_bytes())
    if (
        tree_hash(snapshot(project), spec.executable_files)
        != spec.pins.source_tree_sha256
    ):
        raise SourceMismatch
    return ComparisonCase(name, kind, folder, target, image)


FixedLoader = Callable[[str], FixedVersions]


def fixed_loader(folder: Path) -> FixedLoader:
    """Return what loads the limits and the index data of one case."""

    def load(case_id: str) -> FixedVersions:
        try:
            return load_fixed_versions(folder, case_id, FIXED_HASHES)
        except FixedVersionsError:
            raise Stop(
                "The limits or the index data are missing or not the frozen ones"
            ) from None

    return load
