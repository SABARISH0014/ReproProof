"""Find Rust compiler version gaps using crates.io release metadata."""

import argparse
import json
import math
import re
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

if TYPE_CHECKING or __package__:
    from .find_npm_gaps import VersionKey, version_key
else:
    from find_npm_gaps import VersionKey, version_key

REGISTRY = "https://crates.io"
USER_AGENT = "reproproof-research (https://github.com/SABARISH0014/ReproProof)"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
RUST_VERSION = re.compile(r"([0-9]+)\.([0-9]+)(?:\.([0-9]+))?")
RUST_DOCKERFILE = (
    Path(__file__).resolve().parents[1] / "docker/toolchains/rust/Dockerfile"
)
DEFAULT_PACKAGES = (
    "anyhow",
    "axum",
    "bytes",
    "clap",
    "csv",
    "futures",
    "image",
    "rand",
    "rayon",
    "regex",
    "reqwest",
    "serde",
    "serde_json",
    "time",
    "tokio",
)
CompilerVersion = tuple[int, int, int]


def compiler_version(value: str) -> CompilerVersion | None:
    match = RUST_VERSION.fullmatch(value)
    if match is None:
        return None
    try:
        return int(match[1]), int(match[2]), int(match[3] or "0")
    except ValueError:
        return None


def default_rustc() -> str | None:
    try:
        contents = RUST_DOCKERFILE.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    match = re.search(
        r"^ARG BASE_IMAGE=rust:([0-9]+\.[0-9]+(?:\.[0-9]+)?)(?=[-@\s]|$)",
        contents,
        re.MULTILINE,
    )
    return match[1] if match else None


@dataclass(frozen=True)
class Release:
    version: str
    msrv: str | None
    status: str


def next_page(payload: dict[str, Any], path: str) -> str:
    meta = payload.get("meta")
    links = payload.get("links")
    cursor = meta.get("next_page") if isinstance(meta, dict) else None
    if cursor is None and isinstance(links, dict):
        cursor = links.get("next")
    if cursor is None or cursor == "":
        return ""
    if type(cursor) is int and cursor > 0:
        return f"?page={cursor}"
    if not isinstance(cursor, str):
        raise TypeError("Invalid pagination cursor")
    if cursor.isascii() and cursor.isdecimal():
        return f"?page={cursor}"
    parsed = urlsplit(cursor)
    if (
        (parsed.scheme, parsed.netloc) not in (("", ""), ("https", "crates.io"))
        or parsed.path not in ("", path)
        or not parsed.query
        or parsed.fragment
    ):
        raise ValueError("Invalid pagination cursor")
    return f"?{parsed.query}"


