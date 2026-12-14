"""Probe ConanCenter installs with the fixed benchmark profile inside the container."""

import argparse
import configparser
import json
import os
import platform
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

CONAN = "/tmp/tools/bin/conan"
REMOTE = "conancenter"
NAME = re.compile(r"[a-z0-9][a-z0-9_.+-]*")
VERSION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]*")
PRERELEASE = re.compile(r"alpha|beta|rc|pre|dev", re.IGNORECASE)
NETWORK = re.compile(
    r"Temporary failure in name resolution|Name or service not known|"
    r"Could not resolve host|timed out|Connection refused|Connection reset|"
    r"Network is unreachable|No route to host|SSL(?:Error|Exception)|"
    r"TLS handshake|UnknownHostException",
    re.IGNORECASE,
)
WINDOW_NOTE = (
    "never_available only covers the checked window; an older release may work."
)
Runner = Callable[[list[str], dict[str, str]], subprocess.CompletedProcess[str]]


def run_conan(
    command: list[str], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [CONAN, *command],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def listed_versions(stdout: str, package: str) -> list[str]:
    document = json.loads(stdout)
    entries = document.get(REMOTE) if isinstance(document, dict) else None
    if not isinstance(entries, dict):
        raise TypeError("Missing ConanCenter version listing")
    versions = []
    for reference in entries:
        name, _, version = reference.partition("/")
        if name == package and VERSION.fullmatch(version):
            versions.append(version)
    return versions


def output_text(result: subprocess.CompletedProcess[str]) -> str:
    return f"{result.stdout}\n{result.stderr}"


def error_details(output: str, fallback: str) -> tuple[str, str]:
    network = next(
        (line.strip() for line in output.splitlines() if NETWORK.search(line)), ""
    )
    if network:
        return "infrastructure", network
    errors = [
        line.strip()
        for line in output.splitlines()
        if line.lstrip().startswith("ERROR:")
    ]
    return "conan", errors[-1] if errors else fallback


def install_result(
    result: subprocess.CompletedProcess[str], reference: str
) -> tuple[str, str]:
    output = output_text(result)
    kind, reason = error_details(output, f"Conan install exited {result.returncode}")
    if kind == "infrastructure":
        return kind, reason
    if result.returncode == 0 and "Install finished successfully" in output:
        return "ok", ""
    if result.returncode != 0:
        invalid = re.search(
            rf"^\s*{re.escape(reference)}:\s+Invalid:\s*([^\r\n]+)",
            output,
            re.MULTILINE,
        )
        if "ERROR: There are invalid packages:" in output and invalid:
            return "invalid", invalid[1].strip()
        if "Missing binary" in output:
            return "missing_binary", "Missing binary"
    return "conan", reason


def inspect_package(
    run: Callable[[list[str]], subprocess.CompletedProcess[str]],
    package: str,
    profile_path: Path,
    output: Path,
    limit: int,
    include_prereleases: bool,
) -> tuple[str, dict[str, object], list[str]]:
    row: dict[str, object] = {"package": package, "versions_examined": 0}
    if not NAME.fullmatch(package):
        return (
            "error",
            {**row, "kind": "input", "error": "Invalid Conan package name"},
            [],
        )
    listing = run(["list", f"{package}/*", "-r=conancenter", "--format=json"])
    kind, reason = error_details(
        output_text(listing), f"Conan list exited {listing.returncode}"
    )
    if listing.returncode or kind == "infrastructure":
        return "error", {**row, "kind": kind, "error": reason}, []
    try:
        versions = listed_versions(listing.stdout, package)
    except (TypeError, ValueError):
        return "error", {**row, "kind": "conan", "error": "Invalid Conan list JSON"}, []
    skipped = [
        version
        for version in versions
        if not include_prereleases and PRERELEASE.search(version)
    ]
    excluded = set(skipped)
    eligible = [version for version in reversed(versions) if version not in excluded][
        :limit
    ]
    if not eligible:
        description = (
            "No eligible versions" if versions else "Package not found on ConanCenter"
        )
        return "error", {**row, "kind": "conan", "error": description}, skipped
    latest = eligible[0]
    row["latest_version"] = latest
    for count, version in enumerate(eligible, start=1):
        reference = f"{package}/{version}"
        result = run(
            [
                "install",
                f"--requires={reference}",
                "--build=never",
                "--output-folder",
                str(output),
                f"-pr:h={profile_path}",
                f"-pr:b={profile_path}",
            ]
        )
        status, reason = install_result(result, reference)
        row["versions_examined"] = count
        if status == "ok":
            if count == 1:
                return "ok", row, skipped
            row.update(
                newest_older_ok_version=version, gap_range=f">{version},<={latest}"
            )
            return "candidate", row, skipped
        if status == "missing_binary":
            return status, {**row, "version": version, "reason": reason}, skipped
        if status != "invalid":
            return (
                "error",
                {**row, "version": version, "kind": status, "error": reason},
                skipped,
            )
        if count == 1:
            row["latest_reason"] = reason
    return "never_available", row, skipped


def discover(
    packages: list[str],
    profile_path: Path,
    work: Path,
    limit: int = 10,
    include_prereleases: bool = False,
    runner: Runner = run_conan,
) -> dict[str, Any]:
    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        return runner(command, env)

    env = {**os.environ, "CONAN_HOME": str(work / "conan-home")}
    profile = configparser.ConfigParser(interpolation=None)
    with profile_path.open(encoding="utf-8") as stream:
        profile.read_file(stream)
    tool = run(["--version"])
    if tool.returncode or not tool.stdout.strip().startswith("Conan version "):
        raise ValueError("Could not determine the Conan version")
    report: dict[str, Any] = {
        "generated_utc": datetime.now(UTC).isoformat(),
        "profile": dict(profile["settings"]),
        "tool_versions": {
            "conan": tool.stdout.strip().removeprefix("Conan version "),
            "python": platform.python_version(),
        },
        "never_available_note": WINDOW_NOTE,
        "ok_packages": [],
        "candidates": [],
        "never_available": [],
        "missing_binary": [],
        "errors": [],
        "skipped_releases": {},
    }
    for package in dict.fromkeys(packages):
        try:
            status, entry, skipped = inspect_package(
                run,
                package,
                profile_path,
                work / "out",
                limit,
                include_prereleases,
            )
        except OSError as error:
            status, entry, skipped = (
                "error",
                {
                    "package": package,
                    "versions_examined": 0,
                    "kind": "infrastructure",
                    "error": type(error).__name__,
                },
                [],
            )
        bucket = {
            "ok": "ok_packages",
            "candidate": "candidates",
            "error": "errors",
        }.get(status, status)
        report[bucket].append(entry)
        if skipped:
            report["skipped_releases"][package] = skipped
        print(
            f"{package}: {entry['versions_examined']} versions examined, {status}",
            file=sys.stderr,
            flush=True,
        )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("profile", type=Path)
    args = parser.parse_args()
    try:
        options = json.loads(args.request.read_bytes())
        with TemporaryDirectory(
            prefix="reproproof-conan-", ignore_cleanup_errors=True
        ) as work:
            report = discover(
                options["packages"],
                args.profile,
                Path(work),
                options["max_versions"],
                options["include_prereleases"],
            )
    except (OSError, ValueError, KeyError, configparser.Error) as error:
        print(f"Conan probe failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
