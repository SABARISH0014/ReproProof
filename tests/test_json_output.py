"""Tests for `--json` with an output that cannot hold every letter, as on Windows."""

import json
import os
import platform
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from test_repair import FAILED, IMAGE, MANIFEST, OBSERVATION, FakeDocker, FakeIndex
from typer.testing import CliRunner

from reproproof import cli
from reproproof.contracts import JobState
from reproproof.doctor import DoctorCheck, DoctorReport
from reproproof.environment import CommandResult
from reproproof.jobs import JobService

ROOT = Path(__file__).resolve().parents[1]
TAMIL = "\u0ba4\u0bae\u0bbf\u0bb4\u0bcd"
# Letters outside cp1252, one that needs two \u escapes, and one that cp1252 has.
LETTERS = f"{TAMIL} \u2502 \U0001f40d caf\u00e9"
# What Python uses on Windows for a file or a pipe.
windows = CliRunner(charset="cp1252")
PIN = re.compile(r"==\s*([0-9.]+)")


class Docker(FakeDocker):
    """Like FakeDocker, but the line of the requirement may have a comment."""

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] != "exec" or "pip" not in argv:
            return super().__call__(argv, timeout=timeout, output_limit=output_limit)
        text = (self.containers[argv[2]] / MANIFEST).read_text(encoding="utf-8")
        found = PIN.search(text)
        assert found is not None
        if found[1] == self.passing:
            self.installed.add(argv[2])
            return CommandResult(0)
        return self.baseline


def make_project(parent: Path) -> Path:
    project = parent / "source"
    project.mkdir()
    (project / MANIFEST).write_text(
        f"sample-widget==2.0  # {LETTERS}\n", encoding="utf-8"
    )
    return project


def job_arguments(command: str, folder: Path) -> list[str]:
    return [
        command,
        "--project",
        str(make_project(folder)),
        "--output-dir",
        str(folder / "result"),
        "--target",
        "linux/arm64",
        "--json",
    ]


@pytest.mark.parametrize(
    ("command", "docker", "code", "state"),
    [
        ("repair", Docker("2.1"), 0, JobState.SUCCESS),
        (
            "repair",
            Docker(
                baseline=CommandResult(
                    1, stderr=FAILED.stderr + f"\n{LETTERS}".encode()
                )
            ),
            1,
            JobState.FAILURE,
        ),
        (
            "analyse",
            Docker(baseline=CommandResult(1, stderr=f"error: {LETTERS}".encode())),
            1,
            JobState.FAILURE,
        ),
        (
            "repair",
            Docker(baseline=CommandResult(137, stderr=LETTERS.encode())),
            3,
            JobState.UNAVAILABLE,
        ),
    ],
    ids=["repaired", "not-repaired", "analyse", "unavailable"],
)
def test_job_report_keeps_every_letter(
    tmp_path: Path, command: str, docker: Docker, code: int, state: JobState
) -> None:
    result = windows.invoke(
        cli.app,
        job_arguments(command, tmp_path),
        obj=JobService(executor=docker, index=FakeIndex()),
    )
    assert result.exit_code == code, result.output
    data = json.loads(result.stdout_bytes)
    assert data["state"] == state.value
    # The letters reached the report, so the comparison below means something.
    assert LETTERS in json.dumps(data, ensure_ascii=False)
    saved = (tmp_path / "result" / "report.json").read_text(encoding="utf-8")
    assert data == json.loads(saved)


@pytest.mark.parametrize(("ready", "code"), [(True, 0), (False, 1)])
def test_doctor_keeps_every_letter(
    monkeypatch: pytest.MonkeyPatch, ready: bool, code: int
) -> None:
    report = DoctorReport(
        python_version="3.12.0",
        package_version="0.0.0",
        ready=ready,
        checks=(
            DoctorCheck(
                check="docker", status="ok" if ready else "fail", reason=LETTERS
            ),
        ),
    )
    monkeypatch.setattr(JobService, "doctor", lambda *_: report)
    result = windows.invoke(cli.app, ["doctor", "--json"])
    assert result.exit_code == code, result.output
    assert json.loads(result.stdout_bytes) == report.model_dump(mode="json")
    assert DoctorReport.model_validate_json(result.stdout_bytes) == report


def test_detect_keeps_every_letter(tmp_path: Path) -> None:
    uname = OBSERVATION["uname"]
    assert isinstance(uname, dict)
    docker = Docker(observation=OBSERVATION | {"uname": uname | {"version": LETTERS}})
    output = tmp_path / "environment.json"
    result = windows.invoke(
        cli.app,
        ["detect", "--target", "linux/arm64", "--image", IMAGE]
        + ["--output", str(output), "--json"],
        obj=JobService(executor=docker, index=FakeIndex()),
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout_bytes)
    (probe,) = data["profile"]["provenance"]
    assert json.loads(probe["reference"])["uname"]["version"] == LETTERS
    assert data == json.loads(output.read_text(encoding="utf-8"))


@pytest.mark.parametrize("machine", [True, False])
def test_detect_without_target_prints_the_host_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, machine: bool
) -> None:
    monkeypatch.setattr(platform, "machine", lambda: LETTERS)
    output = tmp_path / "facts.json"
    options = ["--json"] if machine else []
    result = windows.invoke(cli.app, ["detect", "--output", str(output), *options])
    assert result.exit_code == 0, result.output
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved == cli.environment_facts() and saved["architecture"] == LETTERS
    if machine:
        assert json.loads(result.stdout_bytes) == saved
    else:
        assert result.stdout_bytes == b""


PROGRAM = """\
import sys
from pathlib import Path
from test_json_output import Docker, job_arguments
from test_repair import FakeIndex
from reproproof import cli
from reproproof.jobs import JobService

service = JobService(executor=Docker("2.1"), index=FakeIndex())
cli.app(job_arguments("repair", Path(sys.argv[1])), obj=service)
"""


@pytest.mark.parametrize("encoding", ["cp1252", "cp437"])
@pytest.mark.parametrize("place", ["file", "pipe"])
def test_a_real_process_writes_complete_json(
    tmp_path: Path, place: str, encoding: str
) -> None:
    folders = (str(ROOT / "tests"), str(ROOT), str(ROOT / "src"))
    environment = os.environ | {
        "PYTHONIOENCODING": encoding,
        "PYTHONUTF8": "0",
        "PYTHONPATH": os.pathsep.join(folders),
    }
    command = [sys.executable, "-B", "-c", PROGRAM, str(tmp_path)]
    if place == "pipe":
        process = subprocess.run(
            command, env=environment, capture_output=True, timeout=120, check=False
        )
        written = process.stdout
    else:
        target = tmp_path / "out.json"
        with target.open("wb") as stream:
            process = subprocess.run(
                command,
                env=environment,
                stdout=stream,
                stderr=subprocess.PIPE,
                timeout=120,
                check=False,
            )
        written = target.read_bytes()
    assert process.returncode == 0, process.stderr.decode(errors="replace")
    data = json.loads(written)
    assert (
        data["outcome"] == "repaired" and LETTERS in data["result"]["execution"]["diff"]
    )
    saved = (tmp_path / "result" / "report.json").read_text(encoding="utf-8")
    assert data == json.loads(saved)
