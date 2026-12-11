"""Rank candidate wheel gaps using PyPI release metadata only."""

import argparse
import json
import re
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Any

import httpx
from packaging.tags import compatible_tags, cpython_tags, mac_platforms
from packaging.utils import (
    InvalidWheelFilename,
    canonicalize_name,
    parse_wheel_filename,
)
from packaging.version import InvalidVersion, Version

DEFAULT_PACKAGES = (
    "markupsafe",
    "pyyaml",
    "numpy",
    "cffi",
    "cryptography",
    "pillow",
    "lxml",
    "psutil",
    "orjson",
    "pydantic-core",
    "grpcio",
    "pandas",
    "scipy",
)
LINUX = {
    "linux ppc64le": ("ppc64le", 17),
    "linux s390x": ("s390x", 17),
    "linux riscv64": ("riscv64", 27),
    "linux armv7": ("armv7l", 17),
    "linux x86_64": ("x86_64", 5),
    "linux aarch64": ("aarch64", 17),
}
MACOS = {"macos x86_64": "x86_64", "macos arm64": "arm64"}
TARGETS = (*LINUX, "windows arm64", *MACOS)
TIMEOUT = 15


@dataclass(frozen=True)
class WheelPolicy:
    libc: str = "glibc"
    max_glibc: tuple[int, int] = (2, 36)
    max_macos: tuple[int, int] = (15, 0)
    include_prereleases: bool = False
    include_yanked: bool = False


def parse_system_version(value: str) -> tuple[int, int]:
    if not re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}", value):
        raise argparse.ArgumentTypeError("use a major.minor version")
    major, minor = value.split(".")
    return int(major), int(minor)


def parse_python_tag(tag: str) -> tuple[int, int]:
    if not re.fullmatch(r"cp3[0-9]{1,2}", tag):
        raise argparse.ArgumentTypeError("use a CPython tag such as cp312")
    return 3, int(tag[3:])


def matches_platform(platform: str, target: str, policy: WheelPolicy) -> bool:
    if platform == "any":
        return True
    if target == "windows arm64":
        return platform == "win_arm64"
    if target in MACOS:
        return platform in mac_platforms(version=policy.max_macos, arch=MACOS[target])
    arch, floor = LINUX[target]
    if policy.libc == "musl":
        return bool(re.fullmatch(rf"musllinux_[1-9][0-9]*_[0-9]+_{arch}", platform))
    legacy = {"manylinux1": 5, "manylinux2010": 12, "manylinux2014": 17}
    family, _, suffix = platform.partition("_")
    if family in legacy:
        # PEP 599 added the non-x86 variants and did not cover RISC-V.
        return (
            suffix == arch
            and arch != "riscv64"
            and floor <= legacy[family]
            and (2, legacy[family]) <= policy.max_glibc
        )
    manylinux = re.fullmatch(rf"manylinux_2_([0-9]+)_{arch}", platform)
    if not manylinux:
        return False
    minor = int(manylinux.group(1))
    return minor >= floor and (2, minor) <= policy.max_glibc


def wheel_matches(
    filename: str, target: str, python_tag: str, policy: WheelPolicy = WheelPolicy()
) -> bool:
    try:
        _, _, _, wheel_tags = parse_wheel_filename(filename)
    except InvalidWheelFilename:
        return False
    platforms = {
        tag.platform
        for tag in wheel_tags
        if matches_platform(tag.platform, target, policy)
    }
    if not platforms:
        return False
    interpreter = parse_python_tag(python_tag)
    supported = set(cpython_tags(interpreter, abis=[python_tag], platforms=platforms))
    supported.update(
        compatible_tags(interpreter, interpreter=python_tag, platforms=platforms)
    )
    return not wheel_tags.isdisjoint(supported)


def wheels(files: list[dict[str, Any]], include_yanked: bool) -> list[dict[str, Any]]:
    return [
        {
            "filename": entry["filename"],
            "sha256": (entry.get("digests") or {}).get("sha256"),
        }
        for entry in files
        if entry.get("packagetype") == "bdist_wheel"
        and (include_yanked or not entry.get("yanked"))
    ]


def other_platform_count(
    files: list[dict[str, Any]], target: str, policy: WheelPolicy
) -> int:
    count = 0
    for wheel in files:
        try:
            _, _, _, tags = parse_wheel_filename(wheel["filename"])
        except InvalidWheelFilename:
            continue
        if not any(matches_platform(tag.platform, target, policy) for tag in tags):
            count += 1
    return count


