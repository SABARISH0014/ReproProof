"""Bounded, deterministic single-pin repair candidates."""

import hashlib
import json
import operator
import re
from pathlib import Path

from reproproof.adapters.python import ParseResult
from reproproof.classifier import NO_DISTRIBUTIONS_RULE, FailureClassification
from reproproof.contracts import (
    EnvironmentProfile,
    ManifestEdit,
    RepairCandidate,
    TargetSpec,
)
from reproproof.python_index import IndexClient, Release
from reproproof.source_tree import read_regular_file

# Only for the older single-pass method. The searches share a longer list.
MAX_CANDIDATES = 3
ARCH = {
    "arm64": "aarch64",
    "amd64": "x86_64",
    "ppc64le": "ppc64le",
    "s390x": "s390x",
    "riscv64": "riscv64",
}
NAME = r"[a-zA-Z0-9][a-zA-Z0-9._-]*"
STABLE = re.compile(
    r"(?:(\d{1,8})!)?(\d{1,8}(?:\.\d{1,8}){0,7})(?:\.post(\d{1,8}))?\Z", re.ASCII
)
LINE_PIN = re.compile(
    rf"^\s*(?P<name>{NAME})(?:\s*\[[^\]\r\n]+\])?\s*(?P<parens>\()?[ \t]*==(?!=)"
    r"[ \t]*(?P<version>[0-9][a-zA-Z0-9.!_+-]*)[ \t]*(?(parens)\))[ \t]*(?=[;#\r]|$)"
)
RUNTIME = re.compile(r"python 3\.(\d{1,3})\Z")
SPECIFIER = re.compile(
    r"(===|==|!=|~=|<=|>=|<|>)\s*(\d{1,8}(?:\.\d{1,8}){0,7})"
    r"(\.\*|(?:a|b|rc|\.dev|\.post)\d{1,8})?\Z",
    re.ASCII,
)
COMPARISONS = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}
LEGACY_MANYLINUX = {
    "manylinux1": (2, 5),
    "manylinux2010": (2, 12),
    "manylinux2014": (2, 17),
}
EVIDENCE_PIN = re.compile(
    rf"(?<![a-zA-Z0-9._-])(?P<name>{NAME})\s*==\s*(?P<version>[0-9][a-zA-Z0-9.!_+-]*)"
)


class CandidateRefused(ValueError):
    """There is no safely replaceable pin for the classified failure."""


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _version(version: str) -> tuple[int, ...] | None:
    match = STABLE.fullmatch(version)
    if not match:
        return None
    release = tuple(map(int, match[2].split(".")))
    return (
        int(match[1] or 0),
        *release,
        *((0,) * (8 - len(release))),
        int(match[3] or -1),
    )


def _requires_python(requirement: str | None, runtime: tuple[int, ...]) -> bool:
    if not requirement:
        return True
    current = (*runtime, *((0,) * (8 - len(runtime))), 0)
    for clause in requirement.split(","):
        match = SPECIFIER.fullmatch(clause.strip())
        if match is None:
            return False
        op, number, suffix = match.groups()
        release = tuple(map(int, number.split(".")))
        if suffix == ".*":
            prefix = current[: len(release)] == release
            if op not in ("==", "!=") or prefix != (op == "=="):
                return False
            continue
        if op == "===":
            if suffix or number != ".".join(map(str, runtime)):
                return False
            continue
        rank = (1 if suffix.startswith(".post") else -1) if suffix else 0
        bound = (*release, *((0,) * (8 - len(release))), rank)
        if op == "~=":
            if (
                len(release) < 2
                or current < bound
                or current[: len(release) - 1] != release[:-1]
            ):
                return False
        elif not COMPARISONS[op](current, bound):
            return False
    return True


def _probe_details(
    profile: EnvironmentProfile | None,
    minor: int,
) -> tuple[str, tuple[int, ...], tuple[int, ...]]:
    if profile is not None:
        for evidence in profile.provenance:
            if evidence.source != "docker" or evidence.verdict != "supports":
                continue
            data = json.loads(evidence.reference)
            libc = data.get("libc", {})
            minimum = re.match(
                r"^(\d{1,5})\.(\d{1,5})(?:\.|$)", libc.get("version", ""), re.ASCII
            )
            python = data.get("version_info", [])
            patch = (
                python[2]
                if isinstance(python, list)
                and len(python) >= 3
                and python[:2] == [3, minor]
                else 0
            )
            return (
                libc.get("name", "").casefold(),
                tuple(map(int, minimum.groups())) if minimum else (),
                (3, minor, patch),
            )
    return "", (), (3, minor, 0)


def _platform_matches(
    tag: str, architecture: str, family: str, libc: tuple[int, ...]
) -> bool:
    prefix = tag.removesuffix(f"_{architecture}")
    if prefix == tag:
        return False
    if prefix == "linux":
        return True
    if prefix in LEGACY_MANYLINUX:
        return family == "glibc" and libc >= LEGACY_MANYLINUX[prefix]
    level = re.fullmatch(r"(manylinux|musllinux)_(\d{1,5})_(\d{1,5})", prefix, re.ASCII)
    return bool(
        level
        and family == ("glibc" if level[1] == "manylinux" else "musl")
        and libc >= (int(level[2]), int(level[3]))
    )


