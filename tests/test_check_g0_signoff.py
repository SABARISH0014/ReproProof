import json
import shutil
from pathlib import Path

import pytest

from scripts import check_g0_signoff as gate


@pytest.fixture
def signoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(gate, "REQUIRED_EVIDENCE", ("evidence/probe.json",))
    evidence = tmp_path / "docs/evidence"
    evidence.mkdir(parents=True)
    (evidence / "probe.json").write_text("{}", encoding="utf-8")
    document = tmp_path / gate.SIGNOFF
    document.write_text(
        "| Spike | Status | Result | Evidence |\n"
        + "".join(
            f"| S{index} | passed | Verified | [Probe](evidence/probe.json) |\n"
            for index in range(1, 9)
        )
        + "The service endpoint is api.trycloudflare.com.\n",
        encoding="utf-8",
    )
    return document


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        ("TODO", "placeholder"),
        ("tbd", "placeholder"),
        ("fill in", "placeholder"),
        ("<!-- -->", "placeholder"),
        ("Account: " + "123456" * 2 + ".", "account ID"),
        ("https://fixture.trycloudflare.com/health", "tunnel hostname"),
        ("Authorization: Bearer synthetic-token", "bearer token"),
        ("Key: " + "AIza" + "a" * 35, "API key"),
        ("Key: " + "gsk_" + "a" * 25, "API key"),
        ("Key: " + "sk-or-v1-" + "a" * 40, "API key"),
        ("http://192.0.2.1:8080", "IP address"),
        ("http://[2001:db8::1]:8080", "IP address"),
        ("See docs/evidence/absent.json.", "evidence path"),
        ("[Outside](evidence/../g0-signoff.md)", "evidence path"),
        ("| S1 | passed | Duplicate |", "Duplicate"),
    ],
)
def test_reports_failure_without_echoing_input(
    signoff: Path, line: str, problem: str
) -> None:
    signoff.write_text(signoff.read_text(encoding="utf-8") + line, encoding="utf-8")
    report = gate.check_repository(signoff.parents[1])
    assert not report["passed"]
    assert len(report["errors"]) == 1
    assert problem in report["errors"][0]
    assert line not in report["errors"][0]


