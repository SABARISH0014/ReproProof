"""Validate the G2 acceptance receipts offline and print the gate's checklist."""

import argparse
import json
import re
import sys
from io import BytesIO
from pathlib import Path
from typing import TypedDict
from zipfile import ZipFile

from packaging.utils import canonicalize_name

from reproproof.adapters.python import READ_LIMIT
from reproproof.cases import CaseSpec
from reproproof.job_output import ARCHIVE, ReportBase, SearchReport, SearchRun
from reproproof.job_report_v1 import read_report
from reproproof.repair import TIME_EXPIRED, Attempt, infrastructure_exit
from reproproof.search_loop import DEFAULT_LIMITS, RunKind, RunStatus
from reproproof.search_patch import DESTINATION, manifest_diff
from reproproof.search_structures import Termination
from reproproof.source_tree import is_link, read_regular_file

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.check_g1_signoff import (
    PIN,
    RECEIPT_LIMIT,
    ROOT,
    GateError,
    check_repository,
)
from scripts.report_schema import load_json

EVIDENCE = ROOT / "docs/evidence/g2"
VERIFICATION = "docs/evidence/s5b_verify_{}.json"
REPAIRS_NEEDED = 3
# The report rounds its own time, and the search does not.
ROUNDING = 0.01
# How the search may end for a project that cannot be repaired.
NOT_REPAIRABLE = (
    Termination.NO_REPAIR,
    Termination.EXHAUSTED,
    Termination.UNSUPPORTED,
)
# What the job records for a run that the search saw end in this way.
ATTEMPT_STATES = {
    RunStatus.PASSED: "success",
    RunStatus.FAILED: "failure",
    RunStatus.REJECTED_BY_ORACLE: "failure",
    RunStatus.INTERRUPTED: "unavailable",
    RunStatus.OUT_OF_TIME: "unavailable",
    RunStatus.UNAVAILABLE: "unavailable",
}
# Offline receipts cannot show this. It is read from the pull request.
MANUAL = "CLI checks green on Linux, Windows and macOS"


class Summary(TypedDict):
    passed: bool
    pending: bool
    checklist: dict[str, bool]
    manual: list[str]
    counted_repairs: list[str]
    search_seconds: dict[str, float]
    errors: list[str]


def case_specs(root: Path) -> dict[Path, CaseSpec]:
    """Select every Python case. The gate needs repairs and both controls."""
    result: dict[Path, CaseSpec] = {}
    for path in sorted((root / "benchmarks/cases").glob("py-*/case.json")):
        if is_link(path.parent.lstat()):
            raise GateError("Linked case directory")
        spec = CaseSpec.model_validate_json(read_regular_file(path, RECEIPT_LIMIT))
        if spec.id != path.parent.name or spec.ecosystem != "python":
            raise GateError("Invalid Python case metadata")
        if spec.target.label != f"{spec.target.os}/{spec.target.cpu}":
            raise GateError(f"{spec.id}: target label does not match OS/CPU")
        result[path] = spec
    kinds = [spec.outcome_class for spec in result.values()]
    if (
        kinds.count("repair") < REPAIRS_NEEDED
        or "compatible" not in kinds
        or "unrepairable" not in kinds
    ):
        raise GateError("Expected three Python repairs and both controls")
    return result


def check_bounds(search: SearchReport) -> None:
    """The search kept every limit, and the limits are the published ones."""
    limits = search.limits
    if limits.model_dump() != {**vars(DEFAULT_LIMITS)}:
        raise GateError("The search did not use the default limits")
    used = {kind: sum(run.kind is kind for run in search.runs) for kind in RunKind}
    if search.used != {kind.value: count for kind, count in used.items()}:
        raise GateError("The run counts do not match the recorded runs")
    if (
        search.generated > limits.generated
        or used[RunKind.NORMAL] > limits.runs
        or used[RunKind.EXTRA] > limits.extra_runs
        or used[RunKind.CHECK] > limits.checks
        or any(len(run.edits) > limits.edits for run in search.runs)
        or search.elapsed_seconds >= limits.wall_seconds
    ):
        raise GateError("The search went over a limit")
    check_sequence(search)


