"""Change one dependency in package.json, and finish the lockfile that npm writes.

Nothing here runs npm or asks the network.
"""

import json
import re
from dataclasses import dataclass
from typing import Any

from reproproof.npm_lockfile import FOLDER, SECTIONS, NpmFileError, check_lockfile
from reproproof.npm_versions import read_version, satisfies

MANIFEST = "package.json"
LOCKFILE = "package-lock.json"
# An exact version, or one with "^" or "~" in front.
REQUEST = re.compile(r"(?P<sign>[\^~]?)(?P<version>[0-9A-Za-z.+-]+)")
INDENT = re.compile(r"\{\r?\n([ \t]+)\"")


class NotRepairable(ValueError):
    """This project or this candidate cannot be changed. The text is shown."""


@dataclass(frozen=True)
class Request:
    """The line of package.json that names the package to change."""

    package: str
    section: str
    text: str
    sign: str
    version: str

    def with_version(self, version: str) -> str:
        return self.sign + version


def _load(text: str) -> dict[str, Any]:
    value = json.loads(text.removeprefix("\ufeff"))
    assert isinstance(value, dict)
    return value


def _dump(value: object, indent: int | str = 2) -> str:
    text = json.dumps(value, indent=indent, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise NotRepairable("The files of npm hold half a character") from error
    return text


def find_request(manifest: str, package: str) -> Request:
    data = _load(manifest)
    places = [name for name in SECTIONS if package in data.get(name, {})]
    if not places:
        raise NotRepairable(
            f"{package} is not a direct dependency, and only those can be changed"
        )
    if len(places) > 1 or places == ["peerDependencies"]:
        raise NotRepairable(
            f"{package} stands in more than one list of package.json, or only in "
            "peerDependencies"
        )
    text = data[places[0]][package]
    match = REQUEST.fullmatch(text)
    if match is None or read_version(match["version"]) is None:
        raise NotRepairable(
            f"Only versions such as 1.2.3, ^1.2.3 or ~1.2.3 can be changed, and {package} "
            "is written in another way"
        )
    return Request(package, places[0], text, match["sign"], match["version"])


def change_manifest(manifest: str, request: Request, new: str) -> str:
    """Change only the text of this one version. Everything else stays as it is."""
    wanted = _load(manifest)
    wanted[request.section][request.package] = new
    key, old = json.dumps(request.package), json.dumps(request.text)
    for match in re.finditer(rf"{re.escape(key)}\s*:\s*({re.escape(old)})", manifest):
        changed = (
            manifest[: match.start(1)] + json.dumps(new) + manifest[match.end(1) :]
        )
        if _load(changed) == wanted:
            return changed
    raise NotRepairable("The version in package.json could not be changed")


def _requests(data: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {name: data[name] for name in SECTIONS if data.get(name)}


def locked_version(lockfile: str, package: str) -> str | None:
    entry = _load(lockfile)["packages"].get(FOLDER + package)
    return entry["version"] if entry is not None else None


def _archive(entry: dict[str, Any] | None) -> tuple[object, ...] | None:
    names = ("name", "version", "resolved", "integrity")
    return None if entry is None else tuple(entry.get(name) for name in names)


def files_for_npm(
    manifest: str, lockfile: str, request: Request, version: str
) -> dict[str, str]:
    """Return the files from which npm writes the new lockfile.

    npm may move every direct dependency inside its range. So all others are fixed to the
    version of the old lockfile, and the chosen one to its new version.
    """
    data, lock = _load(manifest), _load(lockfile)
    packages = lock["packages"]
    for part in (data, packages[""]):
        for names in _requests(part).values():
            for name in names:
                if (entry := packages.get(FOLDER + name)) is not None:
                    names[name] = entry["version"]
    data[request.section][request.package] = version
    return {
        MANIFEST: _dump(data) + "\n",
        LOCKFILE: _dump(lock) + "\n",
    }


def _find(packages: dict[str, Any], path: str, name: str) -> str | None:
    """Where Node finds a package that `path` asks for: the nearest place first."""
    while True:
        place = f"{path}/{FOLDER}{name}" if path else FOLDER + name
        if place in packages:
            return place
        if not path:
            return None
        path = path.rpartition("/" + FOLDER)[0]


def _targets(packages: dict[str, Any], path: str) -> dict[str, str]:
    """What one package asks for, with the place of each in the lockfile."""
    return {
        name: place
        for section in SECTIONS
        if section != "devDependencies" or not path
        for name in packages[path].get(section) or {}
        if (place := _find(packages, path, name)) is not None
    }


def _needed(packages: dict[str, Any], start: str) -> set[str]:
    """The places of a package and of everything that it needs."""
    found, waiting = {start}, [start]
    while waiting:
        new = set(_targets(packages, waiting.pop()).values()) - found
        found |= new
        waiting += new
    return found


def _outside_change(
    packages: dict[str, Any], before: dict[str, Any], package: str
) -> str | None:
    """Name a package that changed, although the chosen one does not need it.

    npm moves a package aside if the chosen one needs another version. So a package that
    has moved is compared with its old copies, and one that stayed with itself. What the
    chosen one needs may be used by every other package, at every place.
    """

    def archive(entries: dict[str, Any], path: str) -> tuple[object, ...] | None:
        return (path.rpartition(FOLDER)[2], _archive(entries[path])) if path else None

    def resolved(entries: dict[str, Any], path: str) -> set[tuple[str, object]]:
        return {
            (name, archive(entries, place))
            for name, place in _targets(entries, path).items()
        }

    def stayed(path: str) -> bool:
        return path in packages and archive(packages, path) == archive(before, path)

    copies: dict[object, list[str]] = {}
    for path in before:
        copies.setdefault(archive(before, path), []).append(path)
    places = _needed(packages, FOLDER + package)
    needed = {archive(packages, path) for path in places}
    for path in sorted(packages.keys() - places):
        owner = archive(packages, path)
        if owner in copies:
            old = copies[owner]
            # A copy that still stands at its old place did not move to this one.
            gone = [copy for copy in old if not stayed(copy)]
            known = [path] if path in old else gone or old
            allowed = {item for copy in known for item in resolved(before, copy)}
        elif owner in needed:
            # Another copy of what the chosen one needs, with what was there before.
            allowed = {(item[0], item) for item in copies if isinstance(item, tuple)}
        else:
            return path.rpartition(FOLDER)[2]
        for name, target in resolved(packages, path) - allowed:
            if target not in needed:
                return name
    return None


def _gaps(packages: dict[str, Any]) -> set[tuple[str, str, str]]:
    """Optional packages that stand nowhere in a lockfile, with who asks for them."""
    found = set()
    for path, entry in packages.items():
        for name, text in (entry.get("optionalDependencies") or {}).items():
            place = _find(packages, path, name)
            listed = packages[place] if place is not None else None
            version = read_version(listed["version"]) if listed else None
            # Like npm: "*" also allows a pre-release.
            if listed is None or (
                text.strip() not in ("", "*")
                and version is not None
                and satisfies(version, text) is False
            ):
                found.add((path, name, text))
    return found


def new_gaps(text: str, old: str, package: str) -> set[tuple[str, str]]:
    """Optional packages that npm left out of the new lockfile, with their ranges.

    npm lists every optional package, also for other systems. It leaves one out, without an
    error, if the package does not exist or if it could not be loaded.
    What the old lockfile already lacked is no news, except for the chosen package: npm
    loads that one again.
    """
    now, before = _load(text)["packages"], _load(old)["packages"]
    known = {gap for gap in _gaps(before) if gap[0] != FOLDER + package}
    return {(name, wanted) for _, name, wanted in _gaps(now) - known}


def finish_lockfile(
    written: bytes, old: str, manifest: str, request: Request, version: str
) -> str:
    """Check what npm wrote, and put the ranges of package.json back into it."""
    try:
        check_lockfile(written)
    except NpmFileError as error:
        raise NotRepairable(f"The new lockfile is not supported: {error}") from error
    lock, before = _load(written.decode("utf-8-sig")), _load(old)["packages"]
    packages = lock["packages"]
    chosen = packages.get(FOLDER + request.package)
    if chosen is None or chosen["version"] != version:
        raise NotRepairable("The new lockfile does not hold the chosen version")
    # The project with its new version, as the two clean runs will see it.
    wanted = _requests(_load(manifest))
    root = packages[""]
    found = _requests(root)
    for name in {name for names in wanted.values() for name in names}:
        place = FOLDER + name
        if name == request.package:
            continue
        # The archive and its hash, too. Flags such as "dev" may change: they say who needs
        # a package, and the chosen version may need this one now.
        if _archive(packages.get(place)) != _archive(before.get(place)):
            raise NotRepairable(
                f"The new lockfile would also change the direct dependency {name}"
            )
    if other := _outside_change(packages, before, request.package):
        raise NotRepairable(
            f"The new lockfile would also change {other}, which {request.package} does "
            "not need"
        )
    for section, names in found.items():
        for name in names:
            if name not in wanted.get(section, {}):
                raise NotRepairable("The new lockfile does not match package.json")
            names[name] = wanted[section][name]
    listed = {name for names in found.values() for name in names}
    if listed != {name for names in wanted.values() for name in names}:
        raise NotRepairable("The new lockfile does not match package.json")
    indent = INDENT.match(old.removeprefix("\ufeff"))
    text = _dump(lock, indent[1] if indent else 2)
    text += "\n" if old.endswith("\n") else ""
    text = text.replace("\n", "\r\n") if "\r\n" in old else text
    try:
        check_lockfile(text.encode("utf-8"))
    except NpmFileError as error:
        raise NotRepairable(f"The new lockfile is not supported: {error}") from error
    return text