def test_cli_reports_all_failures(
    signoff: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = signoff.read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace("passed", "")
    lines[2] = lines[2].replace("passed", "done")
    del lines[3]
    lines.extend(["TBD", "See docs/evidence/missing.json"])
    signoff.write_text("\n".join(lines), encoding="utf-8")
    monkeypatch.setattr(gate, "ROOT", signoff.parents[1])
    assert gate.main() == 1
    output = capsys.readouterr()
    errors = json.loads(output.out)["errors"]
    assert len(errors) == 5
    for expected in (
        "S1 requires",
        "S2 requires",
        "Missing S3",
        "placeholder",
        "evidence path",
    ):
        assert any(expected in error for error in errors)
        assert expected in output.err
    assert "Spike" in output.err


def test_reports_unlinked_required_evidence(signoff: Path) -> None:
    signoff.write_text(
        signoff.read_text(encoding="utf-8").replace("evidence/probe.json", "#probe"),
        encoding="utf-8",
    )
    report = gate.check_repository(signoff.parents[1])
    assert report["errors"] == ["Required evidence is not linked: evidence/probe.json"]


def test_reports_missing_required_evidence_file(signoff: Path) -> None:
    (signoff.parent / "evidence/probe.json").unlink()
    report = gate.check_repository(signoff.parents[1])
    assert len(report["errors"]) == 1
    assert "evidence path is missing" in report["errors"][0]


def test_required_evidence_covers_s4_rust_and_tracks_the_case_inventory() -> None:
    cases = {path.name for path in (gate.ROOT / "benchmarks/cases").iterdir()}
    assert len(cases) == 16
    verified = {name.split("_verify_", 1)[1] for name in gate.VERIFIED_CASES}
    assert cases == verified
    assert len(gate.VERIFIED_CASES) == 16
    for name in (
        "s4_summary.json",
        "s4_rust_amd64.json",
        "s4_rust_amd64_native.json",
        "s4_rust_amd64_qemu.txt",
        "s4_rust_arm64.json",
        "s5_gaps_arm64_python.json",
    ):
        assert f"evidence/{name}" in gate.REQUIRED_EVIDENCE
    for reference in gate.REQUIRED_EVIDENCE:
        assert (gate.ROOT / "docs" / reference).is_file(), reference


NATIVE = "evidence/s4_rust_amd64_native.json"


@pytest.fixture
def real_copy(tmp_path: Path) -> Path:
    shutil.copytree(gate.ROOT / "docs/evidence", tmp_path / "docs/evidence")
    shutil.copyfile(gate.ROOT / gate.SIGNOFF, tmp_path / gate.SIGNOFF)
    for name in gate.VERIFIED_CASES:
        relative = Path("benchmarks/cases") / name.split("_verify_", 1)[1] / "case.json"
        target = tmp_path / relative
        target.parent.mkdir(parents=True)
        shutil.copyfile(gate.ROOT / relative, target)
    assert gate.check_repository(tmp_path)["passed"]
    return tmp_path


@pytest.mark.parametrize("package", ["psutil", "ormsgpack"])
@pytest.mark.parametrize("change", ["missing", "runner_image"])
def test_arm64_verification_records_are_required(
    real_copy: Path, package: str, change: str
) -> None:
    name = f"s5b_verify_py-{package}-arm64-repair"
    path = real_copy / "docs/evidence" / f"{name}.json"
    if change == "missing":
        path.unlink()
        assert not gate.check_repository(real_copy)["passed"]
    else:
        record = json.loads(path.read_text(encoding="utf-8-sig"))
        record["runner_image"] = "python:3.12.16-slim@sha256:" + "a" * 64
        path.write_text(json.dumps(record), encoding="utf-8")
        assert gate.check_repository(real_copy)["errors"] == [
            f"{name}: runner image does not match the case pin"
        ]


def test_verification_records_load_with_and_without_bom() -> None:
    for name, bom in (
        ("s5b_verify_py-orjson-ppc64le-repair", True),
        ("s5b_verify_py-psutil-arm64-repair", False),
    ):
        path = gate.ROOT / "docs/evidence" / f"{name}.json"
        assert path.read_bytes().startswith(b"\xef\xbb\xbf") == bom
        gate.check_verification(gate.ROOT, name)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("case_id", "other-case", "case ID"),
        ("outcome_class", "compatible", "outcome class"),
        ("result", "failed", "result"),
        ("label", "baseline-2", "invalid label"),
        ("exit_code", 0, "exit code"),
        ("failure_class", None, "failure class"),
        ("cleanup_confirmed", False, "cleanup status"),
    ],
)
def test_verification_rejects_tampered_records(
    real_copy: Path, field: str, value: object, reason: str
) -> None:
    name = "s5b_verify_py-ormsgpack-arm64-repair"
    path = real_copy / "docs/evidence" / f"{name}.json"
    record = json.loads(path.read_text(encoding="utf-8-sig"))
    if field in record:
        record[field] = value
    else:
        record["runs"][0][field] = value
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match=reason):
        gate.check_verification(real_copy, name)


def test_real_signoff_reports_unlinked_native_rust_evidence(real_copy: Path) -> None:
    page = real_copy / gate.SIGNOFF
    text = page.read_text(encoding="utf-8")
    assert NATIVE in text
    page.write_text(text.replace(NATIVE, "#native"), encoding="utf-8")
    report = gate.check_repository(real_copy)
    assert report["errors"] == [f"Required evidence is not linked: {NATIVE}"]


def test_real_signoff_reports_missing_native_rust_evidence(real_copy: Path) -> None:
    (real_copy / "docs" / NATIVE).unlink()
    report = gate.check_repository(real_copy)
    assert report["errors"]
    assert all("evidence path is missing" in error for error in report["errors"])


def test_real_signoff_passes(capsys: pytest.CaptureFixture[str]) -> None:
    result = gate.main()
    output = capsys.readouterr()
    assert result == 0, output.err
    report = json.loads(output.out)
    assert report["passed"] and report["errors"] == []
    assert report["statuses"] == {
        "S1": "passed",
        "S2": "passed",
        "S3": "passed",
        "S4": "passed",
        "S5": "passed",
        "S6": "passed",
        "S7": "partly",
        "S8": "passed",
    }
    assert report["evidence_paths_checked"] >= len(gate.REQUIRED_EVIDENCE)
