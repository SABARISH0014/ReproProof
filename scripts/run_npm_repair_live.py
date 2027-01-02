"""Repair cases with real containers, through the job service. Only the user runs this.

    python scripts/run_npm_repair_live.py --output <new file>.json

Without --case it takes every npm case and one Python case. The record says what
happened, and "counts_as_repaired" follows the counting rule (decisions.md, "Day 32, part
3"). Nothing is sent to an AI. The record holds no paths and no output of npm.
"""

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reproproof.cases import CaseSpec
from reproproof.job_output import JobReport, SearchReport
from reproproof.jobs import JobRequest, JobService
from reproproof.search_loop import DEFAULT_LIMITS, RunKind
from scripts.run_npm_live import CASES, containers

PYTHON_CASE = "py-ormsgpack-arm64-repair"
# A step in an emulated container takes longer.
STEP_SECONDS = {"arm64": 60, "ppc64le": 120}


def kept_limits(search: SearchReport) -> bool:
    """A job may get more time than the comparison allows. Then it does not count."""
    limits = DEFAULT_LIMITS
    return (
        search.limits.wall_seconds <= limits.wall_seconds
        and search.elapsed_seconds <= limits.wall_seconds
        and search.used.get(RunKind.NORMAL, 0) <= limits.runs
        and search.used.get(RunKind.CHECK, 0) <= limits.checks
    )


def counts_as_repaired(report: JobReport) -> bool:
    """The counting rule of npm. A limited repair never counts."""
    return (
        report.report_version == "2"
        and report.search is not None
        and kept_limits(report.search)
        and report.result is not None
        and report.result.job.ecosystem == "node"
        and report.outcome == "repaired"
        and report.repair_method == "search"
        and report.repair_validation == "full"
        and report.result.verified
    )


def summary(spec: CaseSpec, report: JobReport) -> dict[str, object]:
    npm = report.npm
    return {
        "case": spec.id,
        "class": spec.outcome_class,
        "outcome": report.outcome,
        "validation": report.repair_validation,
        "counts_as_repaired": counts_as_repaired(report),
        "search": report.search and report.search.status,
        "attempts": [[item.label, item.state, item.step] for item in report.attempts],
        "unavailable": npm and npm.unavailable and npm.unavailable.model_dump(),
        "change": npm and npm.change and npm.change.model_dump(),
        "changed_files": list(npm.changed_files) if npm else None,
        "skipped_count": npm.skipped_count if npm else None,
        "seconds": report.elapsed_seconds,
    }


def main(
    argv: Sequence[str] | None = None,
    *,
    service: Callable[[], JobService] = JobService,
    left: Callable[[], list[str]] = containers,
) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--case", action="append", help="Name of a case, repeatable")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.output.exists():
        parser.error("The output file already exists")
    names = args.case or [
        *sorted(path.parent.name for path in CASES.glob("npm-*/case.json")),
        PYTHON_CASE,
    ]
    paths = [CASES / name / "case.json" for name in names]
    if missing := [path.parent.name for path in paths if not path.is_file()]:
        parser.error(f"No such case: {', '.join(missing)}")
    before = set(left())
    rows: list[dict[str, object]] = []
    with TemporaryDirectory(prefix="reproproof-npm-repair-") as folder:
        for path in paths:
            spec = CaseSpec.model_validate_json(path.read_bytes())
            jobs = service()
            started = monotonic()
            report = jobs.run(
                jobs.submit(
                    JobRequest(
                        # The temporary folder of macOS stands behind a link.
                        Path(folder).resolve() / spec.id,
                        case=path,
                        step_timeout=STEP_SECONDS.get(spec.target.cpu),
                    )
                )
            )
            row = summary(spec, report)
            rows.append(row)
            print(f"{spec.id}: {report.outcome}, {row['validation']}")
            print(f"  {report.reason}")
            print(f"  {monotonic() - started:.0f} seconds")
    remaining = sorted(set(left()) - before)
    record = {
        "date": datetime.now(UTC).strftime("%Y-%m-%d"),
        "cases": rows,
        "containers_left": len(remaining),
    }
    args.output.write_text(
        json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"containers left: {len(remaining)}")
    # A case that was not repaired is a result, and no error of this script.
    return 1 if remaining else 0


if __name__ == "__main__":
    raise SystemExit(main())