def asks_for_more(run: SearchRun, edits: int) -> bool:
    """Tell whether a run could lead to more candidates.

    Only a first run can, if its failed install clearly names a package that it
    did not edit yet, and one more package may be edited.
    """
    edited = {edit.partition("==")[0] for edit in run.edits}
    return (
        run.kind is not RunKind.CHECK
        and run.status is RunStatus.FAILED
        and run.log is not None
        and run.log.precision == "exact"
        and run.log.fully_named
        and any(item.name not in edited for item in run.log.packages)
        and len(edited) < edits
    )


def check_sequence(search: SearchReport) -> None:
    """The runs are in an order that the search can really produce."""
    normal = first_runs = 0
    unstable: list[tuple[str, ...]] = []
    follow_up = False
    waiting: tuple[str, ...] | None = None
    tried: set[tuple[str, ...]] = set()
    for number, run in enumerate(search.runs, 1):
        passed = run.status is RunStatus.PASSED
        follow_up = follow_up or asks_for_more(run, search.limits.edits)
        if run.kind is RunKind.CHECK:
            # A second check directly follows a passing first run.
            allowed = waiting == run.edits
            goes_on = run.status is RunStatus.FAILED
            if goes_on or run.status is RunStatus.REJECTED_BY_ORACLE:
                unstable.append(run.edits)
            waiting = None
        else:
            first_runs += 1
            normal += run.kind is RunKind.NORMAL
            allowed = (
                waiting is None
                and run.edits not in tried
                and (
                    run.kind is RunKind.NORMAL
                    or (normal == search.limits.runs and len(run.edits) > 1)
                )
            )
            goes_on = passed or run.status in (RunStatus.FAILED, RunStatus.INTERRUPTED)
            waiting = run.edits if passed else None
            tried.add(run.edits)
        label = f"search-{first_runs}{'-check' if run.kind is RunKind.CHECK else ''}"
        if (
            run.label != label
            or not allowed
            or not (goes_on or number == len(search.runs))
        ):
            raise GateError("The search cannot make its runs in this order")
    first_batch = search.limits.generated - search.limits.follow_up_reserve
    if (
        search.generated < len(tried)
        or (search.generated > first_batch and not follow_up)
        or list(search.unstable) != unstable
    ):
        raise GateError("The search record contradicts itself")


def stopped_status(attempt: Attempt) -> RunStatus:
    """Return how the search records an attempt that did not finish."""
    if attempt.interruption == TIME_EXPIRED:
        return RunStatus.OUT_OF_TIME
    ends = attempt.startup_failed or attempt.step == "oracle"
    return RunStatus.UNAVAILABLE if ends else RunStatus.INTERRUPTED


def exit_fits(attempt: Attempt, oracle_exit: int) -> bool:
    """Tell whether the recorded exit code fits how the attempt ended."""
    code, failure = attempt.exit_code, attempt.classification
    if attempt.state == "unavailable":
        return code is None and attempt.interruption is not None
    if attempt.interruption is not None:
        return False
    if attempt.state == "success":
        # The tool records 0 here, whatever code the oracle has to give.
        return code == 0
    return (
        attempt.state == "failure"
        and not infrastructure_exit(code)
        and code != (oracle_exit if attempt.step == "oracle" else 0)
        and failure is not None
        and not failure.rule_id.startswith("execution.")
    )


def check_exits(report: ReportBase, oracle_exit: int) -> None:
    """Every attempt, and the job as a whole, has an exit code that fits."""
    if not all(exit_fits(item, oracle_exit) for item in report.attempts):
        raise GateError("An exit code does not fit the recorded result")
    failed = [item for item in report.attempts[1:] if item.state == "failure"]
    # The job repeats the code of its last failed candidate, or of the baseline.
    last = (failed or [*report.attempts])[-1]
    expected = 0 if report.outcome != "not_repaired" else last.exit_code or None
    if report.result is None or report.result.execution.exit_code != expected:
        raise GateError("The exit code of the job does not fit its attempts")


