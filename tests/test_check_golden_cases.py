import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from scripts import check_golden_cases as gate
from scripts.verify_case import snapshot, tree_hash

DIGEST = "a" * 64


def write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def make_tree(
    root: Path,
    *,
    omitted: set[tuple[str, str]] | None = None,
    only_arm64: bool = False,
) -> None:
    cases = root / "benchmarks/cases"
    manifest = {}
    for schema_name, ecosystem in gate.ECOSYSTEMS.items():
        outcomes = (
            (*gate.REQUIRED, "unrepairable") if ecosystem == "py" else gate.REQUIRED
        )
        for outcome in outcomes:
            if omitted and (ecosystem, outcome) in omitted:
                continue
            name = f"{ecosystem}-synthetic-{outcome}"
            folder = cases / name
            project = folder / "project"
            project.mkdir(parents=True)
            (project / "app.txt").write_bytes(b"synthetic\n")
            oracle = folder / "oracle.sh"
            oracle.write_bytes(b"exit 0\n")
            cpu = "ppc64le" if ecosystem == "py" and not only_arm64 else "arm64"
            negative = f"{name}-negative.patch" if outcome == "repair" else None
            write_json(
                folder / "case.json",
                {
                    "id": name,
                    "ecosystem": schema_name,
                    "outcome_class": outcome,
                    "target": {
                        "os": "linux",
                        "cpu": cpu,
                        "runtime": "test",
                        "label": f"linux/{cpu}",
                        "image": "fixture:test",
                    },
                    "failure_description": "synthetic",
                    "expected_failure_class": None
                    if outcome == "compatible"
                    else "TestFailure",
                    "allowed_edits": [],
                    "executable_files": [],
                    "oracle": {
                        "files": ["oracle.sh"],
                        "command": ["/bin/sh", "{oracle}/oracle.sh"],
                        "expected_exit_status": 0,
                    },
                    "pins": {
                        "source_tree_sha256": tree_hash(snapshot(project), []),
                        "oracle_sha256": {
                            "oracle.sh": hashlib.sha256(oracle.read_bytes()).hexdigest()
                        },
                        "dependency_artifacts": [],
                        "runner_image_digest": f"sha256:{DIGEST}",
                    },
                    "synthetic": True,
                    "notes": "",
                    "negative_patch": negative,
                },
            )
            if negative:
                manifest[name] = {f"{name}.patch": DIGEST, negative: DIGEST}
    write_json(root / "benchmarks/fixes-manifest.json", manifest)


@pytest.fixture
def synthetic(tmp_path: Path) -> Path:
    make_tree(tmp_path)
    return tmp_path


