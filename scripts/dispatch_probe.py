"""Dispatch the approved S3 fixture on main and verify its runner evidence."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = "dispatch-probe.yml"
ARTIFACT = "s3-probe"
TARGETS = {
    "ubuntu-latest": ("Linux", "x64"),
    "windows-2025": ("Windows", "x64"),
    "windows-11-arm": ("Windows", "arm64"),
    "macos-15": ("Darwin", "arm64"),
    "macos-15-intel": ("Darwin", "x64"),
}
ARCHITECTURES = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}
OUTPUTS = {"env.json", "result.json"}
POLL_SECONDS = 5


class ProbeError(RuntimeError):
    """A safe error message suitable for evidence and console output."""


@dataclass
class Evidence:
    requested_label: str
    observed_profile: dict[str, str] | None = None
    execution: str | None = None
    run_id: int | None = None
    conclusion: str | None = None
    queue_seconds: float | None = None
    run_seconds: float | None = None
    checksum_verified: bool | None = None
    exit_status: int | None = None
    fixture_timings: dict[str, float | None] | None = None
    error: str | None = None


def validate_label(label: str) -> str:
    if label not in TARGETS:
        raise argparse.ArgumentTypeError("Target must be an approved runner label.")
    return label


def remaining_seconds(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise ProbeError("Timed out waiting for the S3 run or artifact.")
    return remaining


def gh(executable: str, *arguments: str, deadline: float) -> str:
    try:
        completed = subprocess.run(
            [executable, *arguments],
            cwd=ROOT,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=remaining_seconds(deadline),
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ProbeError("Timed out waiting for the S3 run or artifact.") from None
    except OSError:
        raise ProbeError("Could not launch GitHub CLI.") from None
    if completed.returncode != 0:
        # CLI diagnostics can contain configuration or authentication details.
        command = " ".join(arguments[:2])
        raise ProbeError(f"GitHub CLI command failed ({command}).")
    return completed.stdout


def parse_run_id(output: str, probe_id: str) -> int | None:
    runs = json.loads(output)
    if not isinstance(runs, list):
        raise ProbeError("GitHub CLI did not return a run list.")
    matches = [run for run in runs if run.get("displayTitle") == f"S3 {probe_id}"]
    if not matches:
        return None
    if len(matches) != 1:
        raise ProbeError("Multiple workflow runs matched the dispatch correlation ID.")
    run_id = matches[0].get("databaseId")
    if type(run_id) is not int or run_id <= 0:
        raise ProbeError("The matching workflow run has an invalid run ID.")
    return run_id


def discover_run(executable: str, probe_id: str, deadline: float) -> int:
    while True:
        output = gh(
            executable,
            "run",
            "list",
            "--workflow",
            WORKFLOW,
            "--branch",
            "main",
            "--event",
            "workflow_dispatch",
            "--limit",
            "100",
            "--json",
            "databaseId,displayTitle",
            deadline=deadline,
        )
        if (run_id := parse_run_id(output, probe_id)) is not None:
            return run_id
        sleep(min(POLL_SECONDS, remaining_seconds(deadline)))


def poll_run(executable: str, run_id: int, deadline: float) -> dict[str, Any]:
    while True:
        run = json.loads(
            gh(
                executable,
                "run",
                "view",
                str(run_id),
                "--json",
                "status,conclusion,createdAt,jobs",
                deadline=deadline,
            )
        )
        if not isinstance(run, dict) or not isinstance(run.get("status"), str):
            raise ProbeError("GitHub CLI did not return a workflow status.")
        if run["status"] == "completed":
            return run
        sleep(min(POLL_SECONDS, remaining_seconds(deadline)))


def run_times(run: dict[str, Any]) -> tuple[float | None, float | None]:
    created = run.get("createdAt")
    if not created:
        return None, None
    created_at = datetime.fromisoformat(created)
    jobs = run.get("jobs") or []
    starts = [
        datetime.fromisoformat(job["startedAt"]) for job in jobs if job.get("startedAt")
    ]
    starts = [start for start in starts if start >= created_at]
    if not starts:
        return None, None
    first = min(starts)
    ends = [
        datetime.fromisoformat(job["completedAt"])
        for job in jobs
        if job.get("completedAt")
    ]
    elapsed = (
        (max(ends) - first).total_seconds() if ends and max(ends) >= first else None
    )
    return (first - created_at).total_seconds(), elapsed


def verify_checksums(directory: Path) -> bool:
    manifest = directory / "checksums.txt"
    if manifest.is_symlink() or not manifest.is_file():
        return False
    digests = {}
    try:
        lines = manifest.read_text(encoding="ascii").splitlines()
    except UnicodeDecodeError:
        return False
    for line in lines:
        match = re.fullmatch(r"([0-9a-f]{64})  (env\.json|result\.json)", line)
        if match is None:
            return False
        digest, filename = match.groups()
        if filename in digests:
            return False
        digests[filename] = digest
    if digests.keys() != OUTPUTS:
        return False
    for filename, expected in digests.items():
        path = directory / filename
        if path.is_symlink() or not path.is_file():
            return False
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            return False
    return True


def verify_profile(directory: Path, evidence: Evidence) -> None:
    result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    environment = json.loads((directory / "env.json").read_text(encoding="utf-8"))
    if result.get("requested_label") != evidence.requested_label:
        raise ProbeError("Artifact label does not match the requested runner.")
    fields = ("os", "architecture", "python_version")
    observed = {key: result.get(key) for key in fields}
    if any(not isinstance(value, str) or not value for value in observed.values()):
        raise ProbeError("Runner profile is incomplete.")
    evidence.observed_profile = observed
    expected_os, expected_cpu = TARGETS[evidence.requested_label]
    if observed["os"] != expected_os:
        raise ProbeError("Observed OS does not match the requested runner.")
    if ARCHITECTURES.get(observed["architecture"].lower()) != expected_cpu:
        evidence.execution = (
            "emulated" if observed["architecture"].lower() in ARCHITECTURES else None
        )
        raise ProbeError("Observed CPU does not match the requested runner.")
    evidence.execution = "native"
    if any(environment.get(key) != observed[key] for key in fields):
        raise ProbeError("Runner profiles in the two outputs disagree.")
    if not re.fullmatch(r"3\.12\.\d+", observed["python_version"]):
        raise ProbeError("Runner did not report Python 3.12.")
    exit_status = result.get("exit_status")
    timings = result.get("timings")
    if type(exit_status) is not int or not isinstance(timings, dict):
        raise ProbeError("Fixture exit status or timings are missing.")
    evidence.exit_status = exit_status
    evidence.fixture_timings = {
        name: timings.get(name) for name in ("install_seconds", "check_seconds")
    }
    if exit_status != 0:
        raise ProbeError("The approved fixture failed.")


def dispatch(evidence: Evidence, timeout_seconds: int) -> None:
    label = validate_label(evidence.requested_label)
    executable = shutil.which("gh")
    if not executable:
        raise ProbeError("GitHub CLI (gh) is unavailable on PATH.")
    deadline = monotonic() + timeout_seconds
    try:
        gh(executable, "auth", "status", "--hostname", "github.com", deadline=deadline)
    except ProbeError:
        raise ProbeError(
            "Could not verify GitHub CLI authentication for github.com."
        ) from None
    probe_id = uuid4().hex
    gh(
        executable,
        "workflow",
        "run",
        WORKFLOW,
        "--ref",
        "main",
        "-f",
        f"target_os={label}",
        "-f",
        f"probe_id={probe_id}",
        deadline=deadline,
    )
    evidence.run_id = discover_run(executable, probe_id, deadline)
    run = poll_run(executable, evidence.run_id, deadline)
    evidence.conclusion = run.get("conclusion")
    evidence.queue_seconds, evidence.run_seconds = run_times(run)
    if evidence.conclusion not in {"success", "failure"}:
        raise ProbeError("The workflow ended without a successful probe.")

    with TemporaryDirectory(prefix="reproproof-s3-") as temporary:
        directory = Path(temporary)
        gh(
            executable,
            "run",
            "download",
            str(evidence.run_id),
            "--name",
            ARTIFACT,
            "--dir",
            str(directory),
            deadline=deadline,
        )
        evidence.checksum_verified = verify_checksums(directory)
        if not evidence.checksum_verified:
            raise ProbeError("Artifact checksum verification failed.")
        verify_profile(directory, evidence)
    if evidence.conclusion != "success":
        raise ProbeError("GitHub reported a failed workflow.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target_os", type=validate_label, choices=tuple(TARGETS))
    parser.add_argument("--timeout-seconds", type=int, default=1200)
    args = parser.parse_args()
    if args.timeout_seconds <= 0:
        parser.error("--timeout-seconds must be positive.")
    evidence = Evidence(args.target_os)
    try:
        dispatch(evidence, args.timeout_seconds)
    except ProbeError as error:
        evidence.error = str(error)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        evidence.error = "Could not read GitHub workflow metadata or artifact evidence."

    directory = ROOT / "docs" / "evidence"
    directory.mkdir(parents=True, exist_ok=True)
    record = {**asdict(evidence), "timestamp_utc": datetime.now(UTC).isoformat()}
    output = directory / f"s3_{args.target_os}.json"
    output.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print("Runner | Run ID | Conclusion | Queue (s) | Run (s) | Checksums | Execution")
    print("--- | --- | --- | --- | --- | --- | ---")
    values = (
        evidence.requested_label,
        evidence.run_id,
        evidence.conclusion,
        evidence.queue_seconds,
        evidence.run_seconds,
        evidence.checksum_verified,
        evidence.execution,
    )
    print(" | ".join("-" if value is None else str(value) for value in values))
    print(f"Evidence: {output}")
    if evidence.error:
        print(evidence.error, file=sys.stderr)
    return int(evidence.error is not None)


if __name__ == "__main__":
    raise SystemExit(main())