def rank_candidates(
    packages: dict[str, dict[str, Any]],
    target: str,
    python_tag: str,
    policy: WheelPolicy = WheelPolicy(),
    errors: dict[str, str] | None = None,
    skipped_releases: dict[str, list[str]] | None = None,
    never_available: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    candidates = []
    for name, metadata in packages.items():
        skipped: list[str] = []
        try:
            candidate = rank_package(
                name, metadata, target, python_tag, policy, skipped, never_available
            )
        except (KeyError, TypeError, AttributeError) as error:
            if errors is not None:
                errors[name] = type(error).__name__
        else:
            if candidate:
                candidates.append(candidate)
        if skipped and skipped_releases is not None:
            skipped_releases[name] = skipped
    return sorted(
        candidates, key=lambda item: (-len(item["versions_in_gap"]), item["package"])
    )


def rank_package(
    name: str,
    metadata: dict[str, Any],
    target: str,
    python_tag: str,
    policy: WheelPolicy,
    skipped: list[str],
    never_available: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    releases = metadata["releases"]
    eligible = []
    for release, files in releases.items():
        try:
            release_version = Version(release)
        except InvalidVersion:
            skipped.append(release)
            continue
        if not policy.include_prereleases and (
            release_version.is_prerelease or release_version.is_devrelease
        ):
            continue
        if (
            not policy.include_yanked
            and files
            and all(file.get("yanked") for file in files)
        ):
            continue
        eligible.append((release_version, release))
    release_wheels = {
        release: wheels(releases[release], policy.include_yanked)
        for _, release in eligible
    }
    compatible = {
        release: [
            wheel
            for wheel in files
            if wheel_matches(wheel["filename"], target, python_tag, policy)
        ]
        for release, files in release_wheels.items()
    }
    ranked = sorted(eligible, reverse=True)
    if not any(compatible.values()):
        if never_available is not None:
            never_available.append(
                {
                    "package": name,
                    "releases_checked": len(ranked),
                    "latest_version": ranked[0][1] if ranked else None,
                }
            )
        return None

    (_, latest), *older = ranked
    if compatible[latest]:
        return None
    gap = [latest]
    for _, release in older:
        if matching := compatible[release]:
            latest_files = release_wheels[latest]
            other_platforms = other_platform_count(latest_files, target, policy)
            return {
                "package": name,
                "latest_version": latest,
                "latest_wheel_count": len(latest_files),
                **(
                    {"latest_other_platform_wheel_count": other_platforms}
                    if other_platforms
                    else {}
                ),
                "newest_older_version_with_wheel": release,
                "older_compatible_wheels": matching,
                "gap_range": f">{release},<={latest}",
                "versions_in_gap": list(reversed(gap)),
            }
        gap.append(release)
    return None


def read_metadata(names: list[str]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    packages: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    with httpx.Client(
        timeout=TIMEOUT,
        follow_redirects=False,
        transport=httpx.HTTPTransport(retries=0),
    ) as client:
        for name in dict.fromkeys(
            canonicalize_name(value, validate=True) for value in names
        ):
            try:
                response = client.get(f"https://pypi.org/pypi/{name}/json")
                response.raise_for_status()
                packages[name] = response.json()
            except (httpx.HTTPError, ValueError) as error:
                errors[name] = type(error).__name__
    return packages, errors


def package_names(positional: list[str], packages_file: Path | None) -> list[str]:
    if packages_file is None:
        return positional or list(DEFAULT_PACKAGES)
    lines = packages_file.read_text(encoding="utf-8-sig").splitlines()
    from_file = [name for line in lines if (name := line.partition("#")[0].strip())]
    if not positional and not from_file:
        raise ValueError("The package list is empty.")
    return [*positional, *from_file]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages", nargs="*")
    parser.add_argument("--packages-file", type=Path)
    parser.add_argument("--target", required=True, choices=TARGETS)
    parser.add_argument("--python-tag", default="cp312")
    parser.add_argument("--libc", choices=("glibc", "musl"), default="glibc")
    parser.add_argument("--max-glibc", type=parse_system_version, default="2.36")
    parser.add_argument("--max-macos", type=parse_system_version, default="15.0")
    parser.add_argument("--include-prereleases", action="store_true")
    parser.add_argument("--include-yanked", action="store_true")
    args = parser.parse_intermixed_args()
    try:
        parse_python_tag(args.python_tag)
        packages, errors = read_metadata(
            package_names(args.packages, args.packages_file)
        )
    except (OSError, ValueError, argparse.ArgumentTypeError) as error:
        parser.error(str(error))
    policy = WheelPolicy(
        args.libc,
        args.max_glibc,
        args.max_macos,
        args.include_prereleases,
        args.include_yanked,
    )
    skipped_releases: dict[str, list[str]] = {}
    never_available: list[dict[str, Any]] = []
    candidates = rank_candidates(
        packages,
        args.target,
        args.python_tag,
        policy,
        errors,
        skipped_releases,
        never_available,
    )
    print(
        json.dumps(
            {
                "target": args.target,
                "python_tag": args.python_tag,
                "packaging_version": version("packaging"),
                "policy": vars(policy),
                "candidates": candidates,
                "never_available": sorted(
                    never_available, key=lambda item: item["package"]
                ),
                "errors": errors,
                "skipped_releases": skipped_releases,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
