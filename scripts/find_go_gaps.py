"""Find Go toolchain gaps using public module proxy metadata."""

import argparse
import json
import math
import re
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING or __package__:
    from .find_npm_gaps import VersionKey, version_key
else:
    from find_npm_gaps import VersionKey, version_key

PROXY = "https://proxy.golang.org"
USER_AGENT = "reproproof-research (https://github.com/SABARISH0014/ReproProof)"
GO_DOCKERFILE = Path(__file__).resolve().parents[1] / "docker/toolchains/go/Dockerfile"
MODULE = re.compile(r"[a-z0-9.-]+(?:/[A-Za-z0-9._~-]+)*")
GO_VERSION = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*)|(beta|rc)([1-9][0-9]*))?"
)
PSEUDO_VERSION = re.compile(
    r"v[0-9]+\.[0-9]+\.[0-9]+-(?:(?:[0-9A-Za-z.-]+\.)?0\.)?"
    r"[0-9]{14}-[0-9a-f]{12}(?:\+incompatible)?"
)
DEFAULT_PACKAGES = (
    "github.com/spf13/cobra",
    "github.com/stretchr/testify",
    "github.com/gin-gonic/gin",
    "golang.org/x/net",
    "golang.org/x/sys",
    "golang.org/x/text",
    "github.com/google/uuid",
    "github.com/rs/zerolog",
    "go.uber.org/zap",
    "github.com/prometheus/client_golang",
    "github.com/sirupsen/logrus",
    "google.golang.org/grpc",
    "google.golang.org/protobuf",
    "github.com/go-chi/chi/v5",
    "github.com/BurntSushi/toml",
    "gopkg.in/yaml.v3",
)
GoVersion = tuple[int, int, int, int]


def encode_module(module: str) -> str | None:
    parts = module.split("/")
    if (
        not MODULE.fullmatch(module)
        or "." not in parts[0]
        or any(part.startswith(".") or part.endswith(".") for part in parts)
    ):
        return None
    return re.sub(r"[A-Z]", lambda match: "!" + match[0].lower(), module)


def go_version(value: str) -> GoVersion | None:
    match = GO_VERSION.fullmatch(value.removeprefix("go"))
    if match is None:
        return None
    try:
        major, minor = int(match[1]), int(match[2])
        if match[4]:
            return major, minor, -2 if match[4] == "beta" else -1, int(match[5])
        if match[3] is None and (major, minor) >= (1, 21):
            return major, minor, -3, 0
        return major, minor, int(match[3] or "0"), 0
    except ValueError:
        return None


def default_go() -> str | None:
    try:
        contents = GO_DOCKERFILE.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    match = re.search(
        r"^ARG BASE_IMAGE=golang:([0-9]+\.[0-9]+(?:\.[0-9]+)?)(?=[-@\s]|$)",
        contents,
        re.MULTILINE,
    )
    return match[1] if match else None


def minimum_go(manifest: str) -> tuple[str, GoVersion]:
    directives: dict[str, str] = {}
    in_block = False
    for line in manifest.splitlines():
        fields = line.partition("//")[0].split()
        if in_block:
            in_block = fields != [")"]
        elif fields and fields[0] in ("go", "toolchain"):
            if len(fields) != 2 or fields[0] in directives:
                raise ValueError("Invalid Go or toolchain directive")
            directives[fields[0]] = fields[1]
        elif fields and fields[-1] == "(":
            in_block = True
    language = directives.get("go", "1.16")
    minimum = go_version(language)
    if minimum is None or language.startswith("go"):
        raise ValueError("Invalid go directive")
    toolchain = directives.get("toolchain", "default")
    if toolchain != "default":
        toolchain_base = toolchain.partition("-")[0]
        suggested = go_version(toolchain_base)
        if not toolchain.startswith("go") or suggested is None:
            raise ValueError("Invalid toolchain directive")
        if suggested > minimum:
            return toolchain_base.removeprefix("go"), suggested
    return language, minimum


@dataclass(frozen=True)
class Release:
    version: str
    minimum: str
    is_gap: bool


class Registry:
    def __init__(self, client: httpx.Client, delay: float = 0.2) -> None:
        self.client = client
        self.delay = delay
        self.errors: dict[str, str] = {}
        self.requested = False

    def read(self, key: str, module: str, resource: str) -> str | None:
        if self.requested:
            time.sleep(self.delay)
        self.requested = True
        try:
            response = self.client.get(
                f"{PROXY}/{module}/@v/{resource}",
                headers={"Accept": "text/plain", "User-Agent": USER_AGENT},
            )
            response.raise_for_status()
            return response.text
        except httpx.HTTPStatusError as error:
            self.errors[key] = f"HTTP {error.response.status_code}"
        except httpx.HTTPError as error:
            self.errors[key] = type(error).__name__
        return None


