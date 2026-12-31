"""Fixed inputs of a comparison run: upper limits for pip and saved index data.

Both come from a folder outside the repository. The repository holds only their hashes.
Everything is read and checked once, before the first container, and then used from memory.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from packaging.utils import canonicalize_name

from reproproof.python_index import (
    INDEX_TIMEOUT,
    MAX_INDEX_BYTES,
    PROJECT_NAME,
    IndexErrorResponse,
    Release,
    parse_simple_index,
)
from reproproof.source_tree import SourceMismatch, read_regular_file

MAX_LIMITS_BYTES = 256 * 1024
MAX_HASHES_BYTES = 64 * 1024
LIMITS_FOLDER = "limits"
INDEX_FOLDER = "index"

# What pip 25.0.1 writes when it cannot fit the requirements together. The names go to
# standard error and the causes to standard output.
CONFLICT = re.compile(
    rb"^ {0,4}ERROR: (?:Cannot install [^\r\n]* because these package versions have "
    rb"conflicting dependencies|ResolutionImpossible\b)",
    re.MULTILINE,
)
CAUSES = re.compile(
    rb"^The conflict is caused by:\r?$(?P<causes>.*?)^To fix this you could try to:\r?$",
    re.MULTILINE | re.DOTALL,
)
LIMIT = re.compile(
    rb"^ {0,8}The user requested \(constraint\) ([A-Za-z0-9._-]*)", re.MULTILINE
)


class FixedVersionsError(ValueError):
    """The limits or the index data are missing or not the expected ones."""


class SavedIndex:
    """Answers only from saved data. It never asks a live index."""

    def __init__(self, releases: Mapping[str, tuple[Release, ...]]) -> None:
        self._releases = dict(releases)
        # Packages that were asked for without any saved data, in the order of asking.
        self.missing: list[str] = []

    def releases(
        self, package: str, *, timeout: float = INDEX_TIMEOUT
    ) -> tuple[Release, ...]:
        package = canonicalize_name(package)
        if package not in self._releases:
            if package not in self.missing:
                self.missing.append(package)
            raise IndexErrorResponse("There is no saved index data for this package")
        return self._releases[package]


@dataclass
class FixedVersions:
    """The inputs of one job, and what the job noted about them."""

    limits: bytes = field(repr=False)
    limits_sha256: str
    index: SavedIndex = field(repr=False)
    index_sha256: dict[str, str]
    # The runs whose failure names no package, because a limit was part of a conflict.
    limit_conflicts: list[str] = field(default_factory=list)

    def record(self) -> dict[str, object]:
        return {
            "limits_sha256": self.limits_sha256,
            "index_sha256": dict(self.index_sha256),
            "missing_index_data": list(self.index.missing),
            "limit_conflicts": len(self.limit_conflicts),
            "limit_conflict_runs": list(self.limit_conflicts),
        }


def limit_in_conflict(output: bytes, errors: bytes) -> bool:
    """Tell whether a limit had a part in pip's conflict, or whether that is unclear.

    pip then names a line of the project, although the limit, or a dependency without a
    usable version, can be the cause. The message does not show which one it is.
    """
    text = output + b"\n" + errors
    if not CONFLICT.search(text):
        return False
    if LIMIT.search(text):
        return True
    # Without the whole list of causes, a line about a limit may be in the missing part.
    return CAUSES.search(text) is None


def limited_packages(output: bytes, errors: bytes) -> list[bytes] | None:
    """Return the packages whose limits pip lists, or None if the list is not whole."""
    text = output + b"\n" + errors
    return LIMIT.findall(text) if CAUSES.search(text) else None


def load_fixed_versions(folder: Path, case_id: str, hashes: Path) -> FixedVersions:
    """Read the limits and the index data of one case, and compare all hashes first."""
    try:
        cases = json.loads(read_regular_file(hashes, MAX_HASHES_BYTES))["cases"]
    except (OSError, SourceMismatch, ValueError, KeyError, TypeError) as error:
        raise FixedVersionsError(
            "The repository has no readable hashes of the fixed versions"
        ) from error
    try:
        entry = cases[case_id]
        limits_sha256 = str(entry["limits_sha256"])
        index_sha256 = {str(k): str(v) for k, v in entry["index_sha256"].items()}
    except (KeyError, TypeError, AttributeError) as error:
        raise FixedVersionsError(
            "The repository has no hashes of the fixed versions for this case"
        ) from error
    if not index_sha256 or not all(map(PROJECT_NAME.fullmatch, index_sha256)):
        raise FixedVersionsError("The hashes of the index data are not usable")

    def read(path: Path, limit: int, expected: str, what: str) -> bytes:
        try:
            data = read_regular_file(path, limit)
        except (OSError, SourceMismatch) as error:
            raise FixedVersionsError(f"The {what} cannot be read") from error
        if hashlib.sha256(data).hexdigest() != expected:
            raise FixedVersionsError(f"The {what} do not have the expected hash")
        return data

    limits = read(
        folder / LIMITS_FOLDER / f"{case_id}.txt",
        MAX_LIMITS_BYTES,
        limits_sha256,
        "upper limits",
    )
    releases = {}
    for name, expected in index_sha256.items():
        data = read(
            folder / INDEX_FOLDER / f"{name}.json",
            MAX_INDEX_BYTES,
            expected,
            "saved index data",
        )
        try:
            releases[name] = parse_simple_index(data, package=name)
        except IndexErrorResponse as error:
            raise FixedVersionsError("The saved index data is not valid") from error
    return FixedVersions(limits, limits_sha256, SavedIndex(releases), index_sha256)
