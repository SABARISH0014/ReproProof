import hashlib
import json
import shutil
import stat
import struct
import subprocess
from collections.abc import Sequence
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from test_cli import invoke_plain, plain_text
from test_repair import (
    FAILED,
    MANIFEST,
    NO_VERSIONS,
    OBSERVATION,
    FakeDocker,
    FakeIndex,
)

from reproproof.environment import CommandResult
from reproproof.job_output import ARCHIVE, JobReport
from reproproof.jobs import JobService
from reproproof.source_tree import snapshot, tree_hash
from reproproof.targets import resolve_python_target
from scripts import check_g1_signoff, report_schema, run_g1_acceptance
from scripts.check_g1_signoff import (
    EXPECTED,
    RECEIPT,
    Evidence,
    GateError,
    checksum_lines,
)
from scripts.check_g1_signoff import MANIFEST as CHECKSUMS


def digest_tree(project: Path) -> str:
    return tree_hash(snapshot(project), [])


def test_retained_g1_evidence_still_covers_three_cases() -> None:
    report = check_g1_signoff.check_repository(
        check_g1_signoff.ROOT, check_g1_signoff.EVIDENCE
    )
    assert report["passed"], report["errors"]
    assert report["cases_checked"] == 3


def test_g1_reports_ppc64le_case_with_an_arm64_label(repository: Path) -> None:
    case = repository / "benchmarks/cases/py-synthetic-repair/case.json"
    data = json.loads(case.read_bytes())
    data["target"]["label"] = "linux/arm64"
    case.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(
        GateError, match="py-synthetic-repair: target label does not match OS/CPU"
    ):
        check_g1_signoff.case_specs(repository)


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_repository(tmp_path / "checkout", monkeypatch)