def release_key(version: str) -> VersionKey | None:
    if not version.startswith("v") or PSEUDO_VERSION.fullmatch(version):
        return None
    tag = version[1:].removesuffix("+incompatible")
    if "+" in tag:
        return None
    try:
        return version_key(tag)
    except ValueError:
        return None


def inspect_package(
    registry: Registry,
    name: str,
    toolchain: GoVersion,
    limit: int,
    include_prereleases: bool,
    skipped: list[str],
) -> tuple[list[Release], bool]:
    module = encode_module(name)
    if module is None:
        registry.errors[name] = "Invalid Go module path"
        return [], False
    listing = registry.read(name, module, "list")
    if listing is None:
        return [], False
    ranked = []
    for version in dict.fromkeys(listing.split()):
        key = release_key(version)
        if key is None or (not key[1] and not include_prereleases):
            skipped.append(version)
        else:
            ranked.append((key, version))
    ranked.sort(reverse=True)
    releases: list[Release] = []
    for _, version in ranked[:limit]:
        key_name = f"{name}@{version}"
        manifest = registry.read(key_name, module, f"{version}.mod")
        if manifest is None:
            return releases, False
        try:
            minimum, required = minimum_go(manifest)
        except ValueError as error:
            registry.errors[key_name] = str(error)
            return releases, False
        releases.append(Release(version, minimum, required > toolchain))
        if required <= toolchain:
            break
    return releases, True


def discover(
    registry: Registry,
    names: list[str],
    go: str,
    toolchain: GoVersion,
    limit: int = 10,
    include_prereleases: bool = False,
) -> dict[str, Any]:
    candidates = []
    never_available = []
    ok_packages = []
    skipped_releases = {}
    for name in dict.fromkeys(names):
        skipped: list[str] = []
        releases, complete = inspect_package(
            registry, name, toolchain, limit, include_prereleases, skipped
        )
        if skipped:
            skipped_releases[name] = skipped
        if not releases or not complete:
            print(
                f"{name}: {len(releases)} versions examined, unknown", file=sys.stderr
            )
            continue
        latest, oldest = releases[0], releases[-1]
        latest_info = {
            "module": name,
            "latest_version": latest.version,
            "latest_go": latest.minimum,
        }
        if not latest.is_gap:
            result = "ok"
            ok_packages.append(name)
        elif not oldest.is_gap:
            result = "candidate"
            candidates.append(
                {
                    **latest_info,
                    "pattern": "gap-runtime",
                    "newest_older_ok_version": oldest.version,
                    "newest_older_ok_go": oldest.minimum,
                    "gap_range": f">{oldest.version},<={latest.version}",
                    "versions_in_gap": [
                        release.version for release in reversed(releases[:-1])
                    ],
                }
            )
        else:
            result = "never_available"
            never_available.append({**latest_info, "versions_checked": len(releases)})
        print(f"{name}: {len(releases)} versions examined, {result}", file=sys.stderr)
    return {
        "go": go,
        "generated_utc": datetime.now(UTC).isoformat(),
        "candidates": candidates,
        "never_available": never_available,
        "ok_packages": ok_packages,
        "skipped_releases": skipped_releases,
        "errors": dict(sorted(registry.errors.items())),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages", nargs="*")
    parser.add_argument("--packages-file", type=Path)
    parser.add_argument("--go", metavar="VERSION")
    parser.add_argument("--max-versions", type=int, default=10)
    parser.add_argument("--include-prereleases", action="store_true")
    parser.add_argument(
        "--delay",
        type=float,
        default=0.2,
        help="seconds between requests (default: 0.2, minimum: 0.1)",
    )
    args = parser.parse_intermixed_args()
    if args.max_versions < 1:
        parser.error("--max-versions must be positive")
    if not math.isfinite(args.delay) or args.delay < 0.1:
        parser.error("--delay must be finite and at least 0.1 seconds")
    go = args.go if args.go is not None else default_go()
    if go is None:
        parser.error("Could not derive the Go image version. Specify --go VERSION.")
    toolchain = go_version(go)
    if toolchain is None:
        parser.error("--go must be a Go version such as 1.22 or go1.22.3")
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
            go,
            toolchain,
            args.max_versions,
            args.include_prereleases,
        )
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
