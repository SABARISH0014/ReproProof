import ensurepip
import hashlib
import json
import re
import runpy
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import replace
from functools import lru_cache, partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import Mock

import pytest
from packaging.requirements import Requirement

from reproproof import python_candidates
from reproproof.adapters.python import PythonAdapter
from reproproof.cases import CaseSpec
from reproproof.environment import CommandResult
from reproproof.targets import resolve_python_target
from scripts import measure_harder_cases as measuring
from scripts import verify_case as verifier
from scripts import verify_harder_cases as verify_all

ROOT = Path(__file__).resolve().parents[1]
CASES = [
    # The groups are private, so every case gets the same one here.
    measuring.Case(**entry, group="B", reserve=False)
    for entry in json.loads((measuring.CASES / "candidates.json").read_bytes())["cases"]
]
DIGEST = "sha256:" + "a" * 64
PACKAGE = "sample-package"


# The projects


def load_cases(folder: Path) -> list[measuring.Case]:
    return measuring.load_cases(folder / "plan.json", folder)


def measure(results: Path, executor: Any, fetch: Any, folder: Path, *more: Any) -> None:
    measuring.measure(results, folder / "plan.json", executor, fetch, folder, *more)


def test_the_files_name_all_cases_and_no_group_or_version() -> None:
    folders = {path.name for path in measuring.CASES.iterdir() if path.is_dir()}
    assert folders == {case.id for case in CASES}
    assert len(folders) == sum(measuring.WANTED.values())
    listed = json.loads((measuring.CASES / "candidates.json").read_bytes())["cases"]
    assert [entry["id"] for entry in listed] == sorted(folders)
    for entry in listed:
        assert set(entry) == {
            "id",
            "package",
            "pin",
            "source_tree_sha256",
            "oracle_sha256",
        }


def test_no_file_changed_after_the_freeze() -> None:
    frozen = json.loads((measuring.CASES / "freeze.json").read_bytes())
    assert frozen["files"] == {
        path.relative_to(measuring.CASES).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in measuring.CASES.rglob("*")
        if path.is_file()
        and path.name != "freeze.json"
        and "__pycache__" not in path.parts
    }


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_every_case_file_matches_its_project_and_its_fixes(
    case: measuring.Case,
) -> None:
    text = (measuring.CASES / case.id / "case.json").read_text(encoding="utf-8")
    spec = CaseSpec.model_validate_json(text)
    assert spec.id == case.id
    assert spec.pins.source_tree_sha256 == case.source_tree_sha256
    assert spec.pins.oracle_sha256 == case.oracle_sha256
    assert set(spec.oracle.files) == {"oracle.py", "check.json"}
    image = resolve_python_target(measuring.PLATFORM)[1]
    assert spec.pins.runner_image_digest == image.partition("@")[2]
    assert spec.allowed_edits == ["requirements.txt"]
    manifest = json.loads((measuring.CASES / "fixes-manifest.json").read_bytes())
    assert set(manifest) == {case.id for case in CASES}
    expected = {f"{case.id}-wrong.patch"}
    if spec.outcome_class == "repair":
        expected.add(f"{case.id}.patch")
    else:
        assert spec.outcome_class == "unrepairable"
    assert set(manifest[case.id]) == expected
    assert spec.negative_patch in expected
    assert all(
        re.fullmatch("[0-9a-f]{64}", value) for value in manifest[case.id].values()
    )
    # Only the pin and the Python version may appear, and no group.
    prose = f"{spec.failure_description} {spec.notes}"
    prose = re.sub(r"https://\S+", "", prose)
    prose = prose.replace(case.pin, "").replace("3.12", "")
    assert not re.search(r"\d+\.\d+|[Gg]roup|nearest", prose)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_every_project_is_unchanged_and_gives_no_hint(case: measuring.Case) -> None:
    measuring.check_files(case)
    folder = measuring.CASES / case.id
    project = folder / "project"
    assert (project / "requirements.txt").read_bytes() == (
        f"{case.package}=={case.pin}\npytest==9.2.0\n".encode()
    )
    names = {path.name for path in project.iterdir()}
    assert names - {"model.onnx"} == {
        "app.py",
        "test_app.py",
        "pytest.ini",
        "requirements.txt",
    }
    assert {path.name for path in folder.iterdir()} == {
        "project",
        "case.json",
        "oracle.py",
        "check.json",
    }
    for name in ("app.py", "test_app.py", "pytest.ini"):
        text = (project / name).read_text("utf-8")
        assert "#" not in text and "version" not in text.casefold()
        assert not re.search(r"(?<![\d.])\d+\.\d+\.\d+(?![\d.])", text)
    # Different inputs, so that a repair cannot pass by fitting the visible test.
    given = json.loads((folder / "check.json").read_text("utf-8"))["input"]
    assert json.dumps(given)[1:-1] not in (project / "test_app.py").read_text("utf-8")


def test_the_visible_test_runs_in_every_project() -> None:
    target, _ = resolve_python_target(measuring.PLATFORM)
    for case in CASES:
        plan = PythonAdapter().commands(measuring.CASES / case.id / "project", target)
        assert plan.test == (("python", "-m", "pytest"),)
        assert plan.install == (
            ("python", "-m", "pip", "install", "-r", "requirements.txt"),
        )


NO_X = "ERROR: No matching distribution found for x==1"


@pytest.mark.parametrize(
    ("answers", "status", "line"),
    [
        ([(0, ""), (0, ""), (0, "EXPECTED")], 0, ""),
        ([(0, ""), (0, ""), (0, "7")], 1, ""),
        ([(0, ""), (0, ""), (0, "no json")], 1, ""),
        ([(0, ""), (0, ""), (1, "EXPECTED")], 1, ""),
        ([(1, "")], 75, "INFRASTRUCTURE_ERROR"),
        (
            [(0, ""), (1, NO_X), (1, NO_X)],
            1,
            "REPROPROOF_FAILURE_CLASS=NoMatchingDistribution",
        ),
        ([(0, ""), (1, "another error"), (1, "another error")], 1, ""),
        ([(0, ""), (1, NO_X), (0, "")], 75, "INFRASTRUCTURE_ERROR"),
        ([(0, ""), (1, "another error"), (0, "")], 75, "INFRASTRUCTURE_ERROR"),
        ([(0, ""), (1, NO_X), (1, NO_X.replace("x", "y"))], 75, "INFRASTRUCTURE_ERROR"),
    ],
)
def test_the_oracle_judges_the_program(
    answers: list[tuple[int, str]],
    status: int,
    line: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = measuring.CASES / CASES[0].id
    expected = json.dumps(
        json.loads((folder / "check.json").read_text("utf-8"))["expected"]
    )
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess(
                [], code, "" if code else text.replace("EXPECTED", expected), text
            )
            for code, text in answers
        ]
    )
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.chdir(folder / "project")
    assert runpy.run_path(str(folder / "oracle.py"))["main"]() == status
    assert capsys.readouterr().out.strip() == line
    assert run.call_count == len(answers)


def test_all_oracles_are_the_same_program() -> None:
    assert len({case.oracle_sha256["oracle.py"] for case in CASES}) == 1
    oracle = runpy.run_path(str(measuring.CASES / CASES[0].id / "oracle.py"))
    assert oracle["INDEX_TROUBLE"].pattern == measuring.NETWORK.pattern


# The verifier


WRONG_FIX = b"""\
nonce 00

--- a/requirements.txt
+++ b/requirements.txt
@@ -1 +1 @@
-sample-package==1.0
+sample-package==0.9
"""


def harder_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: list[str], folder: str
) -> tuple[Path, Mock]:
    root = tmp_path / "repo"
    case = root / "benchmarks" / folder / "sample-case"
    (case / "project").mkdir(parents=True)
    (case / "project" / "requirements.txt").write_bytes(b"sample-package==1.0\n")
    (case / "oracle.py").write_bytes(b"independent")
    spec = CaseSpec.model_validate(
        {
            "id": "sample-case",
            "ecosystem": "python",
            "outcome_class": "unrepairable",
            "target": {
                "os": "linux",
                "cpu": "arm64",
                "runtime": "3.12.16",
                "label": "linux/arm64",
                "image": "python:3.12.16-slim",
            },
            "failure_description": "made up",
            "expected_failure_class": "NoWheel",
            "allowed_edits": allowed,
            "executable_files": [],
            "oracle": {
                "files": ["oracle.py"],
                "command": ["python", "{oracle}/oracle.py"],
                "expected_exit_status": 0,
            },
            "pins": {
                "source_tree_sha256": verifier.tree_hash(
                    verifier.snapshot(case / "project"), []
                ),
                "oracle_sha256": {
                    "oracle.py": hashlib.sha256(b"independent").hexdigest()
                },
                "dependency_artifacts": [],
                "runner_image_digest": DIGEST,
            },
            "synthetic": True,
            "notes": "",
            "negative_patch": "wrong.patch",
        }
    )
    (case / "case.json").write_text(spec.model_dump_json(), encoding="utf-8")
    run = Mock(return_value=verifier.Observation(1, "NoWheel"))
    monkeypatch.setattr(verifier, "ROOT", root)
    kind = "run_docker" if folder == "cases" else "run_in_product_container"
    monkeypatch.setattr(verifier, "run_docker", Mock(side_effect=AssertionError))
    monkeypatch.setattr(verifier, kind, run)
    monkeypatch.setattr(verifier.shutil, "which", Mock(return_value="docker"))
    fixes = tmp_path / "fixes"
    fixes.mkdir()
    (fixes / "wrong.patch").write_bytes(WRONG_FIX)
    names = {"wrong.patch": hashlib.sha256(WRONG_FIX).hexdigest()}
    (root / "benchmarks" / folder / "fixes-manifest.json").write_text(
        json.dumps({"sample-case": names}), encoding="utf-8"
    )
    getenv = verifier.os.getenv
    monkeypatch.setattr(
        verifier.os,
        "getenv",
        lambda name, default=None: (
            str(fixes) if name.startswith("REPROPROOF_") else getenv(name, default)
        ),
    )
    # Only a pull is made up, so that git really applies the patch.
    real = subprocess.run

    def command(argv: Any, **options: Any) -> Any:
        return Mock() if "pull" in argv else real(argv, **options)

    monkeypatch.setattr(verifier.subprocess, "run", Mock(side_effect=command))
    return root, run