def check_attempts(report: ReportBase, search: SearchReport | None) -> None:
    """The job's own attempts agree with the search's record of its runs."""
    runs = search.runs if search is not None else ()
    baseline, *candidates = report.attempts or (None,)
    if (
        baseline is None
        or baseline.label != "baseline"
        # The search starts only after a failed install.
        or (baseline.state, baseline.step)
        != (("success", "oracle") if search is None else ("failure", "install"))
        or [(item.label, item.state, item.step) for item in candidates]
        != [(run.label, ATTEMPT_STATES[run.status], run.step) for run in runs]
        or any(
            run.status is not stopped_status(item)
            for item, run in zip(candidates, runs, strict=True)
            if item.state == "unavailable"
        )
        # The oracle rejects, all other steps fail. A failed install has a log.
        or any(
            (run.step == "oracle") is (run.status is RunStatus.FAILED)
            for run in runs
            if run.status in (RunStatus.FAILED, RunStatus.REJECTED_BY_ORACLE)
        )
        or any(
            run.status is RunStatus.FAILED
            and (run.log is not None) is not (run.step == "install")
            for run in runs
        )
    ):
        raise GateError("The attempts do not match the recorded runs")
    if search is not None and (
        sum(run.seconds for run in runs) > search.elapsed_seconds + ROUNDING
        or search.elapsed_seconds > report.elapsed_seconds + ROUNDING
    ):
        raise GateError("The search record contradicts itself")


def check_repair(
    report: ReportBase, search: SearchReport, diff: bytes, before: str, after: str
) -> None:
    """A repair counts only by its own evidence, never by `verified` alone."""
    if (
        report.repair_method != "search"
        or report.fallback is not None
        or report.result is None
        or report.result.candidate is None
        or report.result.candidate.candidate_id != "search"
    ):
        raise GateError("The repair was not made by the search")
    if (
        report.repair_validation != "full"
        or search.status is not Termination.VERIFIED
        or report.archive_sha256 is None
        or search.passed_once is not None
    ):
        raise GateError("The repair was not fully validated and published")
    first, second = (None, None) if len(search.runs) < 2 else search.runs[-2:]
    if (
        first is None
        or second is None
        or first.kind is RunKind.CHECK
        or second.kind is not RunKind.CHECK
        or any(
            run.status is not RunStatus.PASSED or run.step != "oracle"
            for run in (first, second)
        )
        or not first.edits == second.edits == search.candidate
    ):
        raise GateError("The oracle did not pass in two clean runs of the repair")
    # The published patch was already compared with both files. The search keeps
    # context lines in its own, so that one is made again from the same files.
    if search.diff != manifest_diff(before, after):
        raise GateError("The recorded patch differs from the published one")
    changed = re.findall(rb"^\+(?!\+\+ )(.*\n?)", diff, re.MULTILINE)
    pins = [
        canonicalize_name(name.decode()) + "==" + version.decode()
        for name, version in (
            (pin[1].removesuffix(b"=="), pin[2])
            for pin in map(PIN.fullmatch, changed)
            if pin is not None
        )
    ]
    if pins != list(search.candidate or ()):
        raise GateError("The recorded patch differs from the tested candidate")


def inspect(root: Path, spec: CaseSpec, data: dict[str, bytes]) -> None:
    report = read_report(data["report.json"])
    result = report.result
    if result is None or (
        result.job.budget.max_provider_calls,
        result.job.budget.max_tokens,
    ) != (0, 0):
        raise GateError("The job could have called an AI provider")
    if result.candidate is not None and result.candidate.strategy != "rule":
        raise GateError("The candidate does not come from the rule strategy")
    search = report.search
    if spec.outcome_class == "compatible":
        if search is not None or report.repair_method is not None:
            raise GateError("A compatible project was searched")
        check_attempts(report, search)
        check_exits(report, spec.oracle.expected_exit_status)
        return
    if search is None:
        raise GateError("The report has no search record")
    check_bounds(search)
    if spec.outcome_class == "repair":
        original = root / "benchmarks/cases" / spec.id / "project" / DESTINATION
        with ZipFile(BytesIO(data[ARCHIVE])) as archive:
            after = archive.read(DESTINATION).decode()
        before = read_regular_file(original, READ_LIMIT).decode()
        check_repair(report, search, data["dependency.diff"], before, after)
    elif (
        report.repair_method != "search"
        or report.repair_validation is not None
        or search.status not in NOT_REPAIRABLE
    ):
        raise GateError("The unrepairable control did not end as expected")
    check_attempts(report, search)
    check_exits(report, spec.oracle.expected_exit_status)


