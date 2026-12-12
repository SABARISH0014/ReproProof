"""Find platform gaps in npm registry metadata without downloading packages."""

import argparse
import json
import math
import re
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from time import sleep
from typing import Any
from urllib.parse import quote

import httpx

REGISTRY = "https://registry.npmjs.org"
ABBREVIATED = "application/vnd.npm.install-v1+json"
NAME = re.compile(r"(?:@[a-z0-9._-]+/)?[a-z0-9][a-z0-9._-]*")
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?"
)
TARGETS = (
    "linux ppc64",
    "linux arm64",
    "linux x64",
    "linux s390x",
    "linux riscv64",
    "win32 arm64",
    "darwin x64",
    "darwin arm64",
)
DEFAULT_PACKAGES = (
    "esbuild",
    "rollup",
    "@swc/core",
    "lightningcss",
    "@parcel/watcher",
    "sharp",
    "@napi-rs/canvas",
    "@biomejs/biome",
    "turbo",
    "@tailwindcss/oxide",
    "oxc-parser",
    "@rspack/core",
)
FIELDS = ("os", "cpu", "libc")
VersionKey = tuple[tuple[int, int, int], bool, tuple[tuple[bool, int | str], ...]]


def version_key(version: str) -> VersionKey | None:
    match = SEMVER.fullmatch(version)
    if match is None:
        return None
    major, minor, patch, pre = match.groups()
    identifiers = pre.split(".") if pre else []
    if any(
        value.isdigit() and len(value) > 1 and value.startswith("0")
        for value in identifiers
    ):
        return None
    order = tuple(
        (False, int(value)) if value.isdigit() else (True, value)
        for value in identifiers
    )
    return (int(major), int(minor), int(patch)), pre is None, order


def field_matches(value: str, entries: list[str] | str | None) -> bool:
    if isinstance(entries, str):
        entries = [entries]
    entries = entries or []
    positive = [entry for entry in entries if not entry.startswith("!")]
    return f"!{value}" not in entries and (
        not positive or value in positive or "any" in positive
    )


def platform_matches(manifest: dict[str, Any], target: str, libc: str) -> bool:
    os_name, cpu = target.split()
    return (
        field_matches(os_name, manifest.get("os"))
        and field_matches(cpu, manifest.get("cpu"))
        and (os_name != "linux" or field_matches(libc, manifest.get("libc")))
    )


def satisfies(version: VersionKey, clause: str) -> bool:
    match = re.fullmatch(
        r"(\^|~|>=|<=|>|<|=)?v?([0-9xX*]+(?:\.[0-9xX*]+){0,2})", clause
    )
    if match is None:
        exact = version_key(clause)
        if exact is None:
            raise ValueError("unsupported npm version range")
        return version == exact
    operator, text = match.groups()
    parts = text.lower().split(".")
    count = next((i for i, part in enumerate(parts) if part in ("x", "*")), len(parts))
    if any(part not in ("x", "*") for part in parts[count:]):
        raise ValueError("unsupported npm version range")
    lower = tuple(int(part) for part in parts[:count]) + (0,) * (3 - count)
    current = version[0]
    if operator == "^" or operator == "~" or count < 3:
        if count == 0:
            return True
        index = count - 1
        if operator == "^":
            index = next((i for i in range(count) if lower[i]), count - 1)
        elif operator == "~":
            index = min(1, count - 1)
        upper = lower[:index] + (lower[index] + 1,) + (0,) * (2 - index)
        if operator == ">":
            return current >= upper
        if operator == "<=":
            return current < upper
        if operator == "<":
            return current < lower
        if operator == ">=":
            return current >= lower
        return lower <= current < upper
    return {
        None: current == lower,
        "=": current == lower,
        ">": current > lower,
        ">=": current >= lower,
        "<": current < lower,
        "<=": current <= lower,
    }[operator]


def resolve_range(versions: dict[str, Any], requirement: str) -> str | None:
    branches = []
    for branch in requirement.split("||"):
        branch = re.sub(r"([<>]=?|[~^=])\s+", r"\1", branch.strip())
        if match := re.fullmatch(r"(\S+)\s+-\s+(\S+)", branch):
            branch = f">={match[1]} <={match[2]}"
        branches.append(branch.split() or ["*"])
    eligible = []
    for name in versions:
        key = version_key(name)
        if (
            key
            and key[1]
            and any(
                all(satisfies(key, clause) for clause in branch) for branch in branches
            )
        ):
            eligible.append((key, name))
    return max(eligible)[1] if eligible else None