def make_repository(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    reports = root / "docs/reports"
    reports.mkdir(parents=True)
    for name in ("v1.schema.json", "v2.schema.json"):
        (reports / name).write_bytes(
            (check_g1_signoff.ROOT / "docs/reports" / name).read_bytes()
        )
    case_root = root / "benchmarks/cases"
    monkeypatch.setattr("reproproof.jobs.CASE_ROOT", case_root)
    target = "linux/ppc64le"
    image = resolve_python_target(target)[1].partition("@")[2]
    for outcome in EXPECTED:
        case = case_root / f"py-synthetic-{outcome}"
        project = case / "project"
        project.mkdir(parents=True)
        (project / MANIFEST).write_bytes(b"sample-widget==2.0\n")
        (project / "app.py").write_bytes(b"print('ready')\n")
        oracle = b"raise SystemExit(0)\n"
        (case / "check.py").write_bytes(oracle)
        metadata = {
            "id": case.name,
            "ecosystem": "python",
            "outcome_class": outcome,
            "target": {
                "os": "linux",
                "cpu": "ppc64le",
                "label": target,
                "runtime": "3.12.1",
                "image": "python:3.12.1",
            },
            "failure_description": "",
            "expected_failure_class": None
            if outcome == "compatible"
            else "NoMatchingDistribution",
            "allowed_edits": [] if outcome == "unrepairable" else [MANIFEST],
            "pins": {
                "runner_image_digest": image,
                "source_tree_sha256": digest_tree(project),
                "oracle_sha256": {"check.py": hashlib.sha256(oracle).hexdigest()},
                "dependency_artifacts": [],
            },
            "oracle": {
                "files": ["check.py"],
                "command": ["python", "{oracle}/check.py"],
                "expected_exit_status": 0,
            },
            "synthetic": True,
            "notes": "",
            "negative_patch": f"{case.name}-negative.patch"
            if outcome == "repair"
            else None,
            "executable_files": [],
        }
        (case / "case.json").write_text(json.dumps(metadata), encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def sealed_checkout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    with pytest.MonkeyPatch.context() as patch:
        root = make_repository(tmp_path_factory.mktemp("sealed") / "checkout", patch)
        run_g1_acceptance.run_acceptance(root, root / "receipts", cli=FakeClient())
    return root


@pytest.fixture
def copied_checkout(tmp_path: Path, sealed_checkout: Path) -> Path:
    return shutil.copytree(sealed_checkout, tmp_path / "checkout")


def fake_service(outcome: str) -> JobService:
    baseline = {
        "repair": FAILED,
        "compatible": CommandResult(0),
        "unrepairable": NO_VERSIONS,
    }[outcome]
    return JobService(
        executor=FakeDocker(
            "2.1",
            baseline=baseline,
            host_arch="ppc64le",
            observation=json.loads(
                json.dumps(OBSERVATION).replace("aarch64", "ppc64le")
            ),
            oracle_results=[CommandResult(0), CommandResult(0)],
        ),
        index=FakeIndex(),
    )


@pytest.mark.parametrize("shape", EXPECTED)
def test_cli_g1_case_outputs(repository: Path, shape: str, output_style: None) -> None:
    case = repository / f"benchmarks/cases/py-synthetic-{shape}/case.json"
    project = case.parent / "project"
    before = digest_tree(project)
    output = repository / "output"
    result = invoke_plain(
        ["repair", "--case", str(case), "--output-dir", str(output), "--json"],
        fake_service(shape),
    )
    code, outcome, verified, filenames = EXPECTED[shape]
    assert result.exit_code == code
    report = JobReport.model_validate_json(result.stdout)
    assert report == JobReport.model_validate_json(
        (output / "report.json").read_bytes()
    )
    assert report.outcome == outcome and report.result is not None
    assert report.result.verified == verified
    assert {entry.name for entry in output.iterdir()} == filenames | {CHECKSUMS}
    assert digest_tree(project) == before
    hashes = {
        name: hashlib.sha256((output / name).read_bytes()).hexdigest()
        for name in filenames
    }
    assert check_g1_signoff.manifest_matches((output / CHECKSUMS).read_bytes(), hashes)
    if shape == "repair":
        assert hashes[ARCHIVE] == report.archive_sha256
        with ZipFile(output / ARCHIVE) as archive:
            assert archive.read(MANIFEST) == b"sample-widget==2.1\n"
            assert archive.read("app.py") == (project / "app.py").read_bytes()
        assert (output / "dependency.diff").read_bytes() == (
            b"--- a/requirements.txt\n+++ b/requirements.txt\n@@ -1 +1 @@\n"
            b"-sample-widget==2.0\n+sample-widget==2.1\n"
        )
    else:
        assert report.archive_sha256 is None


class FakeClient:
    def __init__(self, issue: str = "") -> None:
        self.issue = issue
        self.calls: list[tuple[str, ...]] = []

    def __call__(
        self, args: Sequence[str], root: Path, timeout: int
    ) -> subprocess.CompletedProcess[bytes]:
        assert 0 < timeout <= 660
        self.calls.append(tuple(args))
        if args[0] == "doctor":
            assert args == ["doctor", "--json", "--target", "linux/ppc64le"]
            ready = self.issue not in {"doctor", "doctor-unready"}
            document = {
                "python_version": "3.12.0",
                "package_version": "0.1.0",
                "ready": ready,
                "checks": [
                    {
                        "check": "docker",
                        "status": "ok" if ready else "fail",
                        "reason": "Synthetic",
                    }
                ],
            }
            return subprocess.CompletedProcess(
                args, int(self.issue == "doctor"), stdout=json.dumps(document).encode()
            )
        case = root / args[2]
        shape = case.parent.name.removeprefix("py-synthetic-")
        result = invoke_plain(
            [args[0], args[1], str(case), *args[3:]], fake_service(shape)
        )
        if self.issue == "artifact" and shape == "repair":
            (Path(args[4]) / "RUN.txt").write_text("modified")
        if self.issue == "original" and shape == "repair":
            (case.parent / "project" / "app.py").write_text("modified")
        stdout = result.stdout_bytes
        if shape == "repair":
            output = Path(args[4])
            report_path = output / "report.json"
            report = json.loads(stdout)
            if self.issue == "stdout":
                report["reason"] = "different"
                stdout = json.dumps(report).encode()
            if self.issue == "extra":
                (output / "unexpected").touch()
            if self.issue in {"archive", "oracle", "private", "kernel-release"}:
                if self.issue == "archive":
                    report["archive_sha256"] = "f" * 64
                elif self.issue == "oracle":
                    report["validation"] = "declared-tests"
                    if report["outcome"] == "repaired":
                        # A report that is right in itself, but has no oracle.
                        report["repair_validation"] = "limited"
                        report["result"]["verified"] = False
                elif self.issue == "kernel-release":
                    profile = report["result"]["execution"]["environment"]
                    docker = next(
                        item
                        for item in profile["provenance"]
                        if item["source"] == "docker"
                    )
                    reference = json.loads(docker["reference"])
                    reference["uname"] = {
                        "system": "Linux",
                        "release": "6.18.33.2-microsoft-standard-WSL2",
                        "version": "#1 SMP PREEMPT_DYNAMIC Thu Jun 18 21:38:49 UTC 2026",
                        "machine": "ppc64le",
                    }
                    docker["reference"] = json.dumps(reference)
                else:
                    report["reason"] = "Failed under /home/synthetic-user/work"
                stdout = json.dumps(report).encode()
                report_path.write_bytes(stdout)
                _reseal(output)
        return subprocess.CompletedProcess(
            args,
            result.exit_code,
            stdout=stdout,
            stderr=result.stderr_bytes,
        )


@pytest.mark.parametrize("issue", ["", "kernel-release"])
def test_acceptance_writes_private_free_receipts(
    repository: Path, output_style: None, issue: str
) -> None:
    evidence = repository / "receipts"
    fake = FakeClient(issue)
    run_g1_acceptance.run_acceptance(repository, evidence, cli=fake)
    assert [args[0] for args in fake.calls] == ["doctor", "repair", "repair", "repair"]
    assert check_g1_signoff.check_repository(repository, evidence) == {
        "passed": True,
        "pending": False,
        "cases_checked": 3,
        "errors": [],
    }
    assert len(list(evidence.glob("*/*.zip"))) == 1
    assert str(repository) not in "".join(
        file.read_text() for file in evidence.glob("*/*.json")
    )
    with pytest.raises(ValueError, match="Output already exists"):
        run_g1_acceptance.run_acceptance(repository, evidence, cli=fake)
    assert len(fake.calls) == 4


@pytest.mark.parametrize(
    ("text", "private"),
    [
        ("10.0.0.5", True),
        ("192.168.1.5:8080", True),
        ("http://10.1.2.3/x", True),
        ("127.0.0.1", True),
        ("3.12.16.0", True),
        ("version 3.12.16.0:8080", True),
        ("6.18.33.2-microsoft-standard-WSL2 and 10.0.0.5", True),
        ("6.18.33.2-microsoft-standard-WSL2", False),
        ("5.15.167.4-microsoft-standard-WSL2", False),
        ("6.6.87.2-linuxkit", False),
        ("10.1.2.3-prod", False),
        ("version 3.12.16.0", False),
        ("1.2.3.4.5", False),
        ("256.2.3.4", False),
        ("1.2.3.256", False),
    ],
)
def test_ipv4_scan_in_plain_and_json_text(
    tmp_path: Path, text: str, private: bool
) -> None:
    assert check_g1_signoff.has_ip_address(text, allow_release_versions=True) is private
    path = tmp_path / "report.json"
    json_text = json.dumps({"reason": text})
    # Hide periods from the raw IP scan. JSON decoding must restore them.
    for content in (None, json_text, json_text.replace(".", r"\u002e")):
        if content is not None:
            path.write_bytes(content.encode())
        with pytest.MonkeyPatch.context() as patch:
            # URL detection is tested separately and would mask an IP regression here.
            patch.setitem(check_g1_signoff.PRIVATE, "hostname", r"(?!)")
            if private:
                with pytest.raises(GateError, match="IP address"):
                    if content is None:
                        check_g1_signoff.scan_text("plain", text.encode())
                    else:
                        check_g1_signoff.read_evidence(path)
            elif content is None:
                check_g1_signoff.scan_text("plain", text.encode())
            else:
                assert check_g1_signoff.read_evidence(path) == content.encode()


@pytest.mark.parametrize(
    "relative",
    [
        "benchmarks/receipts",
        "benchmarks/cases/py-synthetic-compatible/project/evidence",
        "docs/../benchmarks/receipts",
        "benchmarks/./receipts",
    ],
)
def test_acceptance_refuses_to_write_inside_benchmarks(
    repository: Path,
    relative: str,
) -> None:
    output = repository / relative
    fake = FakeClient()
    with pytest.raises(ValueError, match="outside benchmarks"):
        run_g1_acceptance.run_acceptance(repository, output, cli=fake)
    assert not fake.calls and not output.exists()


def test_runner_rejects_case_variant(repository: Path) -> None:
    alternate = repository / "BENCHMARKS"
    alternate.mkdir(exist_ok=True)
    fake = FakeClient()
    with pytest.raises(GateError, match="outside benchmarks"):
        run_g1_acceptance.run_acceptance(repository, alternate / "out", cli=fake)
    assert not fake.calls


@pytest.mark.parametrize("kind", ["dot", "existing", "junction"])
def test_runner_rejects_unsafe_output(
    repository: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    output = repository / ("." if kind == "dot" else "existing")
    if kind != "dot":
        output.mkdir()
    message = "Output already exists"
    if kind == "junction":
        junction = output
        output = junction / "output"
        original = Path.lstat

        def lstat(path: Path) -> object:
            if path == junction:
                return SimpleNamespace(
                    st_mode=stat.S_IFDIR,
                    st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                )
            return original(path)

        monkeypatch.setattr(
            Path,
            "lstat",
            lstat,
        )
        message = "without links or junctions"
    fake = FakeClient()
    with pytest.raises(ValueError, match=message):
        run_g1_acceptance.run_acceptance(repository, output, cli=fake)
    assert not fake.calls


def test_runner_rejects_case_pin_mismatch_before_docker(repository: Path) -> None:
    path = repository / "benchmarks/cases/py-synthetic-repair/case.json"
    document = json.loads(path.read_bytes())
    document["pins"]["runner_image_digest"] = "sha256:" + "a" * 64
    path.write_text(json.dumps(document))
    fake = FakeClient()
    with pytest.raises(GateError, match="Doctor and case image pins"):
        run_g1_acceptance.run_acceptance(repository, repository / "receipts", cli=fake)
    assert not fake.calls


@pytest.mark.parametrize("change", ["missing", "duplicate"])
def test_checker_requires_all_three_case_specs(repository: Path, change: str) -> None:
    path = repository / "benchmarks/cases/py-synthetic-repair/case.json"
    if change == "missing":
        path.unlink()
    else:
        duplicate = path.parent.with_name("py-synthetic-duplicate")
        duplicate.mkdir()
        document = json.loads(path.read_bytes())
        document["id"] = duplicate.name
        document["negative_patch"] = duplicate.name + "-negative.patch"
        (duplicate / "case.json").write_text(json.dumps(document))
    with pytest.raises(GateError, match="one Python case per G1 outcome"):
        check_g1_signoff.case_specs(repository)


@pytest.mark.parametrize(
    ("issue", "message"),
    [
        ("doctor", "Doctor did not report"),
        ("doctor-unready", "Doctor did not report"),
        ("artifact", "failed its checksum"),
        ("original", "changed an original project"),
        ("stdout", "expected JSON report"),
        ("archive", "archive and report checksums differ"),
        ("oracle", "missing execution or supplied oracle"),
        ("extra", "unexpected artifact set"),
        ("private", r"report\.json: Evidence contains private data \(home path\)"),
    ],
)
def test_acceptance_refuses_unsound_evidence(
    repository: Path, issue: str, message: str, output_style: None
) -> None:
    evidence = repository / "receipts"
    fake = FakeClient(issue)
    with pytest.raises(GateError, match=message):
        run_g1_acceptance.run_acceptance(repository, evidence, cli=fake)
    assert not evidence.exists()
    if issue.startswith("doctor"):
        assert len(fake.calls) == 1


def _reseal(evidence: Path) -> None:
    (evidence / CHECKSUMS).write_bytes(
        checksum_lines(
            {
                path.relative_to(evidence).as_posix(): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for path in evidence.rglob("*")
                if path.is_file() and path != evidence / CHECKSUMS
            }
        )
    )


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "artifact",
        "original",
        "repair",
        "compatible",
        "unrepairable",
        "receipt-hash",
        "secret",
        "ip",
        "email",
        "account",
        "hostname",
        "pin",
        "image",
        "names",
        "manifest",
        "command",
        "case-id",
        "unknown",
        "elapsed",
        "execution",
        "no-zip",
        "duplicate-home",
        "duplicate",
        "noncanonical",
        "crlf",
        "oversized",
        "link",
        "copied-hash",
    ],
)
def test_g1_checker_rejects_tampering(
    copied_checkout: Path, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = copied_checkout
    evidence = repository / "receipts"
    shape = change if change in {"compatible", "unrepairable"} else "repair"
    directory = evidence / f"py-synthetic-{shape}"
    path = directory / RECEIPT
    record = json.loads(path.read_bytes())
    if change == "missing":
        directory.rename(evidence / "wrong")
    elif change == "artifact":
        record["artifact_sha256"]["report.json"] = "0" * 64
    elif change == "original":
        record["original_after"] = "a" * 64
    elif change == "repair":
        record["verified"] = False
    elif change == "compatible":
        record["outcome"] = "repaired"
    elif change == "unrepairable":
        record["exit_code"] = 0
    elif change == "receipt-hash":
        record["elapsed_seconds"] += 1
    elif change == "secret":
        record["unexpected"] = "Bearer " + "synthetic-value"
    elif change == "ip":
        record["unexpected"] = "192.0.2.10"
    elif change == "email":
        record["unexpected"] = "example-user@host.invalid"
    elif change == "account":
        record["unexpected"] = "123456789012"
    elif change == "hostname":
        record["observed"]["runtime"] = "private.host.invalid"
    elif change == "pin":
        record["original_before"] = record["original_after"] = "f" * 64
    elif change == "image":
        record["image_digest"] = "sha256:" + "f" * 64
    elif change == "names":
        record["artifact_sha256"]["unexpected"] = "f" * 64
    elif change == "manifest":
        record["artifact_sha256"][CHECKSUMS] = "f" * 64
    elif change == "command":
        record["command"][1] = "analyse"
    elif change == "case-id":
        record["case_id"] = "py-synthetic-other"
    elif change == "unknown":
        record["unexpected"] = "ordinary value"
    elif change == "elapsed":
        record["elapsed_seconds"] = 1e9
    elif change == "execution":
        record["observed"]["execution"] = "emulated"
    elif change == "no-zip":
        (directory / ARCHIVE).unlink()
    elif change == "copied-hash":
        report_file = directory / "report.json"
        document = json.loads(report_file.read_bytes())
        document["reason"] = "Changed and resealed at the root only"
        report_file.write_bytes(json.dumps(document).encode())
    elif change == "link":
        original = Path.lstat

        def lstat(candidate: Path) -> object:
            return (
                SimpleNamespace(st_mode=stat.S_IFLNK)
                if candidate == directory
                else original(candidate)
            )

        monkeypatch.setattr(Path, "lstat", lstat)
    if change in {"duplicate-home", "duplicate"}:
        first = (
            b'{"case_id": "/home/guest/test",'
            if change == "duplicate-home"
            else b'{"case_id": "py-synthetic-other",'
        )
        path.write_bytes(first + path.read_bytes()[1:])
    elif change == "crlf":
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    elif change == "oversized":
        path.write_bytes(b" " * (check_g1_signoff.CAPS[RECEIPT] + 1))
    elif change == "noncanonical":
        path.write_text(json.dumps(record), encoding="utf-8")
    elif change not in {"missing", "link"}:
        try:
            encoded = Evidence.model_validate(record).model_dump_json(indent=2) + "\n"
        except ValueError:
            encoded = json.dumps(record)
        path.write_bytes(encoded.encode())
    if change not in {"receipt-hash", "link"}:
        _reseal(evidence)
    report = check_g1_signoff.check_repository(repository, evidence)
    assert not report["passed"] and report["errors"]
    if change == "missing":
        assert (
            "The G1 evidence file set does not match the Python cases"
            in report["errors"]
        )
    assert "synthetic-value" not in str(report) and "192.0.2.10" not in str(report)
    if change in {"secret", "ip", "email", "account"}:
        assert any(
            "Evidence contains private data" in error for error in report["errors"]
        )
    expected = {
        "hostname": "private data",
        "link": "linked or invalid",
        "no-zip": "unknown or missing",
        "crlf": "CRLF",
        "oversized": "oversized",
        "noncanonical": "not canonical",
        "execution": "disagrees with report.json",
        "duplicate-home": "home path",
        "duplicate": "Duplicate JSON key",
        "pin": "Original tree digests",
        "image": "Observed target or image",
        "names": "Unexpected artifact names",
        "manifest": "Artifact manifest hash",
        "command": "Case identity or command",
        "case-id": "Case identity or command",
        "unknown": "Evidence is missing or invalid",
        "copied-hash": "artifact hash does not match",
    }
    if change in expected:
        assert any(expected[change] in error for error in report["errors"])


@pytest.mark.parametrize(
    "change",
    [
        "zip",
        "members",
        "report",
        "verdict",
        "diff",
        "zip-comment",
        "extra",
        "member-comment",
        "member-name",
        "local-extra",
        "zip-bomb",
        "zip-symlink",
        "report-image",
        "report-source",
        "report-archive",
        "report-diff",
        "candidate",
        "decoded-home",
        "unknown-cpu",
    ],
)
def test_checker_rederives_evidence_even_after_rehashing(
    copied_checkout: Path, change: str
) -> None:
    repository = copied_checkout
    evidence = repository / "receipts"
    directory = evidence / "py-synthetic-repair"
    receipt_path = directory / RECEIPT
    receipt = json.loads(receipt_path.read_bytes())
    report_path = directory / "report.json"
    report = json.loads(report_path.read_bytes())
    if change.startswith("zip") or change in {
        "members",
        "extra",
        "member-comment",
        "member-name",
        "local-extra",
    }:
        archive = directory / ARCHIVE
        swapped = BytesIO()
        with ZipFile(archive) as original, ZipFile(swapped, "w") as altered:
            if change == "zip-comment":
                altered.comment = b"/home/private/value"
            for member in original.infolist():
                raw = original.read(member)
                if member.filename == "app.py":
                    if change == "members":
                        continue
                    if change == "zip":
                        raw = b"changed\n"
                    elif change == "extra":
                        value = b"machine.private.zone"
                        member.extra = struct.pack("<HH", 0xCAFE, len(value)) + value
                    elif change == "member-comment":
                        member.comment = b"/home/private/value"
                    elif change == "member-name":
                        member.filename = "machine.private.zone"
                    elif change == "zip-bomb":
                        raw = b"x" * (check_g1_signoff.CAPS[ARCHIVE] + 1)
                        member.compress_type = ZIP_DEFLATED
                    elif change == "zip-symlink":
                        member.external_attr = stat.S_IFLNK << 16
                altered.writestr(member, raw)
        archive_bytes = bytearray(swapped.getvalue())
        if change == "local-extra":
            archive_bytes[28:30] = b"\1\0"
        archive.write_bytes(archive_bytes)
        report["archive_sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    elif change == "report":
        report["elapsed_seconds"] = "1"
    elif change == "verdict":
        # A valid but incompatible report must not serve as proof of repair.
        report = json.loads(
            (evidence / "py-synthetic-compatible/report.json").read_bytes()
        )
    elif change == "diff":
        (directory / "dependency.diff").write_bytes(b"--- wrong\n")
    elif change in {"report-image", "report-source", "report-archive"}:
        key = {
            "report-image": "image_digest",
            "report-source": "source_tree_sha256",
            "report-archive": "archive_sha256",
        }[change]
        report[key] = ("sha256:" if change == "report-image" else "") + "f" * 64
    elif change == "report-diff":
        report["result"]["execution"]["diff"] = "--- wrong\n"
    elif change == "candidate":
        report["result"]["candidate"]["edits"][0]["replacement"] = (
            "sample-widget==8.0\n"
        )
    elif change == "decoded-home":
        report["reason"] = "/home/private/value"
    else:
        profile = report["result"]["execution"]["environment"]
        docker = next(
            item for item in profile["provenance"] if item["source"] == "docker"
        )
        reference = json.loads(docker["reference"])
        reference["host"]["cpu"] = "unknown"
        docker["reference"] = json.dumps(reference)
    raw_report = json.dumps(report)
    if change == "decoded-home":
        raw_report = raw_report.replace("/home/", r"\u002fhome/")
    report_path.write_text(raw_report, encoding="utf-8")
    for name in (ARCHIVE, "report.json", "dependency.diff"):
        receipt["artifact_sha256"][name] = hashlib.sha256(
            (directory / name).read_bytes()
        ).hexdigest()
    hashes = {
        key: val for key, val in receipt["artifact_sha256"].items() if key != CHECKSUMS
    }
    (directory / CHECKSUMS).write_bytes(checksum_lines(hashes))
    receipt["artifact_sha256"][CHECKSUMS] = hashlib.sha256(
        (directory / CHECKSUMS).read_bytes()
    ).hexdigest()
    receipt_path.write_bytes(
        (Evidence.model_validate(receipt).model_dump_json(indent=2) + "\n").encode()
    )
    _reseal(evidence)
    result = check_g1_signoff.check_repository(repository, evidence, allow_missing=True)
    expected = {
        "zip": "ZIP changed",
        "members": "ZIP member set",
        "report": "JSON Schema",
        "verdict": "Receipt verdict",
        "diff": "Dependency diff",
        "zip-comment": "comments or extra fields",
        "extra": "comments or extra fields",
        "member-comment": "comments or extra fields",
        "local-extra": "local extra fields",
        "member-name": "ZIP member name",
        "zip-bomb": "oversized or non-regular members",
        "zip-symlink": "oversized or non-regular members",
        "report-image": "image or original digest",
        "report-source": "image or original digest",
        "report-archive": "ZIP hash disagrees",
        "report-diff": "Dependency diff",
        "candidate": "reported manifest edit",
        "decoded-home": "private data (home path)",
        "unknown-cpu": "unknown daemon architecture",
    }
    assert not result["passed"] and any(
        expected[change] in error for error in result["errors"]
    )


@pytest.mark.parametrize("change", ["execution", "requested"])
def test_report_facts_checks_environment_independently(
    sealed_checkout: Path, change: str
) -> None:
    report = JobReport.model_validate_json(
        (sealed_checkout / "receipts/py-synthetic-repair/report.json").read_bytes()
    )
    result = report.result
    assert result is not None
    execution = result.execution
    profile = execution.environment
    assert profile is not None
    updates = (
        {"execution": "emulated"}
        if change == "execution"
        else {"requested": profile.requested.model_copy(update={"cpu": "amd64"})}
    )
    altered = report.model_copy(
        update={
            "result": result.model_copy(
                update={
                    "execution": execution.model_copy(
                        update={"environment": profile.model_copy(update=updates)}
                    )
                }
            )
        }
    )
    with pytest.raises(GateError, match="inconsistent execution platform"):
        check_g1_signoff.report_facts(altered)


def test_g1_missing_evidence_is_pending_not_passed(repository: Path) -> None:
    directory = repository / "receipts"
    strict = check_g1_signoff.check_repository(repository, directory)
    deferred = check_g1_signoff.check_repository(
        repository, directory, allow_missing=True
    )
    assert strict["pending"] and strict["errors"] and not strict["passed"]
    assert deferred["pending"] and not deferred["errors"] and not deferred["passed"]
    directory.mkdir()
    assert check_g1_signoff.check_repository(repository, directory, allow_missing=True)[
        "errors"
    ]


@pytest.mark.parametrize("allow_missing", [True, False])
def test_g1_checker_cli_reports_pending(
    repository: Path,
    allow_missing: bool,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    output_style: None,
) -> None:
    monkeypatch.setattr(check_g1_signoff, "ROOT", repository)
    args = ["check_g1_signoff", "--evidence-dir", str(repository / "receipts")]
    if allow_missing:
        args.append("--allow-missing")
    monkeypatch.setattr("sys.argv", args)
    assert check_g1_signoff.main() == (0 if allow_missing else 1)
    result = capsys.readouterr()
    assert json.loads(result.out)["pending"]
    assert "G1 pending" in plain_text(result.err)
    assert ("::notice::" in result.err) == allow_missing


def test_json_loader_rejects_duplicate_keys() -> None:
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        report_schema.load_json(b'{"nested":{"status":"ok","status":"fail"}}')


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("home path", "/home/example-user/source"),
        ("drive path", "D:\\ephemeral\\private"),
        ("UNC path", r"\\machine\share"),
        ("username", "username=example-user"),
        ("hostname", "hostname=example-machine"),
        ("hostname", "details included build.worker.museum."),
        ("email", "example-user@example.invalid"),
        ("account ID", "123456789012"),
        ("IP address", "192.0.2.10"),
        ("credential", "token=synthetic-value"),
    ],
)
def test_private_text_scan_names_the_file_and_kind(kind: str, value: str) -> None:
    with pytest.raises(GateError) as error:
        check_g1_signoff.scan_text("dependency.diff", value.encode())
    assert (
        str(error.value) == f"dependency.diff: Evidence contains private data ({kind})"
    )


def test_private_scan_accepts_realistic_pip_tail_and_image() -> None:
    check_g1_signoff.scan_text(
        "report.json",
        b"ERROR: Could not find a version that satisfies the requirement sample.lib==3.11.0 "
        b"(from versions: 3.10.0, 3.11.0)\n"
        b"ERROR: No matching distribution found for sample.lib==3.11.0\n"
        b"app.py requirements.txt python@sha256:" + b"a" * 64,
    )


@pytest.mark.parametrize(
    ("replacement", "message"),
    [
        (b"sample-widget==2.1\nother-widget==3.1\n", "single allowed pin change"),
        (
            b"sample-widget==2.1\nother-widget==3.0\nthird-widget==4.0\n",
            "single allowed pin change",
        ),
        (b"renamed-widget==2.1\nother-widget==3.0\n", "only the pinned version"),
        (b"sample-widget==2.0\nother-widget==3.0", "only the pinned version"),
        (b"sample-widget>=2.1\nother-widget==3.0\n", "only the pinned version"),
    ],
    ids=["two-changes", "line-count", "package", "same-version", "syntax"],
)
def test_zip_permits_only_one_version_change(
    copied_checkout: Path, replacement: bytes, message: str
) -> None:
    root = copied_checkout
    sources = check_g1_signoff.case_specs(root)
    path, spec = next(
        (path, spec) for path, spec in sources.items() if spec.outcome_class == "repair"
    )
    project = path.parent / "project"
    (project / MANIFEST).write_bytes(b"sample-widget==2.0\nother-widget==3.0\n")
    spec = spec.model_copy(
        update={
            "pins": spec.pins.model_copy(
                update={"source_tree_sha256": digest_tree(project)}
            )
        }
    )
    directory = root / "receipts" / spec.id
    report = JobReport.model_validate_json((directory / "report.json").read_bytes())
    archive = BytesIO()
    with ZipFile(directory / ARCHIVE) as source, ZipFile(archive, "w") as altered:
        for member in source.infolist():
            altered.writestr(
                member,
                replacement if member.filename == MANIFEST else source.read(member),
            )
    with pytest.raises(GateError, match=message):
        check_g1_signoff.check_zip(project, spec, report, archive.getvalue(), b"")
