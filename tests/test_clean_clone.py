import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import verify_clean_clone as clean

COMMIT = "a" * 40
GIT = shutil.which("git")


@pytest.fixture
def local_repo(tmp_path: Path) -> Path:
    assert GIT is not None
    source = tmp_path / "local repo"
    subprocess.run(
        [GIT, "init", "-q", "-b", "main", str(source)], check=True, capture_output=True
    )
    (source / "README.md").write_text("synthetic repository", encoding="utf-8")
    return source


class FakeRunner:
    def __init__(self, fail: str | None = None) -> None:
        self.fail = fail
        self.calls: list[tuple[list[str], Path]] = []
        self.workspace: Path | None = None

    def __call__(
        self, command: list[str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((command, cwd))
        output = "step output\n"
        step = ""
        if command[:2] == ["git", "clone"]:
            step = "clone"
            destination = Path(command[-1])
            self.workspace = destination.parent
            destination.mkdir()
            readonly = destination / "read-only.txt"
            readonly.write_text("synthetic", encoding="utf-8")
            readonly.chmod(stat.S_IREAD)
        elif command[:3] == ["git", "remote", "get-url"]:
            step = "source"
            output = "https://example.test/reproproof.git\n"
        elif command[:2] == ["git", "rev-parse"]:
            step = "commit" if command[-1] == "HEAD" else "resolve_ref"
            output = f"{COMMIT}\n"
        elif command[:2] == ["git", "checkout"]:
            step = "checkout"
        elif command[1:] == ["--version"]:
            step = "python_version"
            output = "Python 3.12.99\n"
        elif command[1] == "scripts/bootstrap.py":
            step = "bootstrap"
        elif command[1] == "scripts/check_golden_cases.py":
            step = "golden_cases"
        elif command[1] == "-m":
            step = command[2]
        if step == self.fail:
            return subprocess.CompletedProcess(command, 17, "", f"{step} failed\n")
        return subprocess.CompletedProcess(command, 0, output, "")


def test_clean_clone_step_order_report_and_cleanup(
    local_repo: Path, tmp_path: Path
) -> None:
    runner = FakeRunner()
    output = tmp_path / "report.json"
    assert (
        clean.main(
            [
                "--source",
                str(local_repo),
                "--branch",
                "feature",
                "--ref",
                "candidate",
                "--output",
                str(output),
            ],
            runner=runner,
        )
        == 0
    )
    report = json.loads(output.read_bytes())
    assert report["passed"] and report["commit"] == COMMIT
    assert report["platform"]["os"] and report["platform"]["architecture"]
    assert report["python_version"] == "3.12.99"
    assert [step["name"] for step in report["steps"]] == [
        "clone",
        "resolve_ref",
        "checkout",
        "commit",
        "bootstrap",
        "python_version",
        "ruff",
        "mypy",
        "golden_cases",
        "pytest",
        "cleanup",
    ]
    assert all(
        step["exit_code"] == 0 and step["duration_seconds"] >= 0
        for step in report["steps"]
    )
    assert report["steps"][0]["output_tail"] == "step output"
    workspace = runner.workspace
    assert workspace is not None and not workspace.exists()
    clone = workspace / "clone"
    python = (
        clone / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    )
    assert [command for command, _ in runner.calls] == [
        [
            "git",
            "clone",
            "--branch",
            "feature",
            "--",
            str(local_repo.resolve()),
            str(clone),
        ],
        ["git", "rev-parse", "--verify", "--end-of-options", "candidate^{commit}"],
        ["git", "checkout", "--detach", COMMIT],
        ["git", "rev-parse", "HEAD"],
        [sys.executable, "scripts/bootstrap.py", "--locked"],
        [str(python), "--version"],
        [str(python), "-m", "ruff", "check", "."],
        [str(python), "-m", "mypy", "src", "tests", "scripts", "fixtures"],
        [str(python), "scripts/check_golden_cases.py"],
        [str(python), "-m", "pytest", "--basetemp", str(workspace / "pytest")],
    ]
    assert all(cwd == clone for _, cwd in runner.calls[1:])


@pytest.mark.parametrize(
    ("failed_step", "later_steps"),
    [
        ("clone", {"commit", "bootstrap", "pytest"}),
        ("bootstrap", {"python_version", "ruff", "pytest"}),
        ("golden_cases", {"pytest"}),
    ],
)
def test_failure_is_reported_and_stops_later_steps(
    local_repo: Path,
    tmp_path: Path,
    failed_step: str,
    later_steps: set[str],
) -> None:
    runner = FakeRunner(failed_step)
    output = tmp_path / "report.json"
    assert (
        clean.main(
            ["--source", str(local_repo), "--output", str(output)], runner=runner
        )
        == 1
    )
    report = json.loads(output.read_bytes())
    assert not report["passed"]
    steps = {step["name"]: step for step in report["steps"]}
    assert steps[failed_step]["exit_code"] == 17
    assert f"{failed_step} failed" in steps[failed_step]["output_tail"]
    assert not (later_steps & steps.keys())
    assert steps["cleanup"]["exit_code"] == 0
    assert runner.workspace is not None and not runner.workspace.exists()
    assert runner.calls[0][0][:4] == ["git", "clone", "--branch", "main"]


def test_origin_default_and_no_environment_leak(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base = FakeRunner()
    secret = "synthetic-credential-value"
    monkeypatch.setenv("PROBE_SECRET", secret)
    remote = "https://fixture-user:fixture-password@example.test/reproproof.git"

    def run(command: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        response = base(command, cwd)
        if command[:2] == ["git", "remote"]:
            response.stdout = remote + "\n"
        elif command[:2] == ["git", "clone"]:
            response.stderr = (
                f"Cloning {remote}\nPROBE_SECRET={secret}\nCredential: {secret}\n"
            )
        return response

    output = tmp_path / "report.json"
    assert clean.main(["--output", str(output)], runner=run) == 0
    saved = output.read_text(encoding="utf-8")
    assert "Cloning [clone source]" in saved
    assert "[environment assignment redacted]" in saved
    captured = capsys.readouterr()
    for token in ("PROBE_SECRET", secret, remote, "fixture-password"):
        assert token not in saved + captured.out + captured.err
    assert base.calls[0][0] == ["git", "remote", "get-url", "origin"]
    assert base.calls[1][0][3] == "main"


def test_real_runner_passes_only_required_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "sentinel")
    monkeypatch.setenv("PIP_INDEX_URL", "https://invalid.test/")
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(clean.subprocess, "run", run)
    clean.run_command(["git", "--version"], tmp_path)
    env = run.call_args.kwargs["env"]
    assert "TEST_API_KEY" not in env and "PIP_INDEX_URL" not in env
    assert env["PIP_CONFIG_FILE"] == os.devnull
