"""Check the G0 sign-off document offline."""

import ipaddress
import json
import re
import sys
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import TypedDict

from reproproof.cases import CaseSpec
from reproproof.credential_patterns import CREDENTIAL_PATTERNS

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.verify_case import pinned_image

ROOT = Path(__file__).resolve().parents[1]
SIGNOFF = "docs/g0-signoff.md"
SPIKES = tuple(f"S{index}" for index in range(1, 9))
STATUSES = {"passed", "partly", "open"}
VERIFIED_CASES = (
    "s5b_verify_py-orjson-ppc64le-repair",
    "s5b_verify_py-orjson-ppc64le-compatible",
    "s5b_verify_py-pyyaml-ppc64le-unrepairable",
    "s5b_verify_py-ormsgpack-arm64-repair",
    "s5b_verify_py-psutil-arm64-repair",
    "s7_verify_npm-esbuild-ppc64le-repair",
    "s7_verify_npm-esbuild-ppc64le-compatible",
    "s7_verify_npm-lightningcss-ppc64le-unrepairable",
    "d32_verify_npm-swc-arm64-repair",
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
    "evidence/s5_gaps_arm64_python.json",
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


def check_verification(root: Path, name: str) -> None:
    case_id = name.split("_verify_", 1)[1]
    metadata = root / "benchmarks/cases" / case_id / "case.json"
    spec = CaseSpec.model_validate_json(metadata.read_bytes())
    record = json.loads(
        (root / "docs/evidence" / f"{name}.json").read_text(encoding="utf-8-sig")
    )
    if not isinstance(record, dict) or (
        record.get("case_id") != case_id
        or spec.id != case_id
        or record.get("outcome_class") != spec.outcome_class
        or record.get("result") != "passed"
    ):
        raise ValueError("case ID, outcome class, or result does not match")
    if record.get("target") != spec.target.model_dump(mode="json"):
        raise ValueError("target does not match case metadata")
    if record.get("runner_image") != pinned_image(spec):
        raise ValueError("runner image does not match the case pin")

    success = (spec.oracle.expected_exit_status, None)
    failure = (1, spec.expected_failure_class)
    baseline = success if spec.outcome_class == "compatible" else failure
    expected = [("baseline-1", baseline), ("baseline-2", baseline)]
    if spec.outcome_class == "repair":
        expected.extend([("fix-1", success), ("fix-2", success), ("negative", failure)])
    runs = record.get("runs")
    if not isinstance(runs, list) or len(runs) != len(expected):
        raise ValueError("run count does not match the verification plan")
    for run, (label, (exit_code, failure_class)) in zip(runs, expected, strict=True):
        if (
            not isinstance(run, dict)
            or run.get("label") != label
            or type(run.get("exit_code")) is not int
            or run["exit_code"] != exit_code
            or "failure_class" not in run
            or run["failure_class"] != failure_class
            or run.get("cleanup_confirmed") is not True
        ):
            raise ValueError(
                f"{label} has an invalid label, exit code, failure class, or cleanup status"
            )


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
    for name in VERIFIED_CASES:
        reference = f"evidence/{name}.json"
        if reference in paths and evidence_file(root, reference):
            try:
                check_verification(root, name)
            except (OSError, UnicodeError, json.JSONDecodeError):
                errors.append(
                    f"{name}: verification record or case metadata is unreadable"
                )
            except ValueError as error:
                errors.append(f"{name}: {error}")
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