class Registry:
    def __init__(
        self, client: httpx.Client, workers: int = 4, delay: float = 0.1
    ) -> None:
        self.client = client
        self.workers = workers
        self.delay = delay
        self.errors: dict[str, str] = {}
        self.documents: dict[tuple[str, str], Future[dict[str, Any] | None]] = {}
        self.cache_lock = Lock()
        self.delay_lock = Lock()
        self.requested = False

    def read(self, key: str, path: str, accept: str) -> dict[str, Any] | None:
        cache_key = (path, accept)
        with self.cache_lock:
            pending = self.documents.get(cache_key)
            if pending is None:
                future: Future[dict[str, Any] | None] = Future()
                self.documents[cache_key] = future
        if pending is not None:
            return pending.result()
        try:
            result = self.fetch(key, path, accept)
        except BaseException as error:
            future.set_exception(error)
            raise
        future.set_result(result)
        return result

    def fetch(self, key: str, path: str, accept: str) -> dict[str, Any] | None:
        for attempt in range(3):
            with self.delay_lock:
                if self.requested and self.delay:
                    sleep(self.delay)
                self.requested = True
            try:
                response = self.client.get(
                    f"{REGISTRY}/{path}", headers={"Accept": accept}
                )
                response.raise_for_status()
                payload = response.json()
                if isinstance(payload, dict):
                    return payload
                self.errors[key] = "Invalid registry document"
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                if attempt < 2 and (status == 429 or 500 <= status <= 599):
                    retry_after = error.response.headers.get("Retry-After", "")
                    retry_seconds = (
                        int(retry_after[:3])
                        if retry_after.isascii() and retry_after.isdecimal()
                        else 0
                    )
                    sleep(min(5.0, max(0.25 * 2**attempt, retry_seconds)))
                    continue
                self.errors[key] = f"HTTP {status}"
            except (httpx.HTTPError, ValueError) as error:
                self.errors[key] = type(error).__name__
            break
        return None

    def package(self, name: str, *, full: bool = False) -> dict[str, Any] | None:
        if not NAME.fullmatch(name):
            self.errors[name] = "Invalid npm package name"
            return None
        return self.read(
            name, quote(name, safe="@"), "application/json" if full else ABBREVIATED
        )

    def optional(self, name: str, requirement: str) -> dict[str, Any] | None:
        key = f"{name}@{requirement}"
        if not NAME.fullmatch(name):
            self.errors[key] = "Invalid optional dependency name"
            return None
        package = self.package(name)
        if package is None:
            return None
        versions = package.get("versions", {})
        if not isinstance(versions, dict):
            self.errors[key] = "Missing version metadata"
            return None
        chosen = requirement
        if version_key(chosen) is None:
            try:
                chosen = (
                    package.get("dist-tags", {}).get(requirement)
                    or resolve_range(versions, requirement)
                    or ""
                )
            except (ValueError, AttributeError):
                self.errors[key] = "Unsupported npm version range"
                return None
            if not isinstance(chosen, str) or version_key(chosen) is None:
                self.errors[key] = "No matching optional dependency version"
                return None
        if chosen in versions:
            entry = versions[chosen]
            if isinstance(entry, dict):
                return entry
            self.errors[f"{name}@{chosen}"] = "Invalid version manifest"
            return None
        return self.read(
            f"{name}@{chosen}",
            f"{quote(name, safe='@')}/{quote(chosen, safe='')}",
            "application/json",
        )


def classify(
    manifest: dict[str, Any], registry: Registry, target: str, libc: str
) -> tuple[str, list[str]]:
    if not platform_matches(manifest, target, libc):
        return "gap-direct", []
    incompatible = []
    unknown = False
    matched = False
    dependencies = list((manifest.get("optionalDependencies") or {}).items())
    if registry.workers > 1 and len(dependencies) > 1:
        with ThreadPoolExecutor(max_workers=registry.workers) as executor:
            optionals = list(
                executor.map(lambda dep: registry.optional(*dep), dependencies)
            )
    else:
        optionals = [registry.optional(*dep) for dep in dependencies]
    for (name, _), optional in zip(dependencies, optionals, strict=True):
        if optional is None:
            unknown = True
        elif any(optional.get(field) for field in FIELDS):
            if platform_matches(optional, target, libc):
                matched = True
            else:
                incompatible.append(name)
    if matched:
        return "ok", []
    if unknown:
        return "unknown", []
    return ("gap-native", sorted(incompatible)) if incompatible else ("ok", [])


@dataclass(frozen=True)
class Release:
    version: str
    stable: bool
    status: str
    optional: list[str]