def run_verifier(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *args: str
) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["verify_case.py", "sample-case", *args])
    code = verifier.main()
    return code, json.loads(capsys.readouterr().out)["result"]


@pytest.mark.parametrize(
    ("folder", "allowed", "expected"),
    [
        ("harder-cases", ["requirements.txt"], "passed"),
        ("harder-cases", [], "DisallowedEdit"),
        ("harder-cases", ["app.py"], "DisallowedEdit"),
        ("harder-cases", ["requirements.txt", "app.py"], "DisallowedEdit"),
        ("cases", ["requirements.txt"], "DisallowedEdit"),
        ("cases", [], "passed"),
    ],
)
def test_only_harder_cases_without_a_repair_may_list_the_requirements(
    folder: str,
    allowed: list[str],
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, run = harder_repository(tmp_path, monkeypatch, allowed, folder)
    private = tmp_path / "private"
    args = ["--results-dir", str(private)] if folder == "harder-cases" else []
    code, result = run_verifier(monkeypatch, capsys, *args)
    assert (code, result) == (int(expected != "passed"), expected)
    # A harder case without a repair also runs its wrong fix.
    runs = 3 if folder == "harder-cases" else 2
    assert run.call_count == (runs if expected == "passed" else 0)
    # Nothing is pulled for a harder case.
    pull = verifier.subprocess.run
    assert isinstance(pull, Mock)
    pulled = any("pull" in call.args[0] for call in pull.call_args_list)
    assert pulled is (folder == "cases" and expected == "passed")
    evidence = root / "docs" / "evidence" / "s5_sample-case.json"
    assert evidence.exists() is (folder == "cases")
    assert (private / "s5_sample-case.json").exists() is (folder == "harder-cases")


@pytest.mark.parametrize("place", [None, "relative", "inside", "around"])
def test_results_of_harder_cases_stay_outside_the_repository(
    place: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, run = harder_repository(tmp_path, monkeypatch, [], "harder-cases")
    folder = {
        "relative": "results",
        "inside": str(root / "docs"),
        "around": str(tmp_path / "other" / ".." / "repo" / "docs"),
    }.get(place or "")
    args = ["--results-dir", folder] if folder else []
    assert run_verifier(monkeypatch, capsys, *args) == (1, "UnsafeResultFolder")
    run.assert_not_called()


def test_the_wrong_fix_of_a_case_without_a_repair_must_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    allowed = ["requirements.txt"]
    _, run = harder_repository(tmp_path, monkeypatch, allowed, "harder-cases")
    seen: list[bytes] = []

    def answer(docker: str, spec: CaseSpec, project: Path, *more: Any) -> Any:
        seen.append((project / "requirements.txt").read_bytes())
        works = b"0.9" in seen[-1]
        return verifier.Observation(int(not works), None if works else "NoWheel")

    run.side_effect = answer
    private = tmp_path / "private"
    result = run_verifier(monkeypatch, capsys, "--results-dir", str(private))
    assert result == (1, "NegativeControlMismatch")
    assert seen == [b"sample-package==1.0\n"] * 2 + [b"sample-package==0.9\n"]
    report = json.loads((private / "s5_sample-case.json").read_bytes())
    assert report["repaired"] == [] and report["negative"]["exit_status"] == 0


@pytest.mark.parametrize(
    ("change", "expected"),
    [("content", "PatchHashMismatch"), ("missing", "MissingPatch")],
)
def test_a_case_without_a_repair_needs_its_own_wrong_fix(
    change: str,
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    allowed = ["requirements.txt"]
    _, run = harder_repository(tmp_path, monkeypatch, allowed, "harder-cases")
    patch = tmp_path / "fixes" / "wrong.patch"
    if change == "content":
        patch.write_bytes(WRONG_FIX + b"\n")
    else:
        patch.unlink()
    result = run_verifier(monkeypatch, capsys, "--results-dir", str(tmp_path / "x"))
    assert result == (1, expected)
    run.assert_not_called()


def test_all_cases_are_verified_even_after_a_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    names = [case.id for case in CASES]
    answers = ["passed", "BaselineMismatch", *["passed"] * 8]
    verify = Mock(side_effect=answers)
    argv = ["--some-option", "x"]
    assert verify_all.main(argv, verify) == 1
    assert [call.args for call in verify.call_args_list] == [
        (name, argv) for name in names
    ]
    table = capsys.readouterr().out.split("\n\n")[1].splitlines()
    assert [line.split()[0] for line in table] == names
    assert [line.split()[-1] for line in table] == answers
    assert verify_all.main(argv, Mock(return_value="passed")) == 0
    assert "10 of 10 cases passed" in capsys.readouterr().out
    # A stop shows what is done and is not a success.
    assert verify_all.main(argv, Mock(side_effect=["passed", KeyboardInterrupt])) == 1
    assert "1 of 10 cases passed" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("code", "output", "expected"),
    [
        (0, '{"result": "passed"}', "passed"),
        (1, '{"result": "OracleMismatch"}', "OracleMismatch"),
        (1, '{"result": "passed"}', "NoAnswer"),
        (0, '{"result": "OracleMismatch"}', "NoAnswer"),
        (1, "Traceback", "NoAnswer"),
        (0, "[]", "NoAnswer"),
    ],
)
def test_only_a_clear_answer_of_the_verifier_counts(
    code: int, output: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Mock(return_value=Mock(returncode=code, stdout=output))
    monkeypatch.setattr(verify_all.subprocess, "run", run)
    assert verify_all.verify_one("some-case", ["--some-option", "x"]) == expected
    argv = run.call_args.args[0]
    assert argv[1:] == [
        str(ROOT / "scripts" / "verify_case.py"),
        "some-case",
        "--some-option",
        "x",
    ]


def link_folder(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_a_result_file_that_links_into_the_repository_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, run = harder_repository(tmp_path, monkeypatch, [], "harder-cases")
    private = tmp_path / "private"
    link_folder(private / "s5_sample-case.json", root / "benchmarks")
    result = run_verifier(monkeypatch, capsys, "--results-dir", str(private))
    assert result == (1, "UnsafeResultFolder")
    run.assert_not_called()


@pytest.mark.parametrize(
    ("step", "kill", "expected"),
    [
        (CommandResult(0), 0, (0, None, None)),
        (
            CommandResult(1, b"x\nREPROPROOF_FAILURE_CLASS=NoWheel\n"),
            0,
            (1, "NoWheel", None),
        ),
        (
            CommandResult(75, b"INFRASTRUCTURE_ERROR\n"),
            0,
            (75, None, "InfrastructureError"),
        ),
        (
            CommandResult(126, b"OCI runtime exec failed"),
            0,
            (None, None, "InfrastructureError"),
        ),
        (
            CommandResult(None, interruption="timeout"),
            0,
            (None, None, "InfrastructureError"),
        ),
        (CommandResult(0), 1, (0, None, "CleanupFailed")),
    ],
)
def test_harder_cases_are_verified_with_the_limits_of_the_product(
    step: CommandResult,
    kill: int,
    expected: tuple[int | None, str | None, str | None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = verifier.run_in_product_container
    root, _ = harder_repository(tmp_path, monkeypatch, [], "harder-cases")
    case = root / "benchmarks" / "harder-cases" / "sample-case"
    spec = CaseSpec.model_validate_json((case / "case.json").read_bytes())
    docker = FakeDocker({"1.0": {"oracle": step}}, oracle_folder=".verify-oracle")
    docker.kill = CommandResult(kill)
    monkeypatch.setattr(verifier, "step_subprocess_executor", docker)
    oracle = tmp_path / "oracle"
    oracle.mkdir()
    (oracle / "check.json").write_bytes(b"{}")
    seen = real("docker", spec, case / "project", oracle, verifier.pinned_image(spec))
    assert (seen.exit_status, seen.failure_class, seen.error_class) == expected
    start = next(call for call in docker.calls if call[1] == "run")
    assert {"--rm", "--pull=never", "--read-only", "--cap-drop=ALL", "2g"} <= set(start)
    assert "/tmp:rw,exec,nosuid,nodev,size=512m,mode=1777" in start
    assert f"python@{DIGEST}" in start


def test_an_existing_case_refuses_another_results_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, run = harder_repository(tmp_path, monkeypatch, [], "cases")
    result = run_verifier(monkeypatch, capsys, "--results-dir", str(tmp_path / "x"))
    assert result == (1, "UnsafeResultFolder")
    run.assert_not_called()


def test_an_existing_case_wins_over_a_harder_case_with_the_same_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _ = harder_repository(tmp_path, monkeypatch, ["requirements.txt"], "cases")
    benchmarks = root / "benchmarks"
    shutil.copytree(benchmarks / "cases", benchmarks / "harder-cases")
    assert run_verifier(monkeypatch, capsys) == (1, "DisallowedEdit")


@pytest.mark.parametrize("folder", ["cases", "harder-cases"])
def test_each_folder_has_its_own_list_of_fixes(
    folder: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _ = harder_repository(tmp_path, monkeypatch, [], folder)
    verify = Mock(return_value={"success": True, "error_class": None})
    monkeypatch.setattr(verifier, "verify", verify)
    args = ["--results-dir", str(tmp_path / "x")] if folder == "harder-cases" else []
    assert run_verifier(monkeypatch, capsys, *args) == (0, "passed")
    place = root / "benchmarks"
    place = place / folder if folder == "harder-cases" else place
    assert verify.call_args.args[3] == place / "fixes-manifest.json"


# The measuring script


def index_data(versions: Sequence[str], **changes: dict[str, Any]) -> bytes:
    files = [
        {
            "filename": f"sample_package-{version}-py3-none-any.whl",
            "hashes": {},
            "url": "https://example.invalid/file",
            **changes.get("v" + version.replace(".", "_"), {}),
        }
        for version in versions
    ]
    return json.dumps(
        {"meta": {"api-version": "1.0"}, "name": PACKAGE, "files": files}
    ).encode()


def test_nearest_versions_compare_major_then_minor_then_patch() -> None:
    data = index_data(["1.9", "2.0", "2.1.0", "2.1.4", "2.3.0", "3.0", "2.2.9"])
    assert measuring.nearest_versions(data, PACKAGE, "2.2.0") == [
        "2.2.9",
        "2.1.0",
        "2.3.0",
        "2.1.4",
        "2.0",
        "3.0",
        "1.9",
    ]


def test_nearest_versions_are_at_most_eight_and_leave_out_the_pin() -> None:
    data = index_data([f"1.{minor}" for minor in range(12)])
    assert measuring.nearest_versions(data, PACKAGE, "1.0") == [
        f"1.{minor}" for minor in range(1, 9)
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"yanked": True},
        {"requires-python": ">=3.13"},
        {"filename": "sample_package-1.1.tar.gz"},
        {"filename": "sample_package-1.1-cp311-cp311-manylinux_2_17_aarch64.whl"},
        {"filename": "sample_package-1.1-cp312-cp312-manylinux_2_17_x86_64.whl"},
        {"filename": "sample_package-1.1-cp312-cp312-manylinux_2_42_aarch64.whl"},
        {"filename": "sample_package-1.1-cp312-cp312-musllinux_1_2_aarch64.whl"},
        {"filename": "sample_package-1.1-cp312-cp312-win_arm64.whl"},
        {"filename": "sample_package-1.1rc1-py3-none-any.whl"},
    ],
)
def test_versions_without_a_usable_wheel_are_left_out(change: dict[str, Any]) -> None:
    data = index_data(["1.0", "1.1", "1.2"], v1_1=change)
    assert measuring.nearest_versions(data, PACKAGE, "1.0") == ["1.2"]


@pytest.mark.parametrize(
    "tag",
    [
        "cp312-cp312-manylinux_2_41_aarch64",
        "cp312-cp312-manylinux2014_aarch64",
        "cp39-abi3-manylinux_2_28_aarch64",
    ],
)
def test_wheels_for_the_target_are_usable(tag: str) -> None:
    data = index_data(["1.1"], v1_1={"filename": f"sample_package-1.1-{tag}.whl"})
    assert measuring.nearest_versions(data, PACKAGE, "1.0") == ["1.1"]


class FakeDocker:
    """Answer the Docker commands of the script from a table of step results."""

    def __init__(
        self,
        answers: dict[str, dict[str, CommandResult]],
        oracle_folder: str = measuring.ORACLE_DIR,
    ) -> None:
        self.answers = answers
        self.oracle_folder = oracle_folder
        self.version = ""
        self.workspace = Path()
        self.calls: list[tuple[str, ...]] = []
        self.timeouts: dict[str, float] = {}
        self.kill = CommandResult(0)
        self.start = CommandResult(0)
        self.oom = 0
        self.active = 0

    def runs(self) -> int:
        return sum(call[1] == "run" for call in self.calls)

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        call = tuple(argv)
        self.calls.append(call)
        if call[1] == "image":
            return CommandResult(0, b"arm64\n")
        if call[1] == "kill":
            self.active -= 1
            return self.kill
        if call[1] == "run":
            self.active += 1
            assert self.active == 1, "one container at a time"
            mount = next(arg for arg in call if arg.startswith("type=bind"))
            self.workspace = Path(
                mount.removeprefix("type=bind,source=").removesuffix(",target=/work")
            )
            text = (self.workspace / "requirements.txt").read_text("utf-8")
            self.version = text.splitlines()[0].partition("==")[2]
            return self.start
        command = call[3:]
        if measuring.PROBE in command:
            return CommandResult(0, json.dumps({"oom_kill": self.oom}).encode())
        if command[:4] == ("python", "-m", "pip", "list"):
            return CommandResult(0, b'[{"name": "numpy", "version": "9.9"}]')
        if "--dry-run" in command:
            answers = self.answers.get(self.version, {})
            return answers.get("check", answers["install"])
        if "install" in command:
            step = "install"
        else:
            step = "test" if command[:3] == ("python", "-m", "pytest") else "oracle"
        self.timeouts[step] = timeout
        if step == "oracle":
            assert (self.workspace / self.oracle_folder / "check.json").exists()
        else:
            assert not (self.workspace / self.oracle_folder).exists()
        return self.answers.get(self.version, {}).get(step, CommandResult(0))


MISSING = b"ERROR: No matching distribution found for sample-package==1.0"
NO_WHEEL = {"install": CommandResult(1, stderr=MISSING)}
TEST_FAILS = {"test": CommandResult(1)}


def index_of(folder: Path, *versions: str) -> measuring.Index:
    return measuring.Index(folder / "saved", Mock(return_value=index_data(versions)))


def no_index(folder: Path) -> measuring.Index:
    """The index lists no wheel, so a missing version is really missing."""
    return index_of(folder)


def sample_folder(tmp_path: Path, *extra: dict[str, Any]) -> Path:
    folder = tmp_path / "cases"
    entries, planned = [], []
    for changes in ({}, *extra):
        entry = {
            "id": "sample-case",
            "package": PACKAGE,
            "pin": "1.0",
            "group": "B",
            "reserve": False,
            **changes,
        }
        case = folder / entry["id"]
        (case / "project").mkdir(parents=True)
        (case / "project" / "requirements.txt").write_bytes(
            b"sample-package==1.0\npytest==9.2.0\n"
        )
        (case / "oracle.py").write_bytes(b"oracle")
        (case / "check.json").write_bytes(b"{}")
        entry["source_tree_sha256"] = measuring.tree_hash(
            measuring.snapshot(case / "project"), []
        )
        entry["oracle_sha256"] = {
            name: hashlib.sha256((case / name).read_bytes()).hexdigest()
            for name in ("oracle.py", "check.json")
        }
        planned.append({key: entry.pop(key) for key in ("group", "reserve")})
        planned[-1]["id"] = entry["id"]
        entries.append(entry)
    (folder / "plan.json").write_text(json.dumps({"cases": planned}), encoding="utf-8")
    (folder / "candidates.json").write_text(
        json.dumps({"written": "x", "cases": entries}), encoding="utf-8"
    )
    return folder


def summary(results: Path) -> dict[str, Any]:
    value: dict[str, Any] = json.loads((results / "summary.json").read_bytes())
    return value


def test_a_full_measuring_run(tmp_path: Path) -> None:
    folder, results = sample_folder(tmp_path), tmp_path / "results"
    docker = FakeDocker({"1.0": NO_WHEEL, "1.1": TEST_FAILS})
    fetch = Mock(return_value=index_data(["1.1", "1.2", "1.3"]))
    said: list[str] = []
    measure(results, docker, fetch, folder, said.append)

    (case,) = summary(results)["cases"]
    assert case["group"] == "B" and case["first_working_position"] == 2
    assert [item["outcomes"] for item in case["tried"]] == [
        ["test_failed"] * 2,
        ["works"] * 2,
        ["works"] * 2,
    ]
    assert docker.runs() == 8 and docker.active == 0
    # The searches get 120 seconds for a step, so the measuring does too.
    assert all(119 < seconds <= 120 for seconds in docker.timeouts.values())
    run = json.loads((results / "runs/sample-case/1.2/run-1.json").read_bytes())
    assert run["packages"] == [{"name": "numpy", "version": "9.9"}]
    failed = json.loads((results / "runs/sample-case/1.1/run-2.json").read_bytes())
    assert failed["packages"] == run["packages"]
    # The screen must not tell which version works.
    assert len(said) == 8
    assert not re.search(r"1\.[0-3]|works|fail|group", " ".join(said))


def test_every_container_has_the_limits_of_the_product(tmp_path: Path) -> None:
    folder = sample_folder(tmp_path)
    docker = FakeDocker({})
    measuring.measure_once(
        load_cases(folder)[0], "1.0", docker, no_index(tmp_path), folder
    )
    start = next(call for call in docker.calls if call[1] == "run")
    assert {"--rm", "--pull=never", "--read-only", "--cap-drop=ALL", "2g"} <= set(start)
    assert "/tmp:rw,exec,nosuid,nodev,size=512m,mode=1777" in start
    install = next(call for call in docker.calls if "install" in call)
    assert "--only-binary=:all:" in install
    assert not any(call[1] == "pull" for call in docker.calls)


def test_the_index_is_saved_before_the_first_container_and_used_again(
    tmp_path: Path,
) -> None:
    folder, results = sample_folder(tmp_path), tmp_path / "results"
    docker = FakeDocker({"1.0": NO_WHEEL})

    def fetch(package: str) -> bytes:
        assert docker.runs() == 0
        return index_data(["1.1"])

    measure(results, docker, fetch, folder, Mock(), Mock())
    record = json.loads((results / "index.json").read_bytes())
    assert record["packages"][PACKAGE]["saved_utc"].endswith("+00:00")
    assert record["packages"][PACKAGE]["sha256"] == (
        hashlib.sha256(index_data(["1.1"])).hexdigest()
    )
    never = Mock()
    measure(results, docker, never, folder, Mock(), Mock())
    never.assert_not_called()
    (results / "index" / "sample-package.json").write_bytes(index_data(["1.2"]))
    with pytest.raises(measuring.MeasuringStopped, match="saved index data"):
        measure(results, docker, never, folder, Mock(), Mock())


def test_a_stopped_run_continues_without_repeating(tmp_path: Path) -> None:
    folder, results = sample_folder(tmp_path), tmp_path / "results"
    docker = FakeDocker({"1.0": NO_WHEEL})
    fetch = Mock(return_value=index_data(["1.1", "1.2"]))
    docker.answers["1.2"] = {"install": CommandResult(None, interruption="interrupted")}
    with pytest.raises(measuring.MeasuringStopped):
        measure(results, docker, fetch, folder, Mock(), Mock())
    assert not (results / "summary.json").exists()
    assert docker.runs() == 4 + 1
    docker.answers["1.2"] = {}
    docker.calls.clear()
    measure(results, docker, fetch, folder, Mock(), Mock())
    assert docker.runs() == 2
    assert summary(results)["cases"][0]["group"] == "A"


def test_the_session_stops_after_its_time_limit(tmp_path: Path) -> None:
    folder = sample_folder(tmp_path)
    case = load_cases(folder)[0]
    docker = FakeDocker({"1.0": NO_WHEEL})
    times = iter([0.0, 1.0, measuring.SESSION_SECONDS])
    session = measuring.Session(
        tmp_path / "results",
        docker,
        no_index(tmp_path),
        folder,
        clock=lambda: next(times),
        say=Mock(),
    )
    with pytest.raises(measuring.MeasuringStopped, match="time limit"):
        session.version(case, "1.0")
    assert docker.runs() == 1
    assert (tmp_path / "results/runs/sample-case/1.0/run-1.json").exists()


@pytest.mark.parametrize(
    ("outcomes", "expected", "runs"),
    [
        (["works", "works"], "works", 2),
        (["works", "test_failed", "works"], "works", 3),
        (["works", "test_failed", "test_failed"], "test_failed", 3),
        (["works", "test_failed", "timeout"], "unstable", 3),
    ],
)
def test_a_third_run_decides_between_two_different_ones(
    outcomes: list[str],
    expected: str,
    runs: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    once = Mock(
        side_effect=[
            {
                "outcome": item,
                "seconds": 1.0,
                "installed": item != "install_failed",
                "names_the_pin": item == "install_failed",
            }
            for item in outcomes
        ]
    )
    monkeypatch.setattr(measuring, "measure_once", once)
    session = measuring.Session(
        tmp_path, FakeDocker({}), no_index(tmp_path), say=Mock()
    )
    result = session.version(CASES[0], "1.0")
    assert result is not None and result["outcome"] == expected
    assert once.call_count == runs


@pytest.mark.parametrize(
    ("step", "result", "oom", "expected"),
    [
        ("install", CommandResult(1, b"error"), 0, "install_failed"),
        ("test", CommandResult(1), 0, "test_failed"),
        ("oracle", CommandResult(1), 0, "oracle_failed"),
        ("test", CommandResult(None, interruption="timeout"), 0, "timeout"),
        ("test", CommandResult(137), 0, "memory"),
        ("oracle", CommandResult(1), 1, "memory"),
        (
            "install",
            CommandResult(1, stderr=b"[Errno 28] No space left on device"),
            0,
            "memory",
        ),
        ("oracle", CommandResult(75, b"INFRASTRUCTURE_ERROR"), 0, None),
        ("test", CommandResult(None, startup_failed=True), 0, "stop"),
        ("test", CommandResult(126, b"OCI runtime exec failed"), 0, "stop"),
        ("install", CommandResult(127, b"OCI runtime exec failed"), 0, "stop"),
        (
            "install",
            CommandResult(
                1,
                b"WARNING: Retrying (Retry(total=0)) after connection broken\n"
                b"ERROR: No matching distribution found for sample-package==1.0",
            ),
            0,
            None,
        ),
        # The time ran out because of the network, not because of the version.
        (
            "install",
            CommandResult(
                None, b"WARNING: Retrying (Retry(total=4))", interruption="timeout"
            ),
            0,
            None,
        ),
        # A program may print such words itself.
        ("test", CommandResult(1, b"ReadTimeoutError"), 0, "test_failed"),
    ],
)
def test_failed_steps_are_named_and_outside_trouble_is_not_a_result(
    step: str, result: CommandResult, oom: int, expected: str | None, tmp_path: Path
) -> None:
    folder = sample_folder(tmp_path)
    case = load_cases(folder)[0]
    docker = FakeDocker({"1.0": {step: result}})
    docker.oom = oom
    if expected in (None, "stop"):
        kind = measuring.MeasuringStopped if expected else measuring.NotMeasured
        with pytest.raises(kind):
            measuring.measure_once(case, "1.0", docker, no_index(tmp_path), folder)
    else:
        run = measuring.measure_once(case, "1.0", docker, no_index(tmp_path), folder)
        assert run["outcome"] == expected
    assert docker.active == 0


FETCH = b"Could not fetch URL https://pypi.org/simple/numpy/: "


@pytest.mark.parametrize(
    ("again", "trusted"),
    [
        (NO_WHEEL["install"], True),
        # A page that does not exist is a real answer.
        (CommandResult(1, FETCH + b"404 Client Error\n" + MISSING), True),
        (CommandResult(1, FETCH + b"503 Server Error\n" + MISSING), False),
        (CommandResult(1, FETCH + b"429 Client Error\n" + MISSING), False),
        (CommandResult(0), False),
        (CommandResult(1, b"another error"), False),
        (CommandResult(None, MISSING, interruption="timeout"), False),
    ],
)
def test_a_missing_version_is_confirmed_before_it_counts(
    again: CommandResult, trusted: bool, tmp_path: Path
) -> None:
    folder = sample_folder(tmp_path)
    case = load_cases(folder)[0]
    docker = FakeDocker({"1.0": {**NO_WHEEL, "check": again}})
    if trusted:
        run = measuring.measure_once(case, "1.0", docker, no_index(tmp_path), folder)
        assert run["outcome"] == "install_failed" and run["names_the_pin"]
        # The extra question must not count as time of the first install.
        assert [step["step"] for step in run["steps"]] == ["install", "install_check"]
    else:
        with pytest.raises(measuring.NotMeasured, match="did not answer"):
            measuring.measure_once(case, "1.0", docker, no_index(tmp_path), folder)
    assert docker.active == 0


@pytest.mark.parametrize("text", [b"another error", MISSING.replace(b"1.0", b"7.0")])
def test_only_an_error_about_the_pin_names_the_pin(text: bytes, tmp_path: Path) -> None:
    folder = sample_folder(tmp_path)
    docker = FakeDocker({"1.0": {"install": CommandResult(1, text)}})
    case = load_cases(folder)[0]
    assert not measuring.measure_once(case, "1.0", docker, no_index(tmp_path), folder)[
        "names_the_pin"
    ]


def test_one_odd_run_of_the_pin_does_not_drop_the_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = [
        {
            "outcome": item,
            "seconds": 1.0,
            "installed": False,
            "names_the_pin": item == "install_failed",
        }
        for item in ("timeout", "install_failed", "install_failed")
    ]
    monkeypatch.setattr(measuring, "measure_once", Mock(side_effect=runs))
    session = measuring.Session(
        tmp_path, FakeDocker({}), no_index(tmp_path), say=Mock()
    )
    pin = session.version(CASES[0], "1.0")
    assert pin is not None
    assert measuring.conclude(CASES[0], pin, [entry("works", 1, 1)])["group"] == "A"
    other = {**pin, "names_the_pin": False}
    assert measuring.conclude(CASES[0], other, [entry("works", 1, 1)])["group"] is None


def test_a_run_without_a_package_list_is_not_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = sample_folder(tmp_path)
    monkeypatch.setattr(measuring, "PIP_LIST", ("python", "-c", "no list"))
    with pytest.raises(measuring.MeasuringStopped, match="could not be listed"):
        measuring.measure_once(
            load_cases(folder)[0],
            "1.0",
            FakeDocker({}),
            no_index(tmp_path),
            folder,
        )


@pytest.mark.parametrize("part", ["start", "kill"])
def test_container_trouble_stops_the_run(part: str, tmp_path: Path) -> None:
    folder = sample_folder(tmp_path)
    docker = FakeDocker({})
    setattr(docker, part, CommandResult(1))
    with pytest.raises(measuring.MeasuringStopped):
        measuring.measure_once(
            load_cases(folder)[0], "1.0", docker, no_index(tmp_path), folder
        )


def entry(
    outcome: str,
    *seconds: float,
    outcomes: list[str] | None = None,
    installed: bool = True,
) -> dict[str, Any]:
    return {
        "version": "x",
        "outcome": outcome,
        "outcomes": outcomes or [outcome] * len(seconds),
        "seconds": list(seconds),
        "installed": installed and outcome != "install_failed",
        "names_the_pin": outcome == "install_failed",
    }


PIN = entry("install_failed", 12, 10)
BAD = entry("test_failed", 50, 40)


@pytest.mark.parametrize(
    ("pin", "tried", "group", "words"),
    [
        (PIN, [entry("works", 20, 30), BAD], "A", None),
        (PIN, [BAD, entry("works", 20, 30)], "B", None),
        (PIN, [], "C", "no version works"),
        (PIN, [BAD] * 8, "C", "none of the 8 nearest"),
        # A version that is too big is a failed version if another one works.
        (PIN, [entry("memory", 1, 1), entry("works", 20, 30)], "B", None),
        (PIN, [entry("memory", 1, 1), BAD], None, "too big"),
        # In group B the nearest version installs. Otherwise no group fits.
        (PIN, [entry("install_failed", 1, 1), entry("works", 2, 3)], None, "nearest"),
        (
            PIN,
            [entry("memory", 1, 1, installed=False), entry("works", 2, 3)],
            None,
            "nearest",
        ),
        (PIN, [BAD, entry("install_failed", 1, 1), entry("works", 2, 3)], "B", None),
        # A run with another outcome does not count for the time.
        (
            entry(
                "install_failed",
                *(100, 20, 101),
                outcomes=["install_failed", "works", "install_failed"],
            ),
            [entry("works", 275, 275)],
            None,
            "too slow: 650",
        ),
        (
            PIN,
            [
                entry(
                    "test_failed",
                    *(595, 20, 599),
                    outcomes=["test_failed", "timeout", "test_failed"],
                )
            ],
            None,
            "too slow: 605",
        ),
        (entry("memory", 1, 1), [entry("works", 1, 1)], None, "too big"),
        (entry("works", 1, 1), [entry("works", 1, 1)], None, "control"),
        (entry("test_failed", 1, 1), [entry("works", 1, 1)], None, "no search"),
        (entry("timeout", 120, 120), [entry("works", 1, 1)], None, "no search"),
        # 10 + 295 + 295 is exactly 600 seconds, which still fits.
        (PIN, [entry("works", 295, 295)], "A", None),
        (PIN, [entry("works", 295, 296)], None, "too slow"),
        # The fastest working version counts.
        (PIN, [entry("works", 400, 400), entry("works", 20, 20)], "A", None),
        (PIN, [entry("test_failed", 591, 595)], None, "too slow"),
        (PIN, [entry("test_failed", 590, 700)], "C", None),
        # A failed run of a working version is neither the try nor the check.
        (
            PIN,
            [entry("works", 1, 300, 300, outcomes=["test_failed", "works", "works"])],
            None,
            "too slow",
        ),
    ],
)
def test_the_rules_of_the_proposal(
    pin: dict[str, Any], tried: list[dict[str, Any]], group: str | None, words: str
) -> None:
    result = measuring.conclude(CASES[0], pin, tried)
    assert result["group"] == group
    if words:
        assert words in f"{result['label']} {result['dropped']}"
    assert (result["dropped"] is not None) is (
        words is not None and words.startswith("too")
    )


def test_reserves_fill_gaps_in_their_fixed_order() -> None:
    cases = [
        replace(CASES[0], id=f"{group}{number}", group=group, reserve=number >= wanted)
        for group, wanted in measuring.WANTED.items()
        for number in range(wanted + 2)
    ]
    done: list[dict[str, Any]] = [
        {"case": case.id, "group": case.group} for case in cases if not case.reserve
    ]
    assert measuring.next_reserve(cases, done) is None
    unmeasured = measuring.next_reserve(cases, [])
    assert unmeasured is not None and unmeasured.reserve
    done[0]["group"] = "B"
    first = measuring.next_reserve(cases, done)
    assert first is not None and first.id == "A2"
    done.append({"case": first.id, "group": None})
    second = measuring.next_reserve(cases, done)
    assert second is not None and second.id == "A3"
    done.append({"case": second.id, "group": "C"})
    # No reserve is left, so the group stays smaller.
    assert measuring.next_reserve(cases, done) is None


def test_the_plan_must_name_the_same_cases(tmp_path: Path) -> None:
    folder = sample_folder(tmp_path)
    plan = folder / "plan.json"
    plan.write_text(
        '{"cases": [{"id": "other", "group": "A", "reserve": false}]}',
        encoding="utf-8",
    )
    with pytest.raises(measuring.MeasuringStopped, match="same cases"):
        load_cases(folder)


def test_a_reserve_is_measured_only_when_it_is_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(measuring, "WANTED", {"B": 1})
    folder = sample_folder(
        tmp_path,
        {"id": "first-reserve", "reserve": True},
        {"id": "second-reserve", "reserve": True},
    )
    docker = FakeDocker({"1.0": NO_WHEEL, "1.1": TEST_FAILS})
    fetch = Mock(return_value=index_data(["1.1", "1.2"]))
    measure(tmp_path / "enough", docker, fetch, folder, Mock(), Mock())
    assert len(summary(tmp_path / "enough")["cases"]) == 1
    docker.answers["1.2"] = TEST_FAILS
    measure(tmp_path / "gap", docker, fetch, folder, Mock(), Mock())
    assert [item["case"] for item in summary(tmp_path / "gap")["cases"]] == [
        "sample-case",
        "first-reserve",
        "second-reserve",
    ]


@pytest.mark.parametrize("name", ["project/requirements.txt", "oracle.py"])
def test_changed_files_are_refused_before_a_container(
    name: str, tmp_path: Path
) -> None:
    folder = sample_folder(tmp_path)
    (folder / "sample-case" / name).write_bytes(b"changed")
    docker = FakeDocker({})
    with pytest.raises(measuring.MeasuringStopped, match="changed"):
        measure(tmp_path / "results", docker, Mock(), folder, Mock())
    assert not docker.calls


def test_a_folder_with_other_settings_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, results = sample_folder(tmp_path), tmp_path / "results"
    measuring.check_settings(results, folder)
    measuring.check_settings(results, folder)
    monkeypatch.setattr(measuring, "STEP_SECONDS", 60.0)
    with pytest.raises(measuring.MeasuringStopped, match="other cases or limits"):
        measuring.check_settings(results, folder)


@pytest.mark.parametrize("folder", ["results", str(ROOT / "docs"), str(ROOT)])
def test_the_results_folder_must_be_outside_the_repository(
    folder: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run = Mock()
    monkeypatch.setattr(measuring, "measure", run)
    outside = str(tmp_path)
    assert measuring.main(["--results-dir", folder, "--plan", outside]) == 1
    assert measuring.main(["--results-dir", outside, "--plan", folder]) == 1
    run.assert_not_called()
    assert "outside the repository" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("error", "again"),
    [(measuring.NeedsUser("x"), False), (measuring.MeasuringStopped("x"), True)],
)
def test_the_screen_says_whether_starting_again_helps(
    error: Exception,
    again: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(measuring, "measure", Mock(side_effect=error))
    assert (
        measuring.main(["--results-dir", str(tmp_path), "--plan", str(tmp_path)]) == 1
    )
    assert ("Start the same command" in capsys.readouterr().out) is again


@pytest.mark.parametrize(
    "answer",
    [CommandResult(1), CommandResult(0, b"amd64\n"), CommandResult(None)],
)
def test_a_missing_image_is_never_pulled(answer: CommandResult) -> None:
    docker = Mock(return_value=answer)
    with pytest.raises(measuring.MeasuringStopped, match="not on this computer"):
        measuring.check_image(docker)
    docker.assert_called_once()
    assert "pull" not in docker.call_args.args[0]


# The positions 9 to 18, measured after the freeze

VERSIONS = [f"1.{minor}" for minor in range(1, 21)]


def later_folders(
    tmp_path: Path,
    versions: Sequence[str] = VERSIONS,
    outcome: str = "unrepairable",
    pin_runs: Sequence[tuple[str, float]] = (("install_failed", 5.0),) * 2,
) -> tuple[Path, Path]:
    """Return a frozen case and the results folder of its first measuring."""
    folder, first = sample_folder(tmp_path), tmp_path / "first"
    image = resolve_python_target(measuring.PLATFORM)[1]
    (folder / "sample-case" / "case.json").write_text(
        json.dumps(
            {
                "outcome_class": outcome,
                "pins": {"runner_image_digest": image.partition("@")[2]},
            }
        ),
        encoding="utf-8",
    )
    # The private plan of the first measuring is not needed any more.
    (folder / "plan.json").unlink()
    index = {PACKAGE: index_data(versions), "a-reserve": b"not used"}
    (first / "index").mkdir(parents=True)
    for name, data in index.items():
        (first / "index" / f"{name}.json").write_bytes(data)
    (first / "settings.json").write_bytes(b"{}")
    (first / "summary.json").write_bytes(b"private")
    for version in ["1.0", *versions[:8]]:
        (first / "runs" / "sample-case" / version).mkdir(parents=True)
    for number, (result, seconds) in enumerate(pin_runs, 1):
        run = {
            "case": "sample-case",
            "version": "1.0",
            "outcome": result,
            "seconds": seconds,
        }
        path = first / "runs" / "sample-case" / "1.0" / f"run-{number}.json"
        path.write_text(json.dumps(run), encoding="utf-8")
    freeze = {
        "files": {
            path.relative_to(folder).as_posix(): hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
            for path in folder.rglob("*")
            if path.is_file()
        },
        "index": {
            name: {"sha256": hashlib.sha256(data).hexdigest()}
            for name, data in index.items()
        },
    }
    (folder / "freeze.json").write_text(json.dumps(freeze), encoding="utf-8")
    return folder, first


def contents(folder: Path) -> dict[str, bytes]:
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }


def test_only_the_positions_9_to_18_are_measured_into_a_new_folder(
    tmp_path: Path,
) -> None:
    folder, first = later_folders(tmp_path)
    before = contents(first)
    results = first / "positions-9-to-18"
    docker = FakeDocker(dict.fromkeys(VERSIONS, TEST_FAILS))
    docker.answers["1.9"] = {"install": CommandResult(1, b"a conflict")}
    docker.answers["1.12"] = {}
    never, said = Mock(), list[str]()
    measuring.measure_later(results, first, docker, never, folder, said.append)

    never.assert_not_called()
    value = summary(results)
    (case,) = value["cases"]
    assert [(item["position"], item["version"]) for item in case["tried"]] == [
        (position, f"1.{position}") for position in range(9, 19)
    ]
    assert {path.name for path in (results / "runs/sample-case").iterdir()} == {
        f"1.{position}" for position in range(9, 19)
    }
    assert [item["outcome"] for item in case["tried"]] == [
        "install_failed",
        *["test_failed"] * 2,
        "works",
        *["test_failed"] * 6,
    ]
    assert case["working_positions"] == [12] and case["had_a_repair"] is False
    (changed,) = value["repairable_now"]
    assert changed["case"] == "sample-case" and changed["working_positions"] == [12]
    assert docker.runs() == 20 and docker.active == 0
    assert all(119 < seconds <= 120 for seconds in docker.timeouts.values())
    run = json.loads((results / "runs/sample-case/1.12/run-1.json").read_bytes())
    assert run["packages"] == [{"name": "numpy", "version": "9.9"}]
    assert [step["step"] for step in run["steps"]] == ["install", "test", "oracle"]
    # Nothing of the first measuring has changed.
    after = contents(first)
    assert {name: after[name] for name in before} == before
    assert all(name.startswith("positions-9-to-18/") for name in after.keys() - before)
    assert len(said) == 20
    assert not re.search(r"1\.\d|works|fail|group|repair|position", " ".join(said))


@pytest.mark.parametrize(("listed", "expected"), [(8, 0), (11, 3), (18, 10), (30, 10)])
def test_a_package_with_fewer_versions_has_fewer_positions(
    listed: int, expected: int, tmp_path: Path
) -> None:
    folder, first = later_folders(tmp_path, [f"1.{n}" for n in range(1, listed + 1)])
    docker, results = FakeDocker({}), tmp_path / "later"
    measuring.measure_later(results, first, docker, Mock(), folder, Mock())
    assert len(summary(results)["cases"][0]["tried"]) == expected
    assert docker.runs() == 2 * expected


def test_the_script_and_the_searches_sort_versions_alike(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    versions = ["0.9", "1.9.9", "2.0", "2.1.4", "2.2.1", "2.2.3", "2.2.2.post1"]
    versions += ["2.2.10", "2.3", "2.3.0.post1", "2.4.1", "2.10", "3.0", "3.0.1"]
    versions += ["4.1", "5.0", "2.5rc1", "1.2.3.4", "2.2.2.1", "6.0", "1!2.2.2"]
    data = index_data(versions)
    ordered = measuring.ordered_versions(data, PACKAGE, "2.2.2")
    assert len(ordered) == len(versions) - 1
    monkeypatch.setattr(python_candidates, "MAX_CANDIDATES", 100)
    assert ordered == list(
        python_candidates.select_versions(
            measuring.parse_simple_index(data, package=PACKAGE),
            "2.2.2",
            resolve_python_target(measuring.PLATFORM)[0],
            wheel_only=True,
        )
    )
    assert measuring.nearest_versions(data, PACKAGE, "2.2.2") == ordered[:8]


@pytest.mark.parametrize("name", [PACKAGE, "a-reserve"])
@pytest.mark.parametrize("change", ["missing", "different"])
def test_index_data_that_is_not_the_frozen_one_stops_the_start(
    name: str, change: str, tmp_path: Path
) -> None:
    folder, first = later_folders(tmp_path)
    path = first / "index" / f"{name}.json"
    if change == "missing":
        path.unlink()
    else:
        path.write_bytes(index_data([*VERSIONS, "1.21"]))
    docker, fetch, results = FakeDocker({}), Mock(), tmp_path / "later"
    with pytest.raises(measuring.Refused, match=f"{name}: the saved index data"):
        measuring.measure_later(results, first, docker, fetch, folder, Mock())
    fetch.assert_not_called()
    assert not docker.calls and not results.exists()


@pytest.mark.parametrize(
    "name", ["candidates.json", "sample-case/case.json", "sample-case/oracle.py"]
)
def test_a_case_that_changed_after_the_freeze_stops_the_start(
    name: str, tmp_path: Path
) -> None:
    folder, first = later_folders(tmp_path)
    (folder / name).write_bytes((folder / name).read_bytes() + b"\n")
    docker = FakeDocker({})
    with pytest.raises(measuring.Refused, match="changed since the freeze"):
        measuring.measure_later(tmp_path / "l", first, docker, Mock(), folder, Mock())
    assert not docker.calls


def test_the_frozen_cases_of_the_project_can_be_loaded() -> None:
    cases, without_repair, hashes = measuring.load_frozen()
    assert [case.id for case in cases] == [case.id for case in CASES]
    assert len(without_repair) == measuring.WANTED["C"]
    assert {measuring.canonicalize_name(case.package) for case in cases} < set(hashes)


def test_another_image_than_the_frozen_one_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, first = later_folders(tmp_path)
    target = resolve_python_target(measuring.PLATFORM)[0]
    monkeypatch.setattr(
        measuring, "resolve_python_target", lambda _: (target, f"python@{DIGEST}")
    )
    with pytest.raises(measuring.Refused, match="image"):
        measuring.measure_later(
            tmp_path / "later", first, FakeDocker({}), Mock(), folder, Mock()
        )


@pytest.mark.parametrize(
    "place", [".", "runs", "index", "runs/new", "index/new", "runs/sample-case", ".."]
)
def test_the_folders_of_the_first_measuring_are_refused(
    place: str, tmp_path: Path
) -> None:
    folder, first = later_folders(tmp_path)
    before, docker = contents(tmp_path), FakeDocker({})
    with pytest.raises(measuring.Refused):
        measuring.measure_later(first / place, first, docker, Mock(), folder, Mock())
    assert contents(tmp_path) == before and not docker.calls


@pytest.mark.parametrize("name", ["runs", "index"])
def test_a_link_from_the_new_folder_to_the_first_one_is_refused(
    name: str, tmp_path: Path
) -> None:
    folder, first = later_folders(tmp_path)
    results = first / "later"
    results.mkdir()
    (results / "settings.json").write_bytes(b"{}")
    link_folder(results / name, first / name)
    with pytest.raises(measuring.Refused, match="link"):
        measuring.measure_later(results, first, FakeDocker({}), Mock(), folder, Mock())


def test_other_positions_in_the_first_measuring_stop_the_start(tmp_path: Path) -> None:
    folder, first = later_folders(tmp_path)
    (first / "runs/sample-case/1.8").rename(first / "runs/sample-case/1.9")
    docker = FakeDocker({})
    with pytest.raises(measuring.Refused, match="other positions") as error:
        measuring.measure_later(tmp_path / "l", first, docker, Mock(), folder, Mock())
    assert "1.8" not in str(error.value) and not docker.calls


def test_a_stopped_later_run_continues_in_its_own_folder(tmp_path: Path) -> None:
    folder, first = later_folders(tmp_path, VERSIONS[:10])
    results = first / "later"
    docker = FakeDocker(
        {"1.10": {"install": CommandResult(None, interruption="interrupted")}}
    )
    with pytest.raises(measuring.MeasuringStopped):
        measuring.measure_later(results, first, docker, Mock(), folder, Mock())
    assert docker.runs() == 3 and not (results / "summary.json").exists()
    docker.answers.clear()
    docker.calls.clear()
    measuring.measure_later(results, first, docker, Mock(), folder, Mock())
    assert docker.runs() == 2
    # The time of the pin is part of the result, so it must stay the same.
    path = first / "runs/sample-case/1.0/run-1.json"
    path.write_bytes(path.read_bytes().replace(b"5.0", b"4.0"))
    with pytest.raises(measuring.Refused, match="another measuring"):
        measuring.measure_later(results, first, docker, Mock(), folder, Mock())


def test_a_later_run_that_was_not_measured_is_repeated(tmp_path: Path) -> None:
    folder, first = later_folders(tmp_path, VERSIONS[:10])
    results, never = tmp_path / "later", Mock()
    gone = {"install": CommandResult(1, stderr=MISSING.replace(b"1.0", b"1.9"))}
    docker = FakeDocker({"1.9": gone})

    def pause(seconds: float) -> None:
        assert seconds == measuring.REPEAT_PAUSE
        assert (results / "runs/sample-case/1.10/run-2.json").exists()
        docker.answers.clear()

    measuring.measure_later(results, first, docker, never, folder, Mock(), pause)
    assert summary(results)["cases"][0]["working_positions"] == [9, 10]
    assert (results / "runs/sample-case/1.9/run-1-not-measured-1.json").exists()
    never.assert_not_called()


def test_index_data_of_a_dependency_is_saved_only_in_the_new_folder(
    tmp_path: Path,
) -> None:
    _, first = later_folders(tmp_path)
    before, results = contents(first), first / "later"
    data = index_data(["1.5"]).replace(b"sample", b"other")
    fetch = Mock(return_value=data)
    index = measuring.FrozenIndex(first, {}, results, fetch)
    assert index.lists_wheel(Requirement("other-package>=1"))
    assert index.lists_wheel(Requirement("other-package>=1"))
    fetch.assert_called_once_with("other-package")
    after = contents(first)
    assert after.pop("later/index/other-package.json") == data
    after.pop("later/index.json")
    assert after == before


def tried(outcome: str, *seconds: float) -> dict[str, Any]:
    return {
        "version": "1.9",
        "outcome": outcome,
        "outcomes": [outcome] * len(seconds),
        "seconds": list(seconds),
    }


@pytest.mark.parametrize(
    ("pin", "seconds", "slow"),
    [(100.0, 250.0, False), (100.1, 250.0, True), (0.0, 350.0, True)],
)
def test_a_slow_repair_is_marked_and_still_counts(
    pin: float, seconds: float, slow: bool
) -> None:
    case = replace(CASES[0], id="sample-case")
    # The fastest working version decides, and a failed one does not count.
    measured = [
        tried("works", 400.0, 400.0),
        tried("test_failed", 1.0, 1.0),
        tried("works", seconds, seconds),
    ]
    value = measuring.later_summary(
        [case], {"sample-case"}, {"sample-case": pin}, [measured]
    )
    assert value["repairable_now"] == [
        {
            "case": "sample-case",
            "working_positions": [9, 11],
            "needed_seconds": round(pin + 2 * seconds, 3),
            "over_job_seconds": slow,
        }
    ]


def test_unclear_results_do_not_work_and_are_listed_for_a_look() -> None:
    case = replace(CASES[0], id="sample-case")
    outcomes = ["memory", "timeout", "unstable", "oracle_failed", "install_failed"]
    value = measuring.later_summary(
        [case],
        {"sample-case"},
        {"sample-case": 1.0},
        [[tried(outcome, 1.0, 1.0) for outcome in outcomes]],
    )
    assert value["repairable_now"] == []
    assert [(i["position"], i["outcome"]) for i in value["check_by_hand"]] == [
        (9, "memory"),
        (10, "timeout"),
        (11, "unstable"),
    ]


def test_a_case_with_a_known_repair_is_never_named_as_changed(tmp_path: Path) -> None:
    folder, first = later_folders(tmp_path, outcome="repair")
    results = tmp_path / "later"
    measuring.measure_later(results, first, FakeDocker({}), Mock(), folder, Mock())
    value = summary(results)
    assert value["repairable_now"] == []
    assert value["cases"][0]["had_a_repair"] is True


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([("install_failed", 7.0), ("install_failed", 5.0)], 5.0),
        ([("timeout", 2.0), ("install_failed", 9.0), ("install_failed", 8.0)], 8.0),
    ],
)
def test_the_time_of_the_pin_is_counted_as_in_the_first_measuring(
    runs: list[tuple[str, float]], expected: float, tmp_path: Path
) -> None:
    _, first = later_folders(tmp_path, pin_runs=runs)
    case = replace(CASES[0], id="sample-case", pin="1.0")
    assert measuring.pin_seconds(first, case) == expected


@pytest.mark.parametrize("data", [None, b"{", b'{"case": "sample-case"}', b"[]"])
def test_missing_runs_of_the_pin_stop_the_start(
    data: bytes | None, tmp_path: Path
) -> None:
    folder, first = later_folders(tmp_path)
    path = first / "runs/sample-case/1.0/run-2.json"
    path.unlink() if data is None else path.write_bytes(data)
    docker = FakeDocker({})
    with pytest.raises(measuring.Refused, match="runs of the pin"):
        measuring.measure_later(tmp_path / "l", first, docker, Mock(), folder, Mock())
    assert not docker.calls


@pytest.mark.parametrize("repairs", [True, False])
def test_the_screen_never_says_whether_a_case_changed(
    repairs: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder, first = later_folders(tmp_path)
    docker = FakeDocker({} if repairs else dict.fromkeys(VERSIONS, TEST_FAILS))
    monkeypatch.setattr(measuring, "step_subprocess_executor", docker)
    monkeypatch.setattr(measuring, "fetch_index", Mock(side_effect=AssertionError))
    real = measuring.measure_later
    monkeypatch.setattr(measuring, "measure_later", partial(real, folder=folder))
    arguments = ["--results-dir", str(first / "later")]
    assert measuring.main([*arguments, "--later-positions-from", str(first)]) == 0
    assert bool(summary(first / "later")["repairable_now"]) is repairs
    assert capsys.readouterr().out.splitlines() == [
        *[
            f"sample-case: run {number} of this session is saved"
            for number in range(1, 21)
        ],
        "Finished. The results are in summary.json in the results folder.",
    ]


def test_the_two_ways_of_measuring_exclude_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    old, new = Mock(), Mock(side_effect=measuring.Refused("x"))
    monkeypatch.setattr(measuring, "measure", old)
    monkeypatch.setattr(measuring, "measure_later", new)
    results = ["--results-dir", str(tmp_path)]
    plan = ["--plan", str(tmp_path)]
    later = ["--later-positions-from", str(tmp_path)]
    for wrong in ([], [*plan, *later]):
        with pytest.raises(SystemExit):
            measuring.main([*results, *wrong])
    assert measuring.main([*results, *plan]) == 0
    old.assert_called_once()
    new.assert_not_called()
    assert measuring.main([*results, *later]) == 1
    old.assert_called_once()
    assert "Start the same command" not in capsys.readouterr().out
    assert measuring.main([*results, "--later-positions-from", str(ROOT)]) == 1
    new.assert_called_once()


def test_a_missing_image_stops_a_later_run_before_anything_is_written(
    tmp_path: Path,
) -> None:
    folder, first = later_folders(tmp_path)
    docker, results = Mock(return_value=CommandResult(1)), tmp_path / "later"
    with pytest.raises(measuring.MeasuringStopped, match="not on this computer"):
        measuring.measure_later(results, first, docker, Mock(), folder, Mock())
    docker.assert_called_once()
    assert not results.exists()


def test_a_later_run_does_not_continue_with_another_freeze(tmp_path: Path) -> None:
    folder, first = later_folders(tmp_path, VERSIONS[:8])
    results, docker = tmp_path / "later", FakeDocker({})
    measuring.measure_later(results, first, docker, Mock(), folder, Mock())
    path = folder / "freeze.json"
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(measuring.Refused, match="another measuring"):
        measuring.measure_later(results, first, docker, Mock(), folder, Mock())


@pytest.mark.parametrize("change", [{"version": "1.1"}, {"case": "other-case"}])
def test_the_pin_time_must_come_from_a_run_of_this_pin(
    change: dict[str, str], tmp_path: Path
) -> None:
    _, first = later_folders(tmp_path)
    path = first / "runs/sample-case/1.0/run-2.json"
    path.write_text(json.dumps({**json.loads(path.read_bytes()), **change}))
    case = replace(CASES[0], id="sample-case", pin="1.0")
    with pytest.raises(measuring.Refused, match="runs of the pin"):
        measuring.pin_seconds(first, case)


def test_a_missing_third_run_of_the_pin_cannot_change_its_time(tmp_path: Path) -> None:
    runs = [("timeout", 20.0), ("install_failed", 100.0), ("install_failed", 110.0)]
    _, first = later_folders(tmp_path, pin_runs=runs)
    case = replace(CASES[0], id="sample-case", pin="1.0")
    assert measuring.pin_seconds(first, case) == 100.0
    path = first / "runs/sample-case/1.0/run-3.json"
    run = json.loads(path.read_bytes())
    path.write_text(json.dumps({**run, "version": "1.1"}))
    with pytest.raises(measuring.Refused, match="runs of the pin"):
        measuring.pin_seconds(first, case)
    path.unlink()
    with pytest.raises(measuring.Refused, match="runs of the pin"):
        measuring.pin_seconds(first, case)


@pytest.mark.parametrize(
    "change", [{"version": "1.10"}, {"case": "other-case"}, None], ids=str
)
def test_a_saved_run_of_another_version_is_never_used(
    change: dict[str, str] | None, tmp_path: Path
) -> None:
    folder, first = later_folders(tmp_path, VERSIONS[:10])
    results, docker = tmp_path / "later", FakeDocker({"1.9": TEST_FAILS})
    measuring.measure_later(results, first, docker, Mock(), folder, Mock())
    (results / "summary.json").unlink()
    path = results / "runs/sample-case/1.9/run-1.json"
    run = json.loads(path.read_bytes())
    path.write_text("{" if change is None else json.dumps({**run, **change}))
    with pytest.raises(measuring.Refused, match="saved run") as error:
        measuring.measure_later(results, first, docker, Mock(), folder, Mock())
    assert "1.9" not in str(error.value)
    assert not (results / "summary.json").exists()


def test_a_hard_link_cannot_change_a_file_of_the_first_measuring(
    tmp_path: Path,
) -> None:
    folder, first = later_folders(tmp_path, VERSIONS[:9])
    before, results = contents(first), tmp_path / "later"
    measuring.measure_later(results, first, FakeDocker({}), Mock(), folder, Mock())
    for name in ("summary.json", "summary.json.tmp"):
        (results / name).unlink(missing_ok=True)
        (results / name).hardlink_to(first / "summary.json")
    measuring.measure_later(results, first, FakeDocker({}), Mock(), folder, Mock())
    assert contents(first) == before
    assert summary(results)["cases"][0]["working_positions"] == [9]


def test_a_case_without_frozen_index_data_is_refused(tmp_path: Path) -> None:
    folder, first = later_folders(tmp_path)
    freeze = json.loads((folder / "freeze.json").read_bytes())
    del freeze["index"][PACKAGE]
    (folder / "freeze.json").write_text(json.dumps(freeze), encoding="utf-8")
    fetch = Mock()
    with pytest.raises(measuring.Refused, match="no index data"):
        measuring.measure_later(
            tmp_path / "later", first, FakeDocker({}), fetch, folder, Mock()
        )
    fetch.assert_not_called()


# How the real pip reports a missing version. The wheel of pip 25.0.1 comes with
# Python 3.12, and the measured image has the same version. Every request is
# answered below pip's own retries, before a connection is made.
PIP_WHEEL = Path(ensurepip.__file__).parent / "_bundled" / "pip-25.0.1-py3-none-any.whl"
OFFLINE_PIP = """\
import http.client, io, sys, time
answer = sys.argv[1]
sys.path.insert(0, sys.argv[2])
from pip._vendor.urllib3 import connectionpool
from pip._vendor.urllib3.exceptions import ReadTimeoutError

PAGE = b'{"meta": {"api-version": "1.0"}, "name": "sample-package", "files": []}'

class Connection:
    def makefile(self, *args):
        head = f"HTTP/1.1 {answer} {http.client.responses[int(answer)]}\\r\\n"
        head += "Content-Type: application/vnd.pypi.simple.v1+json\\r\\n"
        head += f"Content-Length: {len(PAGE)}\\r\\n\\r\\n"
        return io.BytesIO(head.encode() + PAGE)

def reply(self, conn, method, url, **options):
    if answer == "timeout":
        raise ReadTimeoutError(self, url, "Read timed out.")
    response = http.client.HTTPResponse(Connection(), method=method)
    response.begin()
    return response

connectionpool.HTTPConnectionPool._make_request = reply
time.sleep = lambda seconds: None
from pip._internal.cli.main import main
sys.exit(main(sys.argv[3:]))
"""


@lru_cache
def real_pip(answer: str, command: tuple[str, ...]) -> CommandResult:
    if not PIP_WHEEL.is_file():
        pytest.skip("This Python does not come with pip 25.0.1")
    assert command[:3] == ("python", "-m", "pip")
    with TemporaryDirectory() as folder:
        Path(folder, "requirements.txt").write_bytes(b"sample-package==1.0\n")
        done = subprocess.run(
            [
                *(sys.executable, "-I", "-c", OFFLINE_PIP, answer, str(PIP_WHEEL)),
                *(command[3], "--isolated", "--no-cache-dir"),
                *("--disable-pip-version-check", "--only-binary=:all:", *command[4:]),
            ],
            cwd=folder,
            capture_output=True,
            check=False,
            timeout=60,
        )
    return CommandResult(done.returncode, done.stdout, done.stderr)


@pytest.mark.parametrize("listed", [True, False], ids=["listed", "not-listed"])
@pytest.mark.parametrize("answer", ["503", "429", "timeout", "404", "200"])
def test_answers_of_the_real_pip_are_read_correctly(
    answer: str, listed: bool, tmp_path: Path
) -> None:
    first = real_pip(answer, measuring.INSTALL)
    assert first.exit_code == 1 and MISSING in first.stdout + first.stderr
    folder = sample_folder(tmp_path)
    docker = FakeDocker(
        {"1.0": {"install": first, "check": real_pip(answer, measuring.INSTALL_CHECK)}}
    )
    index = index_of(tmp_path, *(["1.0"] if listed else []))
    case = load_cases(folder)[0]
    if listed or answer in ("503", "429", "timeout"):
        with pytest.raises(measuring.NotMeasured):
            measuring.measure_once(case, "1.0", docker, index, folder)
    else:
        run = measuring.measure_once(case, "1.0", docker, index, folder)
        assert run["outcome"] == "install_failed" and run["names_the_pin"]


@pytest.mark.parametrize("answer", ["503", "429"])
def test_the_real_pip_hides_index_errors_without_the_second_question(
    answer: str,
) -> None:
    first, again = (
        real_pip(answer, command)
        for command in (measuring.INSTALL, measuring.INSTALL_CHECK)
    )
    assert not measuring.NETWORK.search(measuring._text(first))
    assert measuring.NETWORK.search(measuring._text(again))


@pytest.mark.parametrize(
    ("requirement", "change", "listed"),
    [
        ("sample-package==1.1", {}, True),
        ("sample-package==1.0", {}, False),
        ("sample-package<2,>=1.0", {}, True),
        ("sample-package>=2", {}, False),
        ("Sample_Package[extra]==1.1", {}, True),
        # pip installs a yanked version only if exactly this one is asked for.
        ("sample-package==1.1", {"yanked": True}, True),
        ("sample-package>=1.0", {"yanked": True}, False),
        ("sample-package==1.*", {"yanked": True}, False),
        ("sample-package==1.1", {"requires-python": ">=3.13"}, False),
        ("sample-package==1.1", {"filename": "sample_package-1.1.tar.gz"}, False),
    ],
)
def test_the_index_decides_whether_a_wheel_exists(
    requirement: str, change: dict[str, Any], listed: bool, tmp_path: Path
) -> None:
    fetch = Mock(return_value=index_data(["1.1"], v1_1=change))
    index = measuring.Index(tmp_path, fetch)
    assert index.lists_wheel(Requirement(requirement)) is listed
    fetch.assert_called_once_with(PACKAGE)


def test_a_missing_dependency_is_compared_with_its_own_index_data(
    tmp_path: Path,
) -> None:
    folder = sample_folder(tmp_path)
    text = b"ERROR: No matching distribution found for other-package<2,>=1"
    docker = FakeDocker({"1.0": {"install": CommandResult(1, stderr=text)}})
    data = index_data(["1.5"]).replace(b"sample", b"other")
    index = measuring.Index(tmp_path / "saved", Mock(return_value=data))
    case = load_cases(folder)[0]
    with pytest.raises(measuring.NotMeasured, match="lists a wheel"):
        measuring.measure_once(case, "1.0", docker, index, folder)
    assert (tmp_path / "saved/index/other-package.json").read_bytes() == data


def test_a_reported_conflict_is_asked_again_too(tmp_path: Path) -> None:
    folder = sample_folder(tmp_path)
    conflict = b"ERROR: Cannot install sample-package because of conflicts"
    page = CommandResult(1, FETCH + b"503 Server Error\n" + conflict)
    docker = FakeDocker({"1.0": {"install": CommandResult(1, conflict), "check": page}})
    case = load_cases(folder)[0]
    with pytest.raises(measuring.NotMeasured):
        measuring.measure_once(case, "1.0", docker, no_index(tmp_path), folder)


def test_a_run_that_was_not_measured_is_repeated_after_the_others(
    tmp_path: Path,
) -> None:
    folder, results = sample_folder(tmp_path), tmp_path / "results"
    # The index lists 1.1, but pip does not see it.
    gone = MISSING.replace(b"1.0", b"1.1")
    docker = FakeDocker(
        {"1.0": NO_WHEEL, "1.1": {"install": CommandResult(1, stderr=gone)}}
    )
    pauses: list[float] = []

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        # Everything else is measured before the pause.
        assert (results / "runs/sample-case/1.2/run-2.json").exists()
        docker.answers["1.1"] = {}

    fetch = Mock(return_value=index_data(["1.1", "1.2"]))
    measure(results, docker, fetch, folder, Mock(), pause)
    assert pauses == [measuring.REPEAT_PAUSE]
    (case,) = summary(results)["cases"]
    assert case["group"] == "A"
    assert case["tried"][0]["outcomes"] == ["works", "works"]
    assert (results / "runs/sample-case/1.1/run-1-not-measured-1.json").exists()


def test_a_run_that_can_never_be_measured_stops_without_a_group(
    tmp_path: Path,
) -> None:
    folder, results = sample_folder(tmp_path), tmp_path / "results"
    gone = MISSING.replace(b"1.0", b"1.1")
    docker = FakeDocker(
        {"1.0": NO_WHEEL, "1.1": {"install": CommandResult(1, stderr=gone)}}
    )
    fetch = Mock(return_value=index_data(["1.1", "1.2"]))
    pause = Mock()
    with pytest.raises(measuring.MeasuringStopped, match="after 3 repeats"):
        measure(results, docker, fetch, folder, Mock(), pause)
    assert pause.call_count == 3
    tried = results / "runs/sample-case/1.1"
    assert sorted(path.name for path in tried.iterdir()) == [
        f"run-1-not-measured-{number}.json" for number in (1, 2, 3, 4)
    ]
    assert not (results / "summary.json").exists()
    # Starting again does not try a fifth time.
    before = docker.runs()
    with pytest.raises(measuring.MeasuringStopped, match="after 3 repeats"):
        measure(results, docker, fetch, folder, Mock(), pause)
    assert docker.runs() == before


def test_two_questions_must_name_the_same_missing_requirement(tmp_path: Path) -> None:
    folder = sample_folder(tmp_path)
    other = b"ERROR: No matching distribution found for other-package>=2"
    docker = FakeDocker({"1.0": {**NO_WHEEL, "check": CommandResult(1, other)}})
    case = load_cases(folder)[0]
    with pytest.raises(measuring.NotMeasured, match="did not answer"):
        measuring.measure_once(case, "1.0", docker, no_index(tmp_path), folder)


def test_a_container_that_stays_stops_the_run_after_index_trouble(
    tmp_path: Path,
) -> None:
    folder, results = sample_folder(tmp_path), tmp_path / "results"
    page = CommandResult(1, FETCH + b"503 Server Error\n" + MISSING)
    docker = FakeDocker({"1.0": {**NO_WHEEL, "check": page}})
    docker.kill = CommandResult(None, interruption="timeout")
    fetch = Mock(return_value=index_data(["1.1"]))
    with pytest.raises(measuring.MeasuringStopped, match="could not be removed"):
        measure(results, docker, fetch, folder, Mock(), Mock())
    assert docker.runs() == 1


@pytest.mark.parametrize("name", ["runs", "index", "summary.json"])
def test_a_link_below_the_results_folder_cannot_lead_into_the_repository(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, results = sample_folder(tmp_path), tmp_path / "results"
    repository = tmp_path / "repo"
    repository.mkdir()
    monkeypatch.setattr(measuring, "ROOT", repository)
    link_folder(results / name, repository)
    docker = FakeDocker({"1.0": NO_WHEEL})
    fetch = Mock(return_value=index_data(["1.1"]))
    with pytest.raises(measuring.MeasuringStopped, match="outside the repository"):
        measure(results, docker, fetch, folder, Mock(), Mock())
    assert not list(repository.iterdir())


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("503", "INFRASTRUCTURE_ERROR"),
        ("429", "INFRASTRUCTURE_ERROR"),
        ("timeout", "INFRASTRUCTURE_ERROR"),
        ("404", "REPROPROOF_FAILURE_CLASS=NoMatchingDistribution"),
    ],
)
def test_the_oracle_does_not_take_an_index_outage_for_a_missing_version(
    answer: str,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        if "download" in command:
            return subprocess.CompletedProcess(command, 0, "", "")
        words = [word for word in command[4:] if word != "--only-binary=:all:"]
        result = real_pip(answer, ("python", "-m", "pip", "install", *words))
        code = result.exit_code
        assert code is not None
        return subprocess.CompletedProcess(
            command, code, result.stdout.decode(), result.stderr.decode()
        )

    folder = measuring.CASES / CASES[0].id
    monkeypatch.chdir(folder / "project")
    main = runpy.run_path(str(folder / "oracle.py"))["main"]
    # The real pip is started before the replacement is active.
    for command in (measuring.INSTALL, measuring.INSTALL_CHECK):
        real_pip(answer, command)
    monkeypatch.setattr(subprocess, "run", run)
    assert main() == (75 if expected == "INFRASTRUCTURE_ERROR" else 1)
    assert capsys.readouterr().out.strip() == expected