class Registry:
    def __init__(self, client: httpx.Client, delay: float = 1.0) -> None:
        self.client = client
        self.delay = delay
        self.errors: dict[str, str] = {}
        self.requested = False

    def pages(self, name: str) -> Iterator[list[object]]:
        if not NAME.fullmatch(name):
            self.errors[name] = "Invalid crate name"
            return
        path = f"/api/v1/crates/{name}/versions"
        query = ""
        seen: set[str] = set()
        while query not in seen:
            seen.add(query)
            if self.requested:
                time.sleep(self.delay)
            self.requested = True
            try:
                response = self.client.get(
                    f"{REGISTRY}{path}{query}",
                    headers={"Accept": "application/json", "User-Agent": USER_AGENT},
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(
                    payload.get("versions"), list
                ):
                    self.errors[name] = "Missing version metadata"
                    return
                yield payload["versions"]
                query = next_page(payload, path)
                if not query:
                    return
            except httpx.HTTPStatusError as error:
                self.errors[name] = f"HTTP {error.response.status_code}"
                return
            except (httpx.HTTPError, TypeError, ValueError) as error:
                self.errors[name] = type(error).__name__
                return
        self.errors[name] = "Repeated pagination cursor"


def inspect_package(
    registry: Registry,
    name: str,
    rustc: CompilerVersion,
    limit: int,
    include_yanked: bool,
    include_prereleases: bool,
    skipped: list[str],
) -> list[Release]:
    releases: list[Release] = []
    seen: set[str] = set()
    for page in registry.pages(name):
        ranked: list[tuple[VersionKey, str, str, dict[str, Any]]] = []
        for entry in page:
            if not isinstance(entry, dict) or not isinstance(entry.get("num"), str):
                registry.errors[name] = "Invalid release metadata"
                continue
            version = entry["num"]
            if version in seen:
                continue
            seen.add(version)
            key = version_key(version)
            if (
                key is None
                or (not key[1] and not include_prereleases)
                or (entry.get("yanked") and not include_yanked)
            ):
                skipped.append(version)
                continue
            created = entry.get("created_at")
            ranked.append(
                (key, created if isinstance(created, str) else "", version, entry)
            )
        ranked.sort(key=lambda row: row[:3], reverse=True)
        for _, _, version, entry in ranked:
            msrv = entry.get("rust_version")
            minimum = compiler_version(msrv) if isinstance(msrv, str) else None
            if msrv is not None and minimum is None:
                registry.errors[f"{name}@{version}"] = "Invalid MSRV"
            status = (
                "unknown_msrv"
                if minimum is None
                else "ok"
                if minimum <= rustc
                else "gap-runtime"
            )
            releases.append(
                Release(version, msrv if isinstance(msrv, str) else None, status)
            )
            if (
                status == "ok"
                or len(releases) == limit
                or (len(releases) == 1 and status == "unknown_msrv")
            ):
                return releases
    return releases


def discover(
    registry: Registry,
    names: list[str],
    rustc: str,
    toolchain: CompilerVersion,
    limit: int = 10,
    include_yanked: bool = False,
    include_prereleases: bool = False,
) -> dict[str, Any]:
    candidates = []
    never_available = []
    ok_packages = []
    unknown_msrv = []
    skipped_releases = {}
    for name in dict.fromkeys(names):
        skipped: list[str] = []
        releases = inspect_package(
            registry,
            name,
            toolchain,
            limit,
            include_yanked,
            include_prereleases,
            skipped,
        )
        if skipped:
            skipped_releases[name] = skipped
        if not releases:
            print(f"{name}: 0 versions examined, unknown", file=sys.stderr)
            continue
        latest, oldest = releases[0], releases[-1]
        result = latest.status
        if any(release.status == "unknown_msrv" for release in releases):
            unknown_msrv.append(name)
        latest_info = {
            "package": name,
            "latest_version": latest.version,
            "latest_msrv": latest.msrv,
        }
        if latest.status == "ok":
            ok_packages.append(name)
        elif latest.status == "gap-runtime":
            if oldest.status == "ok":
                result = "candidate"
                candidates.append(
                    {
                        **latest_info,
                        "pattern": latest.status,
                        "newest_older_ok_version": oldest.version,
                        "newest_older_ok_msrv": oldest.msrv,
                        "gap_range": f">{oldest.version},<={latest.version}",
                        "versions_in_gap": [
                            release.version
                            for release in reversed(releases)
                            if release.status == "gap-runtime"
                        ],
                    }
                )
            elif name not in registry.errors:
                result = "never_available"
                never_available.append(
                    {**latest_info, "versions_checked": len(releases)}
                )
        print(f"{name}: {len(releases)} versions examined, {result}", file=sys.stderr)
    return {
        "rustc": rustc,
        "generated_utc": datetime.now(UTC).isoformat(),
        "candidates": candidates,
        "never_available": never_available,
        "ok_packages": ok_packages,
        "unknown_msrv": unknown_msrv,
        "skipped_releases": skipped_releases,
        "errors": dict(sorted(registry.errors.items())),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages", nargs="*")
    parser.add_argument("--packages-file", type=Path)
    parser.add_argument("--rustc", metavar="VERSION")
    parser.add_argument("--max-versions", type=int, default=10)
    parser.add_argument(
        "--delay", type=float, default=1.0, help="seconds between requests (minimum: 1)"
    )
    parser.add_argument("--include-yanked", action="store_true")
    parser.add_argument("--include-prereleases", action="store_true")
    args = parser.parse_intermixed_args()
    if args.max_versions < 1:
        parser.error("--max-versions must be positive")
    if not math.isfinite(args.delay) or args.delay < 1:
        parser.error("--delay must be finite and at least 1 second")
    rustc = args.rustc if args.rustc is not None else default_rustc()
    if rustc is None:
        parser.error(
            "Could not derive the Rust image version. Specify --rustc VERSION."
        )
    toolchain = compiler_version(rustc)
    if toolchain is None:
        parser.error("--rustc must be x.y or x.y.z")
    names = args.packages
    if args.packages_file is not None:
        try:
            lines = args.packages_file.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError) as error:
            parser.error(str(error))
        names.extend(name for line in lines if (name := line.partition("#")[0].strip()))
        if not names:
            parser.error("The package list is empty.")
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
        result = discover(
            Registry(client, delay=args.delay),
            names or list(DEFAULT_PACKAGES),
            rustc,
            toolchain,
            args.max_versions,
            args.include_yanked,
            args.include_prereleases,
        )
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