def inspect_package(
    registry: Registry,
    name: str,
    target: str,
    libc: str,
    limit: int,
    include_prereleases: bool,
    skipped: list[str],
    deprecated: list[str],
) -> list[Release]:
    package = registry.package(name)
    if package is None:
        return []
    versions = package.get("versions")
    if not isinstance(versions, dict):
        registry.errors[name] = "Missing version metadata"
        return []
    ranked = []
    for version in versions:
        key = version_key(version)
        if key is None or (not key[1] and not include_prereleases):
            skipped.append(version)
        else:
            ranked.append((key, version))
    ranked.sort(reverse=True)
    stable_versions = [version for key, version in ranked if key[1]][:limit]
    prereleases = [version for key, version in ranked if not key[1]][:limit]
    stable_names = set(stable_versions)
    releases = []
    for version in (*stable_versions, *prereleases):
        stable = version in stable_names
        manifest = versions[version]
        if isinstance(manifest, dict) and any(
            field not in manifest for field in ("os", "cpu", "optionalDependencies")
        ):
            full = registry.package(name, full=True)
            full_versions = full.get("versions") if full else None
            manifest = (
                full_versions.get(version) if isinstance(full_versions, dict) else None
            )
        if not isinstance(manifest, dict):
            registry.errors[f"{name}@{version}"] = "Missing version manifest"
            releases.append(Release(version, stable, "unknown", []))
            continue
        if manifest.get("deprecated"):
            deprecated.append(version)
        try:
            status, optional = classify(manifest, registry, target, libc)
        except (TypeError, AttributeError) as error:
            registry.errors[f"{name}@{version}"] = type(error).__name__
            status, optional = "unknown", []
        releases.append(Release(version, stable, status, optional))
        if status == "ok":
            break
    return releases


def discover(
    registry: Registry,
    names: list[str],
    target: str,
    libc: str = "glibc",
    limit: int = 10,
    include_prereleases: bool = False,
) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = []
    never_available = []
    ok_packages = []
    skipped_releases = {}
    deprecated_releases = {}
    for name in dict.fromkeys(names):
        previous_candidates = len(candidates)
        skipped: list[str] = []
        deprecated: list[str] = []
        releases = inspect_package(
            registry,
            name,
            target,
            libc,
            limit,
            include_prereleases,
            skipped,
            deprecated,
        )
        if skipped:
            skipped_releases[name] = skipped
        if deprecated:
            deprecated_releases[name] = deprecated
        stable = [release for release in releases if release.stable]
        if not releases:
            print(f"{name}: 0 versions examined, unknown", file=sys.stderr)
            continue
        latest = stable[0] if stable else releases[0]
        if latest.status == "ok":
            ok_packages.append(name)
            print(f"{name}: {len(releases)} versions examined, ok", file=sys.stderr)
            continue
        if all(release.status.startswith("gap-") for release in releases):
            never_available.append(
                {
                    "package": name,
                    "versions_checked": len(releases),
                    "latest_version": latest.version,
                    "pattern": latest.status,
                }
            )
        gap: list[str] = []
        for release in stable if latest.status.startswith("gap-") else ():
            if release.status == "unknown":
                break
            if release.status == "ok":
                candidates.append(
                    {
                        "package": name,
                        "pattern": latest.status,
                        "latest_version": latest.version,
                        "newest_older_ok_version": release.version,
                        "gap_range": f">{release.version},<={latest.version}",
                        "versions_in_gap": list(reversed(gap)),
                        **(
                            {"optional_packages": latest.optional}
                            if latest.optional
                            else {}
                        ),
                    }
                )
                break
            gap.append(release.version)
        result = (
            "candidate"
            if len(candidates) > previous_candidates
            else "never_available"
            if all(release.status.startswith("gap-") for release in releases)
            else latest.status
        )
        print(f"{name}: {len(releases)} versions examined, {result}", file=sys.stderr)
    return {
        "target": target,
        "generated_utc": datetime.now(UTC).isoformat(),
        "candidates": candidates,
        "never_available": never_available,
        "ok_packages": ok_packages,
        "skipped_releases": skipped_releases,
        "deprecated_releases": deprecated_releases,
        "errors": dict(sorted(registry.errors.items())),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages", nargs="*")
    parser.add_argument("--packages-file", type=Path)
    parser.add_argument("--target", required=True, choices=TARGETS)
    parser.add_argument("--libc", choices=("glibc", "musl"), default="glibc")
    parser.add_argument(
        "--max-versions",
        type=int,
        default=10,
        help="newest stable releases to check (default: 10)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        choices=range(1, 9),
        default=4,
        help="parallel request workers (default: 4, maximum: 8)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.1,
        help="minimum seconds between request starts (default: 0.1)",
    )
    parser.add_argument("--include-prereleases", action="store_true")
    args = parser.parse_intermixed_args()
    if args.max_versions < 1:
        parser.error("--max-versions must be positive")
    if not math.isfinite(args.delay) or args.delay < 0:
        parser.error("--delay must be finite and non-negative")
    names = args.packages
    if args.packages_file is not None:
        try:
            lines = args.packages_file.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError) as error:
            parser.error(str(error))
        names.extend(name for line in lines if (name := line.partition("#")[0].strip()))
        if not names:
            parser.error("The package list is empty.")
    with httpx.Client(
        timeout=15,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": "ReproProof/npm-gap-finder"},
        transport=httpx.HTTPTransport(retries=0, trust_env=False),
    ) as client:
        result = discover(
            Registry(client, workers=args.workers, delay=args.delay),
            names or list(DEFAULT_PACKAGES),
            args.target,
            args.libc,
            args.max_versions,
            args.include_prereleases,
        )
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
