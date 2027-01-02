"""Read package.json and package-lock.json as untrusted data, before a container starts.

Only what npm can take from the public registry is accepted: every package with its exact
version, one SHA-512 hash and the address that belongs to its name and version.
"""

import json
import re
from typing import Any

MAX_BYTES = 1024 * 1024
# Names that npm accepts. Old packages can have capitals.
_PART = r"[A-Za-z0-9~-][A-Za-z0-9._~-]*+"
NAME = re.compile(rf"(?:@{_PART}/)?{_PART}")
# Signs of versions, ranges and tags. Without ":", "/" and "#" nothing can be an address,
# a path, an alias or a repository.
RANGE = re.compile(r"[0-9A-Za-z.*+~^<>=| _-]*+")
ARCHIVE = re.compile(r"\.(?:tgz|tar|tar\.gz)\s*\Z", re.IGNORECASE)
_NUMBER = r"(?:0|[1-9][0-9]*+)"
VERSION = re.compile(rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-[0-9A-Za-z.-]++)?")
INTEGRITY = re.compile(r"sha512-[A-Za-z0-9+/]{86}==")
REGISTRY = "https://registry.npmjs.org/"
MAX_TEXT = 1024
SECTIONS = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
)
FOLDER = "node_modules/"


class NpmFileError(ValueError):
    """An npm file cannot be read, or holds something that is not supported."""


def _invalid_constant(value: str) -> None:
    raise ValueError("Not a JSON number")


def read_object(data: bytes, name: str) -> dict[str, Any]:
    if len(data) > MAX_BYTES:
        raise NpmFileError(f"{name} is larger than 1 MB")
    try:
        value = json.loads(data.decode("utf-8-sig"), parse_constant=_invalid_constant)
    except (ValueError, RecursionError) as error:
        raise NpmFileError(f"{name} is not valid JSON") from error
    if not isinstance(value, dict):
        raise NpmFileError(f"{name} must hold one JSON object")
    return value


def valid_name(name: str) -> bool:
    return (
        len(name) <= 214
        and NAME.fullmatch(name) is not None
        and name.rpartition("/")[2].casefold() != "node_modules"
    )


def valid_range(text: object) -> bool:
    return (
        isinstance(text, str)
        and len(text) <= MAX_TEXT
        and RANGE.fullmatch(text) is not None
        and ARCHIVE.search(text) is None
    )


def read_ranges(data: dict[str, Any], section: str, where: str) -> dict[str, str]:
    """Return one list of dependencies, if each comes from the registry by its name."""
    values = data.get(section, {})
    if not isinstance(values, dict):
        raise NpmFileError(f"{section} in {where} must be an object")
    for name, text in values.items():
        if not valid_name(name):
            raise NpmFileError(f"{section} in {where} has an unsupported package name")
        if not valid_range(text):
            raise NpmFileError(
                f"{section} in {where} may only hold versions and ranges. Git, files, "
                "addresses, aliases and workspaces are not supported"
            )
    return values


def _package_name(path: str) -> str | None:
    """Return the package of a path such as node_modules/a/node_modules/@b/c."""
    if not path.startswith(FOLDER):
        return None
    # With the slash in front, because a scope may end in "node_modules".
    names = f"/{path}".split(f"/{FOLDER}")[1:]
    return names[-1] if all(map(valid_name, names)) else None


def _check_package(path: str, entry: object) -> None:
    name = _package_name(path)
    if name is None or len(path) > MAX_TEXT:
        raise NpmFileError("package-lock.json has a path that is not supported")
    if not isinstance(entry, dict):
        raise NpmFileError("package-lock.json has a package without data")
    if any(key in entry for key in ("name", "link")):
        raise NpmFileError("package-lock.json has an alias or a link")
    if any(
        key in entry
        for key in (
            "inBundle",
            "bundleDependencies",
            "bundledDependencies",
            "hasShrinkwrap",
            "inShrinkwrap",
        )
    ):
        raise NpmFileError(
            "package-lock.json has bundled packages or a package with a lockfile of its own"
        )
    version = entry.get("version")
    if not isinstance(version, str) or VERSION.fullmatch(version) is None:
        raise NpmFileError("package-lock.json has a package without an exact version")
    address = f"{REGISTRY}{name}/-/{name.rpartition('/')[2]}-{version}.tgz"
    if entry.get("resolved") != address:
        raise NpmFileError(
            "package-lock.json has a package that does not come from "
            "registry.npmjs.org under its own name and version"
        )
    integrity = entry.get("integrity")
    if not isinstance(integrity, str) or INTEGRITY.fullmatch(integrity) is None:
        raise NpmFileError("package-lock.json has a package without one SHA-512 hash")
    for section in SECTIONS:
        read_ranges(entry, section, "package-lock.json")


def check_lockfile(data: bytes) -> None:
    """Raise NpmFileError unless every package of the lockfile is supported."""
    lock = read_object(data, "package-lock.json")
    version = lock.get("lockfileVersion")
    if type(version) is not int or version != 3:
        raise NpmFileError("package-lock.json must have the lockfile version 3")
    packages = lock.get("packages")
    if not isinstance(packages, dict) or not isinstance(packages.get(""), dict):
        raise NpmFileError("package-lock.json has no list of packages")
    if "workspaces" in packages[""]:
        raise NpmFileError("package-lock.json has workspaces")
    for section in SECTIONS:
        read_ranges(packages[""], section, "package-lock.json")
    for path, entry in packages.items():
        if path:
            _check_package(path, entry)
