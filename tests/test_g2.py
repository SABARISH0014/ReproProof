import hashlib
import json
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from test_cli import invoke_plain
from test_g1 import _reseal, digest_tree, fake_service, make_repository
from test_repair import FAILED, MANIFEST, OBSERVATION, FakeDocker, FakeIndex
from test_search_loop import repair

from reproproof.cases import CaseSpec
from reproproof.classifier import FailureClassification
from reproproof.contracts import JobState
from reproproof.environment import CommandResult
from reproproof.execution import Step
from reproproof.job_output import JobReport, SearchReport
from reproproof.job_report_v1 import read_report
from reproproof.jobs import JobService
from reproproof.repair import TIME_EXPIRED, Attempt
from reproproof.search_loop import DEFAULT_LIMITS, RunKind
from scripts import check_g1_signoff, check_g2_signoff, run_g2_acceptance
from scripts.check_g1_signoff import MANIFEST as CHECKSUMS
from scripts.check_g1_signoff import RECEIPT, Evidence, GateError, checksum_lines
from scripts.check_g2_signoff import (
    VERIFICATION,
    check_attempts,
    check_bounds,
    check_exits,
    check_gate,
    exit_fits,
    inspect,
)

CASES = "benchmarks/cases"
FIRST = "py-synthetic-repair"
NAMES = [
    "py-synthetic-compatible",
    FIRST,
    "py-synthetic-repair-b",
    "py-synthetic-repair-c",
    "py-synthetic-unrepairable",
]


REJECTED = {
    "label": "negative",
    "exit_code": 1,
    "failure_class": "NoMatchingDistribution",
    "cleanup_confirmed": True,
}