def test_valid_tree_and_cli_reports(
    synthetic: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(gate, "ROOT", synthetic)
    assert gate.main(["--host-arch", "ppc64le"]) == 0
    streams = capsys.readouterr()
    report = json.loads(streams.out)
    assert report["passed"] and report["cases_checked"] == 13
    assert report["cpu_architectures"] == ["arm64", "ppc64le"]
    assert "Ecosystem" in streams.err
    assert all(
        row["execution"]
        == ("native" if row["platform"] == "linux/ppc64le" else "emulated")
        for row in report["coverage"]
    )
    output = synthetic / "gate.json"
    assert gate.main(["--output", str(output)]) == 0
    assert capsys.readouterr().out == ""
    assert json.loads(output.read_bytes())["host_arch"] == "arm64"


def test_reports_all_case_and_manifest_problems(
    synthetic: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cases = synthetic / "benchmarks/cases"
    repair = cases / "cpp-synthetic-repair"
    compatible = cases / "cpp-synthetic-compatible"
    bad = cases / "go-synthetic-compatible"
    (bad / "case.json").write_text("{}", encoding="utf-8")
    (repair / "project/app.txt").write_bytes(b"changed\n")
    (repair / "oracle.sh").write_bytes(b"changed\n")
    (repair / "extra.txt").touch()
    (compatible / "oracle.sh").unlink()
    data: dict[str, Any] = json.loads((repair / "case.json").read_bytes())
    data["id"] = "cpp-renamed-repair"
    data["pins"]["dependency_artifacts"] = [
        {"filename": "fixture.whl", "sha256": DIGEST}
    ]
    data["target"]["label"] = "linux/amd64"
    write_json(repair / "case.json", data)
    data = json.loads((compatible / "case.json").read_bytes())
    data["negative_patch"] = "unexpected.patch"
    write_json(compatible / "case.json", data)
    unrepairable = cases / "py-synthetic-unrepairable"
    data = json.loads((unrepairable / "case.json").read_bytes())
    data["negative_patch"] = "unexpected.patch"
    write_json(unrepairable / "case.json", data)
    manifest = synthetic / "benchmarks/fixes-manifest.json"
    entries = json.loads(manifest.read_bytes())
    del entries["go-synthetic-repair"]
    entries[repair.name] = {"bad.patch": "invalid"}
    entries[compatible.name] = {}
    entries[unrepairable.name] = {}
    entries["obsolete"] = {}
    write_json(manifest, entries)
    monkeypatch.setattr(gate, "ROOT", synthetic)
    assert gate.main([]) == 1
    errors = "\n".join(json.loads(capsys.readouterr().out)["errors"])
    for expected in (
        "invalid case.json",
        "case id does not match folder",
        "source-tree hash mismatch",
        "oracle oracle.sh hash mismatch",
        "oracle oracle.sh is missing",
        "undeclared case entry extra.txt",
        "pinned image does not resolve",
        "dependency_artifacts must be empty",
        "negative_patch must be null for compatible",
        "negative_patch must be null for unrepairable",
        "missing fixes-manifest.json entry",
        "patch names in fixes-manifest.json",
        "invalid SHA-256 for manifest patch",
        "cpp-synthetic-compatible: unexpected fixes-manifest.json entry",
        "py-synthetic-unrepairable: unexpected fixes-manifest.json entry",
        "obsolete: unexpected fixes-manifest.json entry",
    ):
        assert expected in errors


def test_private_material_scan_does_not_read_patch_contents(
    synthetic: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_bytes = Path.read_bytes

    def guarded_read(path: Path) -> bytes:
        assert path.suffix.lower() != ".patch"
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", guarded_read)
    for name in ("benchmarks", "scripts", "tests", "docs"):
        folder = synthetic / name
        folder.mkdir(exist_ok=True)
        (folder / "forbidden.PATCH").write_bytes(b"unread patch contents")
        drive = "Q:"
        (folder / "reference.txt").write_text(
            f"{drive}\\reproproof-golden", encoding="utf-8"
        )
    project = synthetic / "benchmarks/cases/cpp-synthetic-repair/project"
    (project / "private.patch").touch()
    private = synthetic / "docs" / ("reproproof-" + "staging")
    private.mkdir()
    errors = "\n".join(gate.check_repository(synthetic)["errors"])
    assert "project tree contains a restricted file or directory" in errors
    assert "private patch directory name" in errors
    for name in ("benchmarks", "scripts", "tests", "docs"):
        assert f"{name}/forbidden.PATCH: patch files must be kept outside" in errors
        assert f"{name}/reference.txt: contains a private patch-folder path" in errors


@pytest.mark.parametrize(
    ("omitted", "only_arm64", "message"),
    [
        (
            {("cargo", "repair"), ("cargo", "compatible")},
            False,
            "Coverage missing cargo repair",
        ),
        ({("cpp", "compatible")}, False, "Coverage missing cpp compatible"),
        (set(), True, "Coverage requires at least two distinct CPU architectures"),
    ],
)
def test_missing_coverage(
    tmp_path: Path,
    omitted: set[tuple[str, str]],
    only_arm64: bool,
    message: str,
) -> None:
    make_tree(tmp_path, omitted=omitted, only_arm64=only_arm64)
    report = gate.check_repository(tmp_path)
    assert not report["passed"] and message in report["errors"]


def test_reports_relabelled_arm64_repair(tmp_path: Path) -> None:
    case_id = "py-psutil-arm64-repair"
    folder = tmp_path / case_id
    shutil.copytree(gate.ROOT / "benchmarks/cases" / case_id, folder)
    path = folder / "case.json"
    metadata = json.loads(path.read_bytes())
    assert metadata["target"]["cpu"] == "arm64"
    metadata["target"]["label"] = "linux/ppc64le"
    write_json(path, metadata)

    errors: list[str] = []
    gate.check_case(folder, set(), errors)
    assert errors == [
        f"{case_id}: pinned image does not resolve (target label does not match OS/CPU)"
    ]


def test_real_repository_passes_gate(capsys: pytest.CaptureFixture[str]) -> None:
    status = gate.main([])
    output = capsys.readouterr()
    assert status == 0, output.err
    report = json.loads(output.out)
    assert report["passed"] and report["errors"] == []
    assert report["cases_checked"] == 16
    python_repairs = {
        (row["platform"], row["execution"]): row["cases"]
        for row in report["coverage"]
        if row["ecosystem"] == "py" and row["outcome_class"] == "repair"
    }
    assert python_repairs == {
        ("linux/arm64", "native"): 2,
        ("linux/ppc64le", "emulated"): 1,
    }
