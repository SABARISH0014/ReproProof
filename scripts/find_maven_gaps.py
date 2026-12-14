"""Find Java runtime gaps by sampling class headers in Maven Central JARs."""

import argparse
import http.client
import io
import json
import math
import re
import struct
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from threading import Lock
from typing import Any

CENTRAL = "https://repo1.maven.org/maven2/"
USER_AGENT = "ReproProof-gap-finder"
JAR_LIMIT = 20 * 1024 * 1024
METADATA_LIMIT = 2 * 1024 * 1024
CLASS_LIMIT = 30
DOCKERFILE = Path(__file__).resolve().parents[1] / "docker/toolchains/maven/Dockerfile"
COORDINATE = re.compile(
    r"([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*):([A-Za-z0-9_-][A-Za-z0-9_.-]*)"
)
VERSION = re.compile(r"([0-9]+(?:\.[0-9]+)*)([A-Za-z0-9._+-]*)")
QUALIFIERS = {
    "alpha": -7,
    "beta": -6,
    "m": -5,
    "milestone": -5,
    "rc": -4,
    "cr": -4,
    "ea": -3,
    "preview": -3,
    "b": -3,
    "snapshot": -2,
    "final": 0,
    "ga": 0,
    "release": 0,
    "sp": 1,
}
PRERELEASE = re.compile(
    r"(?<![a-z])(?:alpha|beta|rc|cr|milestone|snapshot|ea|preview)(?![a-z])"
    r"|(?<![a-z])m[0-9]+|(?<=-)b[0-9]+"
)
DEFAULT_PACKAGES = (
    "ch.qos.logback:logback-classic",
    "ch.qos.logback:logback-core",
    "org.slf4j:slf4j-api",
    "org.mockito:mockito-core",
    "org.junit.jupiter:junit-jupiter-api",
    "org.apache.logging.log4j:log4j-core",
    "com.fasterxml.jackson.core:jackson-databind",
    "com.google.guava:guava",
    "org.springframework:spring-core",
    "org.eclipse.jetty:jetty-server",
    "org.hibernate.orm:hibernate-core",
    "org.apache.commons:commons-lang3",
    "commons-io:commons-io",
    "org.assertj:assertj-core",
    "org.apache.httpcomponents.client5:httpclient5",
    "com.zaxxer:HikariCP",
    "org.jsoup:jsoup",
    "org.apache.maven:maven-core",
    "io.netty:netty-handler",
)
VersionKey = tuple[tuple[int, ...], int, str, tuple[tuple[bool, int | str], ...]]
Fetcher = Callable[[str, int], bytes]


def package_path(package: str) -> tuple[str, str] | None:
    match = COORDINATE.fullmatch(package)
    if match is None:
        return None
    group, artifact = match.groups()
    return f"{group.replace('.', '/')}/{artifact}", artifact


def default_java() -> int:
    try:
        contents = DOCKERFILE.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return 21
    match = re.search(
        r"^ARG BASE_IMAGE=maven:[^\s@]*-eclipse-temurin-([1-9][0-9]*)(?=[-@\s]|$)",
        contents,
        re.MULTILINE,
    )
    return int(match[1]) if match else 21


def version_key(version: str) -> VersionKey | None:
    match = VERSION.fullmatch(version)
    if match is None:
        return None
    try:
        numbers = [int(piece) for piece in match[1].split(".")]
        while len(numbers) > 1 and numbers[-1] == 0:
            numbers.pop()
        tokens = re.findall(r"[a-z]+|[0-9]+", match[2].lower())
        qualifier = tokens[0] if tokens and tokens[0].isalpha() else ""
        rank = QUALIFIERS.get(qualifier, 2) if qualifier else 0
        suffix = tuple(
            (False, int(token)) if token.isdecimal() else (True, token)
            for token in tokens[bool(qualifier) :]
        )
    except ValueError:
        return None
    return tuple(numbers), rank, qualifier if rank == 2 else "", suffix


def metadata_versions(data: bytes) -> list[str]:
    text = data.decode("utf-8-sig")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        raise ValueError("DOCTYPE and entity declarations are forbidden")
    root = ET.fromstring(text)
    versions = root.findall("./{*}versioning/{*}versions/{*}version")
    return list(dict.fromkeys(node.text.strip() for node in versions if node.text))


def jar_java(data: bytes) -> int | None:
    if len(data) > JAR_LIMIT:
        raise ValueError(f"Response exceeds {JAR_LIMIT} bytes")
    major = 0
    with zipfile.ZipFile(io.BytesIO(data)) as jar:
        entries = (
            entry
            for entry in jar.infolist()
            if entry.filename.endswith(".class")
            and not entry.filename.startswith("META-INF/versions/")
            and entry.filename.rsplit("/", 1)[-1]
            not in ("module-info.class", "package-info.class")
        )
        for entry in islice(entries, CLASS_LIMIT):
            if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise ValueError("Unsupported class entry compression")
            with jar.open(entry) as member:
                header = member.read(8)
            if len(header) != 8 or header[:4] != b"\xca\xfe\xba\xbe":
                raise ValueError("Invalid class header")
            class_major = int.from_bytes(header[6:8], "big")
            if class_major < 45:
                raise ValueError("Invalid class major version")
            major = max(major, class_major)
    return major - 44 if major else None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


def fetch(url: str, limit: int) -> bytes:
    if not url.startswith(CENTRAL):
        raise ValueError("URL outside Maven Central")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(request, timeout=15) as response:
            length = response.headers.get("Content-Length")
            if length is not None and int(length) > limit:
                raise ValueError(f"Response exceeds {limit} bytes")
            data = bytearray()
            while chunk := response.read(min(65536, limit + 1 - len(data))):
                data.extend(chunk)
                if len(data) > limit:
                    raise ValueError(f"Response exceeds {limit} bytes")
            return bytes(data)
    except urllib.error.HTTPError as error:
        error.close()
        raise