def write_verification(root: Path, name: str, **changes: Any) -> None:
    path = root / VERIFICATION.format(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    runs = [{"label": "fix-1", "exit_code": 0}, REJECTED]
    document = {"case_id": name, "result": "passed", "runs": runs, **changes}
    path.write_text(json.dumps(document), encoding="utf-8")


def make_g2_repository(root: Path, patch: pytest.MonkeyPatch) -> Path:
    make_repository(root, patch)
    for suffix in "bc":
        source = root / CASES / FIRST
        copy = shutil.copytree(source, source.with_name(f"{FIRST}-{suffix}"))
        metadata = json.loads((copy / "case.json").read_bytes())
        metadata["id"] = copy.name
        if suffix == "b":
            # The job records its patch without this context line, the search with it.
            text = b"sample-widget==2.0\n# The project needs this package.\n"
            (copy / "project" / MANIFEST).write_bytes(text)
            metadata["pins"]["source_tree_sha256"] = digest_tree(copy / "project")
        (copy / "case.json").write_text(json.dumps(metadata), encoding="utf-8")
    for name in NAMES[1:4]:
        write_verification(root, name)
    return root


def fake_cli(
    args: Sequence[str], root: Path, timeout: int
) -> subprocess.CompletedProcess[bytes]:
    if args[0] == "doctor":
        document = {
            "python_version": "3.12.0",
            "package_version": "0.2.0",
            "ready": True,
            "checks": [{"check": "docker", "status": "ok", "reason": "Synthetic"}],
        }
        return subprocess.CompletedProcess(args, 0, json.dumps(document).encode())
    case = root / args[2]
    shape = json.loads(case.read_bytes())["outcome_class"]
    result = invoke_plain([*args[:2], str(case), *args[3:]], fake_service(shape))
    return subprocess.CompletedProcess(
        args, result.exit_code, result.stdout_bytes, result.stderr_bytes
    )


@pytest.fixture(scope="module")
def accepted(tmp_path_factory: pytest.TempPathFactory) -> Path:
    with pytest.MonkeyPatch.context() as patch:
        root = make_g2_repository(tmp_path_factory.mktemp("g2") / "checkout", patch)
        before = digest_tree(root / CASES)
        run_g2_acceptance.run_gate(root, root / "receipts", cli=fake_cli)
        assert digest_tree(root / CASES) == before
    return root


@pytest.fixture
def checkout(tmp_path: Path, accepted: Path) -> Path:
    return shutil.copytree(accepted, tmp_path / "checkout")


def test_a_full_run_passes_the_gate(accepted: Path) -> None:
    summary = check_gate(accepted, accepted / "receipts")
    assert summary["passed"] and not summary["errors"] and not summary["pending"]
    assert summary["counted_repairs"] == NAMES[1:4]
    assert set(summary["search_seconds"]) == set(NAMES)
    assert len(summary["checklist"]) == 7 and all(summary["checklist"].values())
    assert summary["manual"] == ["CLI checks green on Linux, Windows and macOS"]


def test_the_repository_has_the_cases_the_gate_needs() -> None:
    cases = check_g2_signoff.case_specs(check_g2_signoff.ROOT)
    kinds = sorted(spec.outcome_class for spec in cases.values())
    assert kinds == ["compatible", "repair", "repair", "repair", "unrepairable"]
    # Each known bad change has already been rejected in a live check.
    specs = list(cases.values())
    assert not check_g2_signoff.check_known_bad(check_g2_signoff.ROOT, specs)


def test_missing_evidence_is_pending_and_never_passes(tmp_path: Path) -> None:
    missing = tmp_path / "none"
    allowed = check_gate(check_g2_signoff.ROOT, missing, allow_missing=True)
    assert allowed["pending"] and not allowed["passed"] and not allowed["errors"]
    refused = check_gate(check_g2_signoff.ROOT, missing)
    assert not refused["passed"] and refused["errors"] == ["G2 evidence is missing"]


@pytest.mark.parametrize(("extra", "code"), [([], 1), (["--allow-missing"], 0)])
def test_the_checker_command(tmp_path: Path, extra: list[str], code: int) -> None:
    script = check_g2_signoff.ROOT / "scripts/check_g2_signoff.py"
    command = [sys.executable, str(script), "--evidence-dir", str(tmp_path / "none")]
    result = subprocess.run(
        [*command, *extra], capture_output=True, timeout=60, check=False
    )
    assert result.returncode == code
    assert json.loads(result.stdout)["pending"] is True
    assert b"G2 receipts pending" in result.stderr
    assert b"Check by hand" not in result.stderr


@pytest.mark.parametrize("name", NAMES)
def test_the_gate_needs_every_kind_of_case(checkout: Path, name: str) -> None:
    shutil.rmtree(checkout / CASES / name)
    with pytest.raises(GateError, match="Expected three Python repairs"):
        check_g2_signoff.case_specs(checkout)
    assert not check_gate(checkout, checkout / "receipts")["passed"]


def test_an_extra_python_case_needs_a_receipt(checkout: Path) -> None:
    source = checkout / CASES / FIRST
    copy = shutil.copytree(source, source.with_name(f"{FIRST}-d"))
    metadata = json.loads((copy / "case.json").read_bytes())
    metadata["id"] = copy.name
    (copy / "case.json").write_text(json.dumps(metadata), encoding="utf-8")
    summary = check_gate(checkout, checkout / "receipts")
    assert not summary["passed"] and not any(summary["checklist"].values())
    assert any("evidence file set" in error for error in summary["errors"])


BAD_NEGATIVE: list[dict[str, Any]] = [
    {"runs": []},
    {"runs": [{"label": "negative", "exit_code": 1}]},
    {"runs": [REJECTED] * 2},
    *(
        {"runs": [REJECTED | change]}
        for change in (
            {"exit_code": 0},
            {"exit_code": None},
            {"exit_code": True},
            {"exit_code": 125},
            {"exit_code": 137},
            {"failure_class": None},
            {"failure_class": ""},
            {"failure_class": " "},
            {"cleanup_confirmed": False},
        )
    ),
    {"runs": None},
    {"result": "failed"},
    {"case_id": "py-other"},
]


@pytest.mark.parametrize("changes", BAD_NEGATIVE)
def test_each_repair_needs_a_rejected_bad_change(
    checkout: Path, changes: dict[str, Any]
) -> None:
    write_verification(checkout, FIRST, **changes)
    summary = check_gate(checkout, checkout / "receipts")
    message = f"{FIRST}: no record that a known bad change was rejected"
    assert summary["errors"][0] == message and not summary["passed"]
    assert not summary["checklist"]["Known bad changes rejected"]
    assert summary["counted_repairs"] == NAMES[2:4]
    (checkout / VERIFICATION.format(FIRST)).unlink()
    missing = "Only 2 repairs count, 3 are needed"
    assert check_gate(checkout, checkout / "receipts")["errors"] == [message, missing]


def evidence_of(root: Path, name: str) -> tuple[CaseSpec, dict[str, bytes]]:
    spec = CaseSpec.model_validate_json(
        (root / CASES / name / "case.json").read_bytes()
    )
    folder = root / "receipts" / name
    return spec, {path.name: path.read_bytes() for path in folder.iterdir()}


Change = Callable[[dict[str, Any]], object]


def runs(report: dict[str, Any]) -> list[dict[str, Any]]:
    value = report["search"]["runs"]
    assert isinstance(value, list)
    return value


def add_runs(report: dict[str, Any], kind: str, count: int) -> None:
    first = {**runs(report)[0], "kind": kind, "status": "failed", "step": "install"}
    runs(report)[:0] = [first] * count
    attempt = {**report["attempts"][1], "state": "failure", "step": "install"}
    report["attempts"][1:1] = [attempt] * count
    report["search"]["used"][kind] += count


REPAIR_CHANGES: dict[str, tuple[Change, str]] = {
    "single pass": (
        lambda r: r.update(repair_method="single-pass"),
        "not made by the search",
    ),
    "no method": (lambda r: r.update(repair_method=None), "not made by the search"),
    "fallback": (
        lambda r: r.update(
            fallback={
                "reasons": ["comment"],
                "unreadable_lines": [],
                "unchecked_includes": [],
            }
        ),
        "not made by the search",
    ),
    "limited": (
        lambda r: r.update(repair_validation="limited"),
        "not fully validated",
    ),
    "old report": (
        lambda r: r.update(repair_validation=None),
        "not fully validated",
    ),
    "status": (
        lambda r: r["search"].update(status="limited_validation"),
        "not fully validated",
    ),
    "no search": (lambda r: r.update(search=None), "no search record"),
    "one oracle run": (
        lambda r: (runs(r).pop(), r["search"]["used"].update({"second check": 0})),
        "two clean runs",
    ),
    "no second check": (
        lambda r: (
            runs(r)[-1].update(kind="normal"),
            r["search"]["used"].update({"normal": 2, "second check": 0}),
        ),
        "runs in this order",
    ),
    "second run failed": (
        lambda r: runs(r)[-1].update(status="rejected_by_oracle"),
        "contradicts itself",
    ),
    "first run failed": (
        lambda r: runs(r)[-2].update(status="rejected_by_oracle"),
        "runs in this order",
    ),
    "no oracle step": (lambda r: runs(r)[-1].update(step="install"), "two clean runs"),
    "other candidate": (
        lambda r: r["search"].update(candidate=["sample-widget==2.2"]),
        "two clean runs",
    ),
    "other run": (
        lambda r: runs(r)[-1].update(edits=["sample-widget==2.2"]),
        "runs in this order",
    ),
    "extra run without need": (
        lambda r: (
            runs(r)[0].update(kind="extra"),
            r["search"]["used"].update(normal=0, extra=1),
        ),
        "runs in this order",
    ),
    "same labels": (
        lambda r: [
            item.update(label="search-1") for item in (*runs(r), *r["attempts"][1:])
        ],
        "runs in this order",
    ),
    "passed once": (
        lambda r: r["search"].update(passed_once=r["search"]["candidate"]),
        "not fully validated",
    ),
    "broken patch header": (
        lambda r: r["search"].update(
            diff=r["search"]["diff"].replace("@@ -1 +1 @@", "@@ broken @@")
        ),
        "recorded patch",
    ),
    "patch": (lambda r: r["search"].update(diff="x"), "recorded patch"),
    "no patch": (lambda r: r["search"].update(diff=None), "recorded patch"),
    "tested another version": (
        lambda r: (
            r["search"].update(candidate=["sample-widget==2.2"]),
            [run.update(edits=["sample-widget==2.2"]) for run in runs(r)],
        ),
        "tested candidate",
    ),
    "provider calls": (
        lambda r: r["result"]["job"]["budget"].update(max_provider_calls=1),
        "AI provider",
    ),
    "tokens": (
        lambda r: r["result"]["job"]["budget"].update(max_tokens=1),
        "AI provider",
    ),
    "strategy": (
        lambda r: r["result"]["candidate"].update(strategy="hybrid"),
        "rule strategy",
    ),
    "limits": (
        lambda r: r["search"]["limits"].update(runs=9),
        "default limits",
    ),
    "time limit": (
        lambda r: r["search"]["limits"].update(wall_seconds=601),
        "default limits",
    ),
    "counts": (lambda r: r["search"]["used"].update(normal=7), "run counts"),
    "too many normal": (lambda r: add_runs(r, "normal", 8), "went over a limit"),
    "too many extra": (lambda r: add_runs(r, "extra", 3), "went over a limit"),
    "too many checks": (
        lambda r: add_runs(r, "second check", 2),
        "went over a limit",
    ),
    "too many candidates": (
        lambda r: r["search"].update(generated=25),
        "went over a limit",
    ),
    "too many edits": (
        lambda r: runs(r)[0].update(edits=["a==1", "b==1", "c==1", "d==1"]),
        "went over a limit",
    ),
    "pin candidate": (
        lambda r: r["result"]["candidate"].update(candidate_id="pin-1"),
        "not made by the search",
    ),
    "no attempts": (lambda r: r.update(attempts=[]), "attempts do not match"),
    "failed attempts": (
        lambda r: [item.update(state="failure") for item in r["attempts"][1:]],
        "attempts do not match",
    ),
    "attempt without the oracle": (
        lambda r: r["attempts"][-1].update(step="install"),
        "attempts do not match",
    ),
    "missing attempt": (lambda r: r["attempts"].pop(), "attempts do not match"),
    "other attempt": (
        lambda r: r["attempts"][1].update(label="pin-1"),
        "attempts do not match",
    ),
    "baseline passed": (
        lambda r: r["attempts"][0].update(state="success"),
        "attempts do not match",
    ),
    "nothing generated": (
        lambda r: r["search"].update(generated=0),
        "contradicts itself",
    ),
    "unstable winner": (
        lambda r: r["search"].update(unstable=[r["search"]["candidate"]]),
        "contradicts itself",
    ),
    "long run": (lambda r: runs(r)[0].update(seconds=9999), "contradicts itself"),
    "search longer than the job": (
        lambda r: r["search"].update(elapsed_seconds=500),
        "contradicts itself",
    ),
    "too slow": (
        lambda r: r["search"].update(elapsed_seconds=600),
        "went over a limit",
    ),
}


@pytest.mark.parametrize("version", ["1", "2"])
@pytest.mark.parametrize("name", REPAIR_CHANGES)
def test_a_repair_that_breaks_one_rule_does_not_count(
    accepted: Path, name: str, version: str
) -> None:
    spec, data = evidence_of(accepted, FIRST)
    inspect(accepted, spec, data)
    change, message = REPAIR_CHANGES[name]
    report = json.loads(data["report.json"])
    assert report["result"]["verified"] is True
    if version == "1":
        # The version of the retained evidence.
        for added in ("hybrid", "fixed_versions", "ipv4_fallbacks", "npm"):
            del report[added]
        report["report_version"] = "1"
        inspect(accepted, spec, {**data, "report.json": json.dumps(report).encode()})
    change(report)
    if version == "2" and name in ("limited", "old report"):
        # Version 2 refuses this contradiction by itself.
        with pytest.raises(ValueError, match="does not match its checks"):
            read_report(json.dumps(report))
        return
    # Still `verified`: that field alone never makes a repair count.
    assert report["result"]["verified"] is True
    with pytest.raises(GateError, match=message):
        inspect(accepted, spec, {**data, "report.json": json.dumps(report).encode()})


LOG = {
    "category": "missing_wheel",
    "rule_id": "synthetic",
    "packages": [{"name": "not-edited", "specifier": "==1"}],
    "precision": "exact",
    "fully_named": True,
    "log_sha256": "0" * 64,
    "log_bytes": 1,
    "log_capped": False,
}


def search_of(runs: list[tuple[str, str, tuple[str, ...]]], **values: Any) -> Any:
    """Build a search record from (kind, status, edits)."""
    kinds = [kind for kind, _, _ in runs]
    labels: list[str] = []
    for kind in kinds:
        check = kind == "second check"
        first = sum(other != "second check" for other in kinds[: len(labels) + 1])
        labels.append(f"search-{first}{'-check' if check else ''}")
    failed = [status == "failed" for _, status, _ in runs]
    follow_up = any(
        bad and kind != "second check" for bad, kind in zip(failed, kinds, strict=True)
    )
    return SearchReport.model_validate(
        {
            "status": "verified",
            "reason": "",
            "elapsed_seconds": 599.9,
            "limits": vars(DEFAULT_LIMITS),
            "generated": 24 if follow_up else 18,
            "used": {kind.value: kinds.count(kind.value) for kind in RunKind},
            "runs": [
                {
                    "label": label,
                    "kind": kind,
                    "status": status,
                    "edits": edits,
                    "step": "install" if bad else "oracle",
                    "seconds": 1,
                    "log": LOG if bad else None,
                }
                for label, bad, (kind, status, edits) in zip(
                    labels, failed, runs, strict=True
                )
            ],
            "candidate": None,
            "unstable": [
                edits
                for kind, status, edits in runs
                if kind == "second check" and status in ("failed", "rejected_by_oracle")
            ],
            "passed_once": None,
            "diff": None,
            "unknown": (),
            **values,
        }
    )


NORMAL = [("normal", "failed", (f"a=={number}",)) for number in range(1, 9)]
PAIR = ("a==1", "b==1")
WIDE = ("a==1", "b==1", "c==1")


def test_the_limits_themselves_are_allowed() -> None:
    check_bounds(
        search_of(
            [
                ("normal", "passed", ("z==1",)),
                ("second check", "failed", ("z==1",)),
                *NORMAL[1:],
                ("extra", "failed", PAIR),
                ("extra", "passed", WIDE),
                ("second check", "passed", WIDE),
            ]
        )
    )


@pytest.mark.parametrize("status", ["interrupted", "failed"])
def test_a_search_may_go_on_after(status: str) -> None:
    check_bounds(search_of([("normal", status, ("z==1",)), NORMAL[0]]))


@pytest.mark.parametrize(
    "runs",
    [
        [("extra", "failed", PAIR)],
        [*NORMAL[1:], ("extra", "failed", PAIR)],
        [*NORMAL, ("extra", "failed", ("z==1",))],
        [("second check", "passed", ("a==1",))],
        [NORMAL[0], ("second check", "passed", ("a==1",))],
        [("normal", "passed", ("a==1",)), ("second check", "passed", ("b==1",))],
        [("normal", "passed", ("a==1",)), NORMAL[1]],
        [NORMAL[0], NORMAL[0]],
        *(
            [("normal", status, ("z==1",)), NORMAL[0]]
            for status in ("rejected_by_oracle", "out_of_time", "unavailable")
        ),
        *(
            [
                ("normal", "passed", ("z==1",)),
                ("second check", status, ("z==1",)),
                NORMAL[0],
            ]
            for status in ("passed", "rejected_by_oracle", "interrupted")
        ),
    ],
)
def test_an_impossible_order_of_runs_is_refused(
    runs: list[tuple[str, str, tuple[str, ...]]],
) -> None:
    with pytest.raises(GateError, match="cannot make its runs in this order"):
        check_bounds(search_of(runs))


FIRST_PASS: list[tuple[str, str, tuple[str, ...]]] = [
    ("normal", "passed", ("a==1",)),
    ("second check", "passed", ("a==1",)),
]


@pytest.mark.parametrize(
    ("runs", "values"),
    [
        # More than the first batch, although no failed run asked for more.
        (FIRST_PASS, {"generated": 19}),
        (FIRST_PASS, {"generated": 0}),
        ([NORMAL[0], NORMAL[1]], {"generated": 1}),
        (FIRST_PASS, {"generated": 18, "unstable": [("a==1",)]}),
        (
            [("normal", "passed", ("a==1",)), ("second check", "failed", ("a==1",))],
            {"unstable": []},
        ),
    ],
)
def test_impossible_counts_are_refused(
    runs: list[tuple[str, str, tuple[str, ...]]], values: dict[str, Any]
) -> None:
    with pytest.raises(GateError, match="contradicts itself"):
        check_bounds(search_of(runs, **values))


def test_the_first_batch_may_be_full() -> None:
    check_bounds(search_of(FIRST_PASS, generated=18))


@pytest.mark.parametrize("passing", ["2.1", "2.2"])
@pytest.mark.parametrize("stopped", [False, True])
def test_genuine_searches_pass_the_order_check(
    tmp_path: Path, passing: str, stopped: bool
) -> None:
    first = CommandResult(None, interruption="timeout") if stopped else FAILED
    docker = FakeDocker(
        passing,
        candidate_results={"2.1": first} if passing == "2.2" else {},
        oracle_results=[CommandResult(0)] * 2,
    )
    report, _ = repair(tmp_path, docker)
    assert report.search is not None and report.outcome == "repaired"
    check_bounds(SearchReport.model_validate(report.search.record()))


def unsteady_service(first: CommandResult | None = None) -> JobService:
    """2.1 fails its second clean run, or ends with `first`. 2.2 passes twice."""
    results = {"2.2": CommandResult(0)} | ({"2.1": first} if first else {})
    return JobService(
        executor=FakeDocker(
            "2.1",
            host_arch="ppc64le",
            fail_confirmation=True,
            candidate_results=dict(results),
            observation=json.loads(
                json.dumps(OBSERVATION).replace("aarch64", "ppc64le")
            ),
            oracle_results=[CommandResult(0)] * 3,
        ),
        index=FakeIndex(),
    )


@pytest.fixture
def live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository in which the command can still run."""
    return make_g2_repository(tmp_path / "checkout", monkeypatch)


def unsteady_report(
    root: Path, output: Path, first: CommandResult | None = None
) -> tuple[CaseSpec, dict[str, bytes]]:
    case = root / CASES / FIRST / "case.json"
    return command_files(case, output, unsteady_service(first))


def command_files(
    case: Path, output: Path, service: JobService
) -> tuple[CaseSpec, dict[str, bytes]]:
    """Run the real command, with a fake Docker, on one case."""
    result = invoke_plain(
        ["repair", "--case", str(case), "--output-dir", str(output), "--json"], service
    )
    assert result.exit_code == 0
    spec = CaseSpec.model_validate_json(case.read_bytes())
    return spec, {path.name: path.read_bytes() for path in output.iterdir()}


@pytest.mark.parametrize(
    ("first", "statuses"),
    [
        (None, ["passed", "failed", "passed", "passed"]),
        (FAILED, ["failed", "passed", "passed"]),
        (CommandResult(None, interruption="timeout"), ["interrupted", *["passed"] * 2]),
        (CommandResult(137), ["interrupted", *["passed"] * 2]),
    ],
    ids=["second check failed", "install failed", "time-out", "killed"],
)
def test_genuine_histories_are_accepted(
    live: Path, tmp_path: Path, first: CommandResult | None, statuses: list[str]
) -> None:
    spec, data = unsteady_report(live, tmp_path / "output", first)
    report = json.loads(data["report.json"])
    assert [run["status"] for run in runs(report)] == statuses
    inspect(live, spec, data)


def exit_code(attempt: int, code: int | None) -> Change:
    return lambda report: report["attempts"][attempt].update(exit_code=code)


STOPPED = {"state": "unavailable", "interruption": "timeout", "exit_code": None}
HISTORY_CHANGES: dict[str, tuple[Change, str]] = {
    # A failed second check cannot ask for more candidates.
    "19 generated": (lambda r: r["search"].update(generated=19), "contradicts itself"),
    "stopped attempt": (lambda r: r["attempts"][2].update(STOPPED), "do not match"),
    "state only": (
        lambda r: r["attempts"][2].update(state="unavailable"),
        "do not match",
    ),
    "interruption only": (
        lambda r: r["attempts"][2].update(interruption="timeout"),
        "exit code does not fit",
    ),
    "no exit code": (
        lambda r: r["attempts"][2].update(exit_code=None),
        "exit code does not fit",
    ),
    # The three inputs of the last review.
    "passed with 1": (exit_code(-1, 1), "exit code does not fit"),
    "failed with 0": (exit_code(2, 0), "exit code does not fit"),
    "failed with 125": (exit_code(2, 125), "exit code does not fit"),
    "killed": (exit_code(2, 137), "exit code does not fit"),
    "crashed": (exit_code(2, 0xC0000005), "exit code does not fit"),
    "first run passed with 1": (exit_code(1, 1), "exit code does not fit"),
    "baseline with 0": (exit_code(0, 0), "exit code does not fit"),
    "baseline with 127": (exit_code(0, 127), "exit code does not fit"),
    "baseline without code": (exit_code(0, None), "exit code does not fit"),
    "baseline failed later": (
        lambda r: r["attempts"][0].update(step="oracle"),
        "do not match",
    ),
    "no classification": (
        lambda r: r["attempts"][2].update(classification=None),
        "exit code does not fit",
    ),
    "classified as Docker": (
        lambda r: r["attempts"][2]["classification"].update(
            rule_id="execution.environment"
        ),
        "exit code does not fit",
    ),
    "failed by the oracle": (
        lambda r: (
            r["attempts"][2].update(step="oracle"),
            runs(r)[1].update(step="oracle", log=None),
        ),
        "do not match",
    ),
    "rejected at install": (
        lambda r: (
            runs(r)[1].update(status="rejected_by_oracle"),
            r["search"].update(runs=runs(r)[:2]),
            r.update(attempts=r["attempts"][:3]),
        ),
        "run counts",
    ),
    "no log": (lambda r: runs(r)[1].update(log=None), "do not match"),
    "stopped in both": (
        lambda r: (
            r["attempts"][2].update(STOPPED),
            runs(r)[1].update(status="interrupted", log=None),
        ),
        "runs in this order",
    ),
    "forgotten": (lambda r: r["search"].update(unstable=[]), "contradicts itself"),
    "baseline stopped": (
        lambda r: r["attempts"][0].update(state="unavailable"),
        "do not match",
    ),
}


@pytest.mark.parametrize("name", HISTORY_CHANGES)
def test_an_impossible_history_is_refused(
    live: Path, tmp_path: Path, name: str
) -> None:
    change, message = HISTORY_CHANGES[name]
    spec, data = unsteady_report(live, tmp_path / "output")
    report = json.loads(data["report.json"])
    change(report)
    with pytest.raises(GateError, match=message):
        inspect(live, spec, {**data, "report.json": json.dumps(report).encode()})


@pytest.mark.parametrize(
    ("status", "step", "attempt"),
    [
        ("interrupted", "install", {**STOPPED, "interruption": TIME_EXPIRED}),
        ("out_of_time", "install", STOPPED),
        ("interrupted", "oracle", STOPPED),
        ("rejected_by_oracle", "install", {"state": "failure", "exit_code": 1}),
    ],
)
def test_a_run_and_its_attempt_must_fit(
    accepted: Path, status: str, step: str, attempt: dict[str, Any]
) -> None:
    _, data = evidence_of(accepted, FIRST)
    report = json.loads(data["report.json"])
    report["attempts"][1].update(attempt, step=step)
    runs(report)[0].update(status=status, step=step, log=None)
    changed = JobReport.model_validate_json(json.dumps(report))
    with pytest.raises(GateError, match="do not match"):
        check_attempts(changed, changed.search)


@pytest.mark.parametrize(
    "change",
    [
        "",
        "19 generated",
        "stopped attempt",
        "passed with 1",
        "failed with 0",
        "failed with 125",
    ],
)
def test_the_whole_gate_checks_the_history(live: Path, change: str) -> None:
    def cli(
        args: Sequence[str], root: Path, timeout: int
    ) -> subprocess.CompletedProcess[bytes]:
        if args[0] == "doctor" or Path(args[2]).parent.name != FIRST:
            return fake_cli(args, root, timeout)
        words = [*args[:2], str(root / args[2]), *args[3:]]
        result = invoke_plain(words, unsteady_service())
        return subprocess.CompletedProcess(
            args, result.exit_code, result.stdout_bytes, result.stderr_bytes
        )

    run_g2_acceptance.run_gate(live, live / "receipts", cli=cli)
    if change:
        report = load_report(live, FIRST)
        HISTORY_CHANGES[change][0](report)
        reseal(live, FIRST, report)
    summary = check_gate(live, live / "receipts")
    assert (FIRST in summary["counted_repairs"]) is summary["passed"] is (not change)


class PairDocker(FakeDocker):
    """Two pins have to change, and each failure names only one of them."""

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] != "exec" or "pip" not in argv:
            return super().__call__(argv, timeout=timeout, output_limit=output_limit)
        text = (self.containers[argv[2]] / MANIFEST).read_text()
        for name in ("sample-widget", "second-widget"):
            if f"{name}==2.0" in text:
                assert FAILED.stderr is not None
                message = FAILED.stderr.replace(b"sample-widget", name.encode())
                return CommandResult(1, stderr=message)
        self.installed.add(argv[2])
        return CommandResult(0)


@pytest.fixture
def pair(live: Path, tmp_path: Path) -> tuple[CaseSpec, dict[str, bytes]]:
    """The files of a genuine repair that edits two packages."""
    case = live / CASES / FIRST
    (case / "project" / MANIFEST).write_bytes(
        b"sample-widget==2.0\nsecond-widget==2.0\n"
    )
    metadata = json.loads((case / "case.json").read_bytes())
    metadata["pins"]["source_tree_sha256"] = digest_tree(case / "project")
    (case / "case.json").write_text(json.dumps(metadata), encoding="utf-8")
    docker = PairDocker(
        host_arch="ppc64le",
        observation=json.loads(json.dumps(OBSERVATION).replace("aarch64", "ppc64le")),
        oracle_results=[CommandResult(0)] * 2,
    )
    service = JobService(executor=docker, index=FakeIndex())
    return command_files(case / "case.json", tmp_path / "output", service)


def test_a_genuine_two_package_repair_is_accepted(
    live: Path, pair: tuple[CaseSpec, dict[str, bytes]]
) -> None:
    spec, data = pair
    report = json.loads(data["report.json"])
    assert len(report["search"]["candidate"]) == 2
    assert runs(report)[0]["status"] == "failed"
    inspect(live, spec, data)
    for generated, message in ((18, ""), (19, ""), (24, ""), (25, "over a limit")):
        report["search"]["generated"] = generated
        changed = {**data, "report.json": json.dumps(report).encode()}
        if message:
            with pytest.raises(GateError, match=message):
                inspect(live, spec, changed)
        else:
            inspect(live, spec, changed)


def test_a_failure_of_the_edited_package_asks_for_nothing_new(
    live: Path, tmp_path: Path
) -> None:
    spec, data = unsteady_report(live, tmp_path / "output", FAILED)
    report = json.loads(data["report.json"])
    first = runs(report)[0]
    assert first["edits"] == ["sample-widget==2.1"]
    assert [item["name"] for item in first["log"]["packages"]] == ["sample-widget"]
    for generated, message in (
        (18, ""),
        (19, "contradicts itself"),
        (24, "contradicts itself"),
        (25, "over a limit"),
    ):
        report["search"]["generated"] = generated
        changed = {**data, "report.json": json.dumps(report).encode()}
        if message:
            with pytest.raises(GateError, match=message):
                inspect(live, spec, changed)
        else:
            inspect(live, spec, changed)


@pytest.mark.parametrize(
    ("edits", "log", "allowed"),
    [
        (("a==1", "b==1"), {}, True),
        (("a==1", "b==1", "c==1"), {}, False),
        (("not-edited==2",), {}, False),
        (("a==1",), {"packages": []}, False),
        (("a==1",), {"precision": "inferred"}, False),
        (("a==1",), {"fully_named": False}, False),
    ],
)
def test_only_a_new_package_below_the_limit_allows_more_candidates(
    edits: tuple[str, ...], log: dict[str, Any], allowed: bool
) -> None:
    record = search_of([("normal", "failed", edits)], generated=19)
    data = record.model_dump(mode="json")
    data["runs"][0]["log"].update(log)
    record = SearchReport.model_validate_json(json.dumps(data))
    if allowed:
        check_bounds(record)
    else:
        with pytest.raises(GateError, match="contradicts itself"):
            check_bounds(record)


@pytest.mark.parametrize(
    ("case", "attempt", "code"),
    [(NAMES[0], 0, 1), (NAMES[0], 0, None), (NAMES[-1], 0, 0), (NAMES[-1], 0, 126)],
)
def test_the_controls_need_fitting_exit_codes(
    accepted: Path, case: str, attempt: int, code: int | None
) -> None:
    spec, data = evidence_of(accepted, case)
    inspect(accepted, spec, data)
    report = json.loads(data["report.json"])
    exit_code(attempt, code)(report)
    with pytest.raises(GateError, match="exit code does not fit"):
        inspect(accepted, spec, {**data, "report.json": json.dumps(report).encode()})


def test_a_second_check_never_asks_for_more_candidates() -> None:
    runs: list[tuple[str, str, tuple[str, ...]]] = [
        ("normal", "passed", ("a==1",)),
        # Its failed install names a package that was not edited.
        ("second check", "failed", ("a==1",)),
        ("normal", "passed", ("a==2",)),
        ("second check", "passed", ("a==2",)),
    ]
    check_bounds(search_of(runs, generated=18))
    with pytest.raises(GateError, match="contradicts itself"):
        check_bounds(search_of(runs, generated=19))


@pytest.mark.parametrize(
    ("code", "interruption", "fits"),
    [(None, "timeout", True), (1, "timeout", False), (None, None, False)],
)
def test_a_stopped_attempt_has_a_reason_and_no_exit_code(
    code: int | None, interruption: str | None, fits: bool
) -> None:
    attempt = Attempt(
        "search-1", JobState.UNAVAILABLE, "install", code, "", None, interruption
    )
    assert exit_fits(attempt, 0) is fits


@pytest.mark.parametrize(("code", "fits"), [(2, True), (1, False)])
def test_the_job_repeats_the_code_of_its_last_failed_candidate(
    accepted: Path, code: int, fits: bool
) -> None:
    _, data = evidence_of(accepted, NAMES[-1])
    report = json.loads(data["report.json"])
    failed = {**report["attempts"][0], "label": "search-1", "exit_code": 2}
    report["attempts"].append(failed)
    report["result"]["execution"]["exit_code"] = code
    changed = JobReport.model_validate_json(json.dumps(report))
    if fits:
        check_exits(changed, 0)
    else:
        with pytest.raises(GateError, match="exit code of the job"):
            check_exits(changed, 0)


def test_the_job_repeats_the_exit_code_of_its_attempt(accepted: Path) -> None:
    spec, data = evidence_of(accepted, NAMES[-1])
    report = json.loads(data["report.json"])
    report["result"]["execution"]["exit_code"] = 3
    with pytest.raises(GateError, match="exit code of the job"):
        inspect(accepted, spec, {**data, "report.json": json.dumps(report).encode()})


@pytest.mark.parametrize(
    ("step", "code", "oracle_exit", "fits"),
    [
        ("build", 1, 0, True),
        ("build", 125, 0, False),
        ("test", 2, 0, True),
        ("test", 0, 0, False),
        ("oracle", 1, 0, True),
        ("oracle", 0, 0, False),
        # An oracle may have to end with another code than 0.
        ("oracle", 0, 3, True),
        ("oracle", 3, 3, False),
        ("install", 3, 3, True),
        ("install", 128, 0, True),
        ("install", 129, 0, False),
        ("install", 193, 0, True),
        ("install", -9, 0, False),
    ],
)
def test_the_exit_code_of_each_step(
    step: Step, code: int, oracle_exit: int, fits: bool
) -> None:
    failure = FailureClassification("unknown", "low", "synthetic", reason="")
    attempt = Attempt("search-1", JobState.FAILURE, step, code, "", failure)
    assert exit_fits(attempt, oracle_exit) is fits


CONTROL_CHANGES: dict[str, tuple[str, Change]] = {
    "searched": (NAMES[0], lambda r: r.update(repair_method="search")),
    "no attempts": (NAMES[0], lambda r: r.update(attempts=[])),
    "extra attempt": (NAMES[0], lambda r: r["attempts"].append(r["attempts"][0])),
    "unrecorded run": (NAMES[-1], lambda r: r["attempts"].append(r["attempts"][0])),
    "used an AI": (
        NAMES[0],
        lambda r: r["result"]["job"]["budget"].update(max_provider_calls=1),
    ),
    "single pass": (NAMES[-1], lambda r: r.update(repair_method="single-pass")),
    "no search": (NAMES[-1], lambda r: r.update(search=None)),
    "time-out": (NAMES[-1], lambda r: r["search"].update(status="timeout")),
    "limit": (NAMES[-1], lambda r: r["search"].update(status="resource_limit")),
    "no Docker": (
        NAMES[-1],
        lambda r: r["search"].update(status="infrastructure_unavailable"),
    ),
}


@pytest.mark.parametrize("name", CONTROL_CHANGES)
def test_a_control_must_end_as_expected(accepted: Path, name: str) -> None:
    case, change = CONTROL_CHANGES[name]
    spec, data = evidence_of(accepted, case)
    inspect(accepted, spec, data)
    report = json.loads(data["report.json"])
    change(report)
    with pytest.raises(GateError):
        inspect(accepted, spec, {**data, "report.json": json.dumps(report).encode()})


def reseal(root: Path, name: str, report: dict[str, Any]) -> None:
    """Write a changed report and make every checksum fit it."""
    folder = root / "receipts" / name
    (folder / "report.json").write_text(json.dumps(report), encoding="utf-8")
    receipt = json.loads((folder / RECEIPT).read_bytes())
    hashes = receipt["artifact_sha256"]
    del hashes[CHECKSUMS]
    changed = (folder / "report.json").read_bytes()
    hashes["report.json"] = hashlib.sha256(changed).hexdigest()
    (folder / CHECKSUMS).write_bytes(checksum_lines(hashes))
    hashes[CHECKSUMS] = hashlib.sha256((folder / CHECKSUMS).read_bytes()).hexdigest()
    text = Evidence.model_validate(receipt).model_dump_json(indent=2) + "\n"
    (folder / RECEIPT).write_bytes(text.encode())
    _reseal(root / "receipts")


def load_report(root: Path, name: str) -> dict[str, Any]:
    value = json.loads((root / "receipts" / name / "report.json").read_bytes())
    assert isinstance(value, dict)
    return value


def test_a_resealed_fallback_repair_fails_the_whole_gate(checkout: Path) -> None:
    report = load_report(checkout, FIRST)
    # Without a real change the new checksums are accepted.
    reseal(checkout, FIRST, report)
    assert check_gate(checkout, checkout / "receipts")["passed"]
    report["repair_method"] = "single-pass"
    reseal(checkout, FIRST, report)
    summary = check_gate(checkout, checkout / "receipts")
    assert not summary["passed"] and not any(summary["checklist"].values())
    assert summary["errors"] == [
        f"{FIRST}: The repair was not made by the search",
        "Only 2 repairs count, 3 are needed",
    ]


@pytest.mark.parametrize(
    "change", [{"tool_version": "0.1.0"}, {"tool_sha256": "f" * 64}]
)
def test_all_receipts_come_from_one_tool(
    checkout: Path, change: dict[str, str]
) -> None:
    reseal(checkout, NAMES[0], load_report(checkout, NAMES[0]) | change)
    summary = check_gate(checkout, checkout / "receipts")
    message = "The receipts come from different versions of the tool"
    assert summary["errors"] == [message] and not summary["passed"]


def test_a_changed_original_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_g2_repository(tmp_path / "checkout", monkeypatch)

    def spoil(
        args: Sequence[str], root: Path, timeout: int
    ) -> subprocess.CompletedProcess[bytes]:
        result = fake_cli(args, root, timeout)
        if args[0] == "repair" and FIRST in args[2]:
            (root / args[2]).with_name("project").joinpath("app.py").write_text("x")
        return result

    with pytest.raises(GateError, match="changed an original project"):
        run_g2_acceptance.run_gate(root, root / "receipts", cli=spoil)
    assert not (root / "receipts").exists()


def test_the_first_gate_ignores_the_new_options(accepted: Path) -> None:
    # The G1 checker alone would accept these reports for its own three cases.
    assert (accepted / CASES / FIRST / "project" / MANIFEST).is_file()
    assert check_g1_signoff.check_repository.__kwdefaults__ == {
        "allow_missing": False,
        "gate": "G1",
        "select": check_g1_signoff.case_specs,
        "inspect": None,
    }