def _wheel_matches(
    filename: str, cpu: str, minor: int, family: str, libc: tuple[int, ...]
) -> bool:
    if not filename.endswith(".whl"):
        return False
    pieces = filename[:-4].rsplit("-", 3)
    if len(pieces) != 4:
        return False
    _, interpreters, abi, platforms = pieces
    tags = interpreters.split(".")
    if abi == "none" and platforms == "any" and "py3" in tags:
        return True
    architecture = ARCH.get(cpu)
    if architecture is None or not any(
        _platform_matches(platform, architecture, family, libc)
        for platform in platforms.split(".")
    ):
        return False
    if abi == "abi3":
        return any(
            (match := re.fullmatch(r"cp3([0-9]{1,3})", tag)) is not None
            and int(match[1]) <= minor
            for tag in tags
        )
    return (
        f"cp3{minor}" in tags
        and abi in {f"cp3{minor}", "none"}
        or ("py3" in tags or f"py3{minor}" in tags)
        and abi == "none"
    )


def select_versions(
    releases: tuple[Release, ...],
    current: str,
    target: TargetSpec,
    *,
    platform_failure: bool = False,
    profile: EnvironmentProfile | None = None,
    wheel_only: bool = False,
    limit: int | None = MAX_CANDIDATES,
) -> tuple[str, ...]:
    """Return installable versions, nearest first. `limit=None` returns all of them."""
    pin = _version(current)
    runtime = RUNTIME.fullmatch(target.runtime)
    if pin is None or runtime is None or target.os != "linux" or target.cpu not in ARCH:
        raise CandidateRefused("The pin or target has no supported release comparison")
    minor = int(runtime[1])
    family, libc, python = _probe_details(profile, minor)
    viable: dict[tuple[int, ...], tuple[int, str]] = {}
    for release in releases:
        version = _version(release.version)
        if version is None or version == pin:
            continue
        usable = [
            file.filename
            for file in release.files
            if not file.yanked and _requires_python(file.requires_python, python)
        ]
        wheel = any(
            _wheel_matches(filename, target.cpu, minor, family, libc)
            for filename in usable
        )
        if wheel or (
            not wheel_only
            and any(filename.endswith((".tar.gz", ".zip")) for filename in usable)
        ):
            option = (int(platform_failure and not wheel), release.version)
            viable[version] = min(viable.get(version, option), option)
    ordered = sorted(
        viable,
        key=lambda version: (
            viable[version][0],
            tuple(abs(a - b) for a, b in zip(version, pin, strict=True)),
            version,
        ),
    )
    return tuple(viable[version][1] for version in ordered[:limit])


def propose_candidates(
    project: Path,
    parsed: ParseResult,
    failure: FailureClassification,
    target: TargetSpec,
    allowed_edits: tuple[str, ...],
    index: IndexClient,
    *,
    timeout: float,
    profile: EnvironmentProfile | None = None,
    wheel_only: bool = False,
) -> tuple[RepairCandidate, ...]:
    path = parsed.graph.manifest
    package = failure.package
    eligible = failure.category in {"version", "platform", "runtime"} or (
        failure.category == "unknown" and failure.rule_id == NO_DISTRIBUTIONS_RULE
    )
    if package is None or not eligible:
        raise CandidateRefused(
            "The failure did not identify a package eligible for a pin edit"
        )
    if path != "requirements.txt" or path not in allowed_edits:
        raise CandidateRefused(
            "The requirements manifest is outside the edit allowlist"
        )
    rows = [
        row
        for dep, row in zip(parsed.graph.dependencies, parsed.requirements, strict=True)
        if dep.name == package
    ]
    if len(rows) != 1 or rows[0].line_number is None:
        raise CandidateRefused(
            "Expected exactly one supported requirement for the implicated package"
        )

    original = read_regular_file(project / path, 8 * 1024 * 1024)
    text = original.decode("utf-8")
    lines = text.split("\n")
    row = rows[0]
    assert row.line_number is not None
    number = row.line_number - 1
    if not 0 <= number < len(lines):
        raise CandidateRefused("The requirement line is absent from the manifest")
    line = lines[number]
    prefix = "\ufeff" if number == 0 and line.startswith("\ufeff") else ""
    # Match the original physical line rather than reconstructing the requirement.
    line = line.removeprefix(prefix)
    match = LINE_PIN.match(line)
    if (
        match is None
        or line.removesuffix("\r") != row.text
        or _normalized(match["name"]) != package
        or _version(match["version"]) is None
    ):
        raise CandidateRefused(
            "The implicated requirement is not a supported single-line == pin"
        )
    current = match["version"]
    if failure.category == "runtime" and not any(
        _normalized(pin["name"]) == package and pin["version"] == current
        for pin in EVIDENCE_PIN.finditer(failure.excerpt)
    ):
        raise CandidateRefused(
            "Runtime evidence does not name both the package and current pin"
        )

    releases = index.releases(package, timeout=timeout)
    candidates: list[RepairCandidate] = []
    for version in select_versions(
        releases,
        current,
        target,
        profile=profile,
        platform_failure=failure.category == "platform",
        wheel_only=wheel_only,
    ):
        lines[number] = (
            prefix
            + line[: match.start("version")]
            + version
            + line[match.end("version") :]
        )
        replacement = "\n".join(lines)
        if len(replacement) > 1_048_576:
            raise CandidateRefused("The edited manifest exceeds the replacement limit")
        candidates.append(
            RepairCandidate(
                candidate_id=f"pin-{len(candidates) + 1}",
                strategy="rule",
                rationale=f"Try the nearest plausible release of {package}",
                edits=(
                    ManifestEdit(
                        path=path,
                        op="replace",
                        before_sha256=hashlib.sha256(original).hexdigest(),
                        replacement=replacement,
                    ),
                ),
            )
        )
    return tuple(candidates)