@dataclass(frozen=True)
class Release:
    version: str
    java: int | None


class Registry:
    def __init__(self, fetcher: Fetcher, delay: float = 0.2) -> None:
        self.fetcher = fetcher
        self.delay = delay
        self.pace = Lock()
        self.next_request = 0.0
        self.levels: dict[tuple[str, str], tuple[int | None, str | None]] = {}

    def read(self, path: str, limit: int) -> bytes:
        with self.pace:
            wait = self.next_request - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.next_request = time.monotonic() + self.delay
        return self.fetcher(CENTRAL + path, limit)

    def java_level(
        self, package: str, path: str, artifact: str, version: str
    ) -> tuple[int | None, str | None]:
        key = package, version
        if key not in self.levels:
            try:
                level = jar_java(
                    self.read(f"{path}/{version}/{artifact}-{version}.jar", JAR_LIMIT)
                )
                self.levels[key] = level, None
            except (
                OSError,
                http.client.HTTPException,
                ValueError,
                zipfile.BadZipFile,
                zipfile.LargeZipFile,
                RuntimeError,
                EOFError,
                struct.error,
                zlib.error,
            ) as error:
                self.levels[key] = None, error_message(error)
        return self.levels[key]


def error_message(error: Exception) -> str:
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code}"
    if isinstance(error, ValueError):
        return str(error)
    return type(error).__name__


@dataclass
class Scan:
    releases: list[Release]
    skipped: list[str]
    error: dict[str, str] | None = None


def inspect_package(
    registry: Registry,
    package: str,
    java: int,
    limit: int,
    include_prereleases: bool,
) -> Scan:
    scan = Scan([], [])
    location = package_path(package)
    if location is None:
        scan.error = {"package": package, "error": "Invalid Maven coordinate"}
        return scan
    path, artifact = location
    try:
        versions = metadata_versions(
            registry.read(f"{path}/maven-metadata.xml", METADATA_LIMIT)
        )
    except (OSError, http.client.HTTPException, ValueError, ET.ParseError) as error:
        scan.error = {"package": package, "error": error_message(error)}
        return scan
    ranked = []
    for version in versions:
        key = version_key(version)
        if key is None or (
            not include_prereleases and PRERELEASE.search(version.lower())
        ):
            scan.skipped.append(version)
        else:
            ranked.append((key, version))
    ranked.sort(reverse=True)
    for _, version in ranked[:limit]:
        level, error_text = registry.java_level(package, path, artifact, version)
        scan.releases.append(Release(version, level))
        if error_text is not None:
            scan.error = {"package": package, "version": version, "error": error_text}
        if level is None or level <= java:
            break
    return scan


def discover(
    registry: Registry,
    packages: list[str],
    java: int,
    limit: int = 10,
    include_prereleases: bool = False,
    workers: int = 4,
) -> dict[str, Any]:
    def inspect(package: str) -> Scan:
        return inspect_package(registry, package, java, limit, include_prereleases)

    report: dict[str, Any] = {
        "java": java,
        "generated_utc": datetime.now(UTC).isoformat(),
        "candidates": [],
        "never_available": [],
        "ok_packages": [],
        "unknown": [],
        "skipped_releases": {},
        "errors": [],
    }
    names = list(dict.fromkeys(packages))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for package, scan in zip(names, executor.map(inspect, names), strict=True):
            releases = scan.releases
            summary: dict[str, Any] = {
                "package": package,
                "versions_checked": len(releases),
            }
            if scan.skipped:
                report["skipped_releases"][package] = scan.skipped
            if scan.error is not None:
                report["errors"].append(scan.error)
            if releases:
                latest, oldest = releases[0], releases[-1]
                summary.update(latest_version=latest.version, latest_java=latest.java)
            if not releases or oldest.java is None:
                result, bucket = "unknown", "unknown"
            elif len(releases) == 1 and oldest.java <= java:
                result, bucket = "ok", "ok_packages"
            elif oldest.java <= java:
                result, bucket = "candidate", "candidates"
                summary.update(
                    pattern="gap-runtime",
                    newest_older_ok_version=oldest.version,
                    newest_older_ok_java=oldest.java,
                    gap_range=f">{oldest.version},<={latest.version}",
                )
            else:
                result, bucket = "never_available", "never_available"
            report[bucket].append(summary)
            print(
                f"{package}: {len(releases)} versions examined, {result}",
                file=sys.stderr,
            )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages", nargs="*", metavar="groupId:artifactId")
    parser.add_argument("--packages-file", type=Path)
    parser.add_argument(
        "--java",
        type=int,
        default=None,
        metavar="N",
        help="target Java major (defaults to the Maven toolchain image, or 21 if unavailable)",
    )
    parser.add_argument("--max-versions", type=int, default=10)
    parser.add_argument("--include-prereleases", action="store_true")
    parser.add_argument(
        "--delay",
        type=float,
        default=0.2,
        help="seconds between requests (default: 0.2)",
    )
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_intermixed_args()
    java = args.java if args.java is not None else default_java()
    if min(java, args.max_versions, args.workers) < 1:
        parser.error("--java, --max-versions, and --workers must be positive")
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
    result = discover(
        Registry(fetch, args.delay),
        names or list(DEFAULT_PACKAGES),
        java,
        args.max_versions,
        args.include_prereleases,
        args.workers,
    )
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