def check_known_bad(root: Path, specs: list[CaseSpec]) -> dict[str, str]:
    """Each repair case's known bad change failed its earlier live check."""
    errors: dict[str, str] = {}
    for spec in specs:
        if spec.outcome_class != "repair":
            continue
        try:
            raw = read_regular_file(root / VERIFICATION.format(spec.id), RECEIPT_LIMIT)
            document = load_json(raw)
            runs = [run for run in document["runs"] if run["label"] == "negative"]
            good = (
                document["case_id"] == spec.id
                and document["result"] == "passed"
                and len(runs) == 1
                # pip and an oracle end with 1. Docker and signals use other codes.
                and type(runs[0]["exit_code"]) is int
                and runs[0]["exit_code"] == 1
                and re.fullmatch(r"[A-Za-z]\w*", runs[0]["failure_class"]) is not None
                and runs[0]["cleanup_confirmed"] is True
            )
        except (OSError, ValueError, KeyError, TypeError):
            good = False
        if not good:
            errors[spec.id] = "no record that a known bad change was rejected"
    return errors


def check_gate(root: Path, evidence: Path, *, allow_missing: bool = False) -> Summary:
    counted: list[str] = []
    seconds: dict[str, float] = {}
    inspected: set[str] = set()
    tools: set[tuple[str, str]] = set()

    def look(spec: CaseSpec, data: dict[str, bytes]) -> None:
        inspect(root, spec, data)
        inspected.add(spec.outcome_class)
        report = read_report(data["report.json"])
        tools.add((report.tool_version, report.tool_sha256))
        seconds[spec.id] = report.elapsed_seconds
        if spec.outcome_class == "repair":
            counted.append(spec.id)

    checked = check_repository(
        root,
        evidence,
        allow_missing=allow_missing,
        gate="G2",
        select=case_specs,
        inspect=look,
    )
    errors = list(checked["errors"])
    if checked["pending"]:
        return Summary(
            passed=False,
            pending=True,
            checklist={},
            manual=[MANUAL],
            counted_repairs=[],
            search_seconds={},
            errors=errors,
        )
    try:
        missing = check_known_bad(root, list(case_specs(root).values()))
        errors += [f"{name}: {reason}" for name, reason in missing.items()]
        counted = [name for name in counted if name not in missing]
    except (GateError, OSError, ValueError):
        errors.append("Could not read the case metadata")
    if len(tools) > 1:
        errors.append("The receipts come from different versions of the tool")
    enough = len(counted) >= REPAIRS_NEEDED
    if not enough:
        errors.append(f"Only {len(counted)} repairs count, {REPAIRS_NEEDED} are needed")
    # Every receipt must pass every check, so one error fails the whole list.
    clean = not errors
    checklist = {
        "At least three repairs by the search, oracle passed twice": clean and enough,
        "Compatible and unrepairable controls": clean
        and {"compatible", "unrepairable"} <= inspected,
        "Known bad changes rejected": clean,
        "No AI calls": clean,
        "Search stayed within its limits": clean,
        "Patch recorded and equal to the published one": clean,
        "Original project unchanged": clean,
    }
    return Summary(
        passed=clean and all(checklist.values()),
        pending=False,
        checklist=checklist,
        manual=[MANUAL],
        counted_repairs=sorted(counted),
        search_seconds=seconds,
        errors=errors,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, default=EVIDENCE)
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="Report pending when no evidence directory exists",
    )
    options = parser.parse_args()
    summary = check_gate(
        ROOT, options.evidence_dir, allow_missing=options.allow_missing
    )
    print(json.dumps(summary, indent=2))
    state = (
        "passed" if summary["passed"] else "pending" if summary["pending"] else "failed"
    )
    print(f"G2 receipts {state}", file=sys.stderr)
    for error in summary["errors"]:
        print(error, file=sys.stderr)
    if summary["passed"]:
        print(f"Check by hand: {MANUAL}.", file=sys.stderr)
    return int(bool(summary["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
