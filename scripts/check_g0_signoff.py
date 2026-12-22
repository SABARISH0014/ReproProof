"""Check the G0 sign-off document offline."""

import ipaddress
import json
import re
import sys
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import TypedDict

from reproproof.credential_patterns import CREDENTIAL_PATTERNS

ROOT = Path(__file__).resolve().parents[1]
SIGNOFF = "docs/g0-signoff.md"
SPIKES = tuple(f"S{index}" for index in range(1, 9))
STATUSES = {"passed", "partly", "open"}
VERIFIED_CASES = (
    "s5b_verify_py-orjson-ppc64le-repair",
    "s5b_verify_py-orjson-ppc64le-compatible",
    "s5b_verify_py-pyyaml-ppc64le-unrepairable",
    "s7_verify_npm-esbuild-ppc64le-repair",
    "s7_verify_npm-esbuild-ppc64le-compatible",
    "s7_verify_npm-lightningcss-ppc64le-unrepairable",
    "cargo_verify_cargo-tokio-arm64-repair",
    "cargo_verify_cargo-tokio-arm64-compatible",
    "go_verify_go-chi-arm64-repair",
    "go_verify_go-chi-arm64-compatible",
    "maven_verify_maven-logback-arm64-repair",
    "maven_verify_maven-logback-arm64-compatible",
    "conan_verify_conan-ut-arm64-repair",
    "conan_verify_conan-ut-arm64-compatible",
)
# The page must link each of these, and each must exist.
REQUIRED_EVIDENCE = (
    "evidence/s4_summary.json",
    "evidence/s4_rust_amd64.json",
    "evidence/s4_rust_amd64_native.json",
    "evidence/s4_rust_amd64_qemu.txt",
    "evidence/s4_rust_arm64.json",
    *(f"evidence/{name}.json" for name in VERIFIED_CASES),
)
EVIDENCE = re.compile(r"(?<![\w/])(?:docs/)?(evidence/[^\s<>\x60)\]|,;]+)")
ROW = re.compile(r"^\s*\|\s*(S[1-8])\s*\|\s*([^|]*)", re.IGNORECASE)
RESTRICTED = {
    "placeholder": r"\b(?:TODO|TBD|fill[\s_-]+in)\b|<!--\s*-->|<>\s*",
    **CREDENTIAL_PATTERNS,
    "account ID": r"(?<!\d)\d{12}(?!\d)",
    "tunnel hostname": r"(?<![\w.-])(?!api\.trycloudflare\.com\b)(?:[\w-]+\.)+trycloudflare\.com\b",
}
IP_CANDIDATE = re.compile(
    r"(?<![\w.:])(?:\d{1,3}(?:\.\d{1,3}){3}(?!\w|\.\d)|"
    r"[a-f0-9]*:[a-f0-9:.]*:[a-f0-9:.]*(?![\w:]))",
    re.IGNORECASE,
)
RELEASE_SUFFIX = re.compile(r"-[a-zA-Z]")
VERSION_LABEL = re.compile(r"\bversion(?:[\"']?\s*[:=]\s*|\s+)[\"']?$", re.IGNORECASE)


class Report(TypedDict):
    passed: bool
    statuses: dict[str, str]
    evidence_paths_checked: int
    errors: list[str]


def has_ip_address(line: str, *, allow_release_versions: bool = False) -> bool:
    for match in IP_CANDIDATE.finditer(line):
        try:
            address = ipaddress.ip_address(match[0].rstrip("."))
        except ValueError:
            continue
        if (
            allow_release_versions
            and isinstance(address, ipaddress.IPv4Address)
            and (
                RELEASE_SUFFIX.match(line, match.end())
                or (
                    VERSION_LABEL.search(line, 0, match.start())
                    and not line[match.end() :].startswith(":")
                )
            )
        ):
            continue
        return True
    return False


def evidence_file(root: Path, reference: str) -> bool:
    relative = PurePosixPath(reference)
    if ".." in relative.parts or "\\" in reference:
        return False
    directory = root / "docs/evidence"
    try:
        target = (root / "docs" / relative).resolve()
        return directory in target.parents and target.is_file()
    except (OSError, RuntimeError):
        return False


def check_repository(root: Path) -> Report:
    errors: list[str] = []
    statuses: dict[str, str] = {}
    rows: Counter[str] = Counter()
    paths: dict[str, int] = {}
    root = root.resolve()
    try:
        lines = (root / SIGNOFF).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        errors.append(f"Unable to read {SIGNOFF}")
        lines = []
    for number, line in enumerate(lines, 1):
        if row := ROW.match(line):
            spike, status = row[1].upper(), row[2].strip()
            rows[spike] += 1
            if status in STATUSES:
                statuses[spike] = status
            else:
                errors.append(
                    f"Line {number}: {spike} requires passed, partly, or open"
                )
        for label, pattern in RESTRICTED.items():
            if re.search(pattern, line, re.IGNORECASE):
                errors.append(f"Line {number}: {label} found")
        if has_ip_address(line):
            errors.append(f"Line {number}: IP address found")
        for match in EVIDENCE.finditer(line):
            reference = match[1].split("#", 1)[0].rstrip(".")
            paths.setdefault(reference, number)
    for spike in SPIKES:
        if rows[spike] == 0:
            errors.append(f"Missing {spike} row")
        elif rows[spike] > 1:
            errors.append(f"Duplicate {spike} rows")
    for reference in REQUIRED_EVIDENCE:
        if reference not in paths:
            errors.append(f"Required evidence is not linked: {reference}")
    for reference, number in paths.items():
        if not evidence_file(root, reference):
            errors.append(
                f"Line {number}: evidence path is missing or outside docs/evidence"
            )
    return {
        "passed": not errors,
        "statuses": statuses,
        "evidence_paths_checked": len(paths),
        "errors": errors,
    }


def main() -> int:
    report = check_repository(ROOT)
    print(json.dumps(report, indent=2))
    print(f"{'Spike':<8} Status", file=sys.stderr)
    for spike in SPIKES:
        print(
            f"{spike:<8} {report['statuses'].get(spike, 'invalid or missing')}",
            file=sys.stderr,
        )
    for error in report["errors"]:
        print(error, file=sys.stderr)
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
