"""Manually run the Python G1 cases using Docker images already cached locally."""

import argparse
import hashlib
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from reproproof.cases import CaseSpec
from reproproof.doctor import DoctorReport
from reproproof.job_output import ARCHIVE, MAX_ARCHIVE_BYTES, JobReport, rename_new
from reproproof.jobs import _output_path
from reproproof.source_tree import read_regular_file, snapshot, tree_hash
from reproproof.targets import resolve_python_target

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.check_g1_signoff import (
    EVIDENCE,
    EXPECTED,
    MANIFEST,
    RECEIPT,
    ROOT,
    Evidence,
    GateError,
    Report,
    case_specs,
    check_bundle,
    check_repository,
    checksum_lines,
    manifest_matches,
    read_evidence,
    recorded_command,
    report_facts,
    retained_names,
)

Client = Callable[[Sequence[str], Path, int], subprocess.CompletedProcess[bytes]]


def run_cli(
    args: Sequence[str], root: Path, timeout: int
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-c", "from reproproof.cli import app; app()", *args],
        cwd=root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _artifacts(path: Path, filenames: frozenset[str]) -> tuple[dict[str, str], bytes]:
    if {file.name for file in path.iterdir()} != filenames | {MANIFEST}:
        raise GateError("The CLI produced an unexpected artifact set")
    hashes = {
        name: hashlib.sha256(
            read_regular_file(path / name, MAX_ARCHIVE_BYTES)
        ).hexdigest()
        for name in filenames
    }
    manifest = read_regular_file(path / MANIFEST, 4096)
    if not manifest_matches(manifest, hashes):
        raise GateError("A CLI artifact failed its checksum")
    hashes[MANIFEST] = hashlib.sha256(manifest).hexdigest()
    return hashes, manifest


def _accept_case(
    spec_path: Path, spec: CaseSpec, root: Path, artifacts: Path, cli: Client
) -> dict[str, bytes]:
    project = spec_path.parent / "project"
    before = tree_hash(snapshot(project), spec.executable_files)
    if before != spec.pins.source_tree_sha256:
        raise GateError("The original project does not match the golden pin")
    command = recorded_command(spec)
    argv = command[1:]
    argv[4] = str(artifacts)
    started = monotonic()
    executed = cli(argv, root, 660)
    elapsed = monotonic() - started
    after = tree_hash(snapshot(project), spec.executable_files)
    if before != after:
        raise GateError("The CLI changed an original project")
    code, outcome, _, filenames = EXPECTED[spec.outcome_class]
    if executed.returncode != code:
        raise GateError("A case returned an unexpected CLI exit status")
    stdout_report = JobReport.model_validate_json(executed.stdout)
    data = {
        name: read_evidence(artifacts / name) for name in sorted(retained_names(spec))
    }
    report = JobReport.model_validate_json(data["report.json"])
    if report != stdout_report or report.outcome != outcome:
        raise GateError("The CLI did not emit the expected JSON report")
    hashes, _ = _artifacts(artifacts, filenames)
    if report.archive_sha256 != hashes.get(ARCHIVE):
        raise GateError("The archive and report checksums differ")
    outcome, verified, state, _, observed = report_facts(report)
    record = Evidence.model_validate(
        {
            "case_id": spec.id,
            "command": command,
            "exit_code": executed.returncode,
            "outcome": outcome,
            "state": state,
            "elapsed_seconds": elapsed,
            "verified": verified,
            "observed": observed,
            "image_digest": report.image_digest,
            "artifact_sha256": hashes,
            "original_before": before,
            "original_after": after,
        }
    )
    data[RECEIPT] = (record.model_dump_json(indent=2) + "\n").encode()
    check_bundle(root, project, spec, data)
    return data


def run_acceptance(
    root: Path,
    output: Path,
    *,
    cli: Client = run_cli,
    select: Callable[[Path], dict[Path, CaseSpec]] = case_specs,
    check: Callable[[Path, Path], Report] = check_repository,
) -> None:
    output = _output_path(output)
    protected = tuple(part.casefold() for part in (root.resolve() / "benchmarks").parts)
    resolved = tuple(part.casefold() for part in output.resolve().parts)
    if resolved[: len(protected)] == protected:
        raise GateError("Output must be outside benchmarks")
    cases = select(root)
    labels = sorted({spec.target.label for spec in cases.values()})
    for spec in cases.values():
        if (
            resolve_python_target(spec.target.label)[1].partition("@")[2]
            != spec.pins.runner_image_digest
        ):
            raise GateError("Doctor and case image pins do not match")
    doctor_args = ["doctor", "--json"]
    for label in labels:
        doctor_args.extend(("--target", label))
    preflight = cli(doctor_args, root, 240)
    if (
        preflight.returncode != 0
        or not DoctorReport.model_validate_json(preflight.stdout).ready
    ):
        raise GateError("Doctor did not report that the runner is ready")
    with TemporaryDirectory(prefix=".g1-", dir=output.parent) as temp:
        work = Path(temp)
        receipts = work / "receipts"
        receipts.mkdir()
        hashes = {}
        for path, spec in cases.items():
            bundle = _accept_case(path, spec, root, work / spec.id, cli)
            destination = receipts / spec.id
            destination.mkdir()
            for filename, data in bundle.items():
                (destination / filename).write_bytes(data)
                hashes[f"{spec.id}/{filename}"] = hashlib.sha256(data).hexdigest()
        (receipts / MANIFEST).write_bytes(checksum_lines(hashes))
        checked = check(root, receipts)
        if not checked["passed"]:
            raise GateError("; ".join(checked["errors"]))
        rename_new(receipts, output)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=EVIDENCE,
        help="New directory for the G1 receipts",
    )
    options = parser.parse_args()
    try:
        run_acceptance(ROOT, options.output)
    except GateError as error:
        print(f"G1 acceptance stopped. {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print(
            "G1 acceptance could not complete. Check the toolchain and output directory.",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print("G1 acceptance cancelled.", file=sys.stderr)
        return 130
    print("G1 receipts written. Run scripts/check_g1_signoff.py to verify them.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
