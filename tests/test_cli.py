import json
import os
import platform
import stat
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console
from test_repair import MANIFEST, FakeDocker, FakeIndex
from typer import rich_utils
from typer.testing import CliRunner

from reproproof import cli
from reproproof.classifier import ANSI
from reproproof.environment import CommandResult
from reproproof.job_output import ARCHIVE
from reproproof.jobs import JobService, SavedProfile
from reproproof.targets import resolve_python_target

runner = CliRunner()


def help_text(*command: str) -> str:
    response = runner.invoke(
        cli.app,
        [*command, "--help"],
        env={"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200", "FORCE_COLOR": None},
    )
    assert response.exit_code == 0, response.output
    return " ".join(ANSI.sub("", response.output).split())


@pytest.fixture
def mock_path(monkeypatch: pytest.MonkeyPatch) -> None:
    def which(command: str) -> str | None:
        return command if command in {"git", "node"} else None

    monkeypatch.setattr(cli.shutil, "which", which)


def test_version() -> None:
    result = runner.invoke(cli.app, ["--version"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "0.0.1"


def test_doctor(mock_path: None) -> None:
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        f"OS: {platform.system()}",
        f"CPU architecture: {platform.machine()}",
        f"Python version: {platform.python_version()}",
        "git on PATH: found",
        "docker on PATH: missing",
        "node on PATH: found",
    ]


def test_detect(tmp_path: Path, mock_path: None) -> None:
    output = tmp_path / "environment facts.json"
    result = runner.invoke(cli.app, ["detect", "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert json.loads(output.read_text(encoding="utf-8")) == {
        "os": platform.system(),
        "architecture": platform.machine(),
        "python_version": platform.python_version(),
        "git": True,
        "docker": False,
        "node": True,
    }


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "source"
    path.mkdir()
    (path / MANIFEST).write_text("sample-widget==2.0\n", encoding="utf-8")
    return path


def test_help_contains_commands_and_stable_exit_codes() -> None:
    commands = ("detect", "analyse", "repair")
    root = help_text()
    for command in commands:
        assert command in root
    exit_codes = (
        "0 success",
        "1 baseline failed",
        "2 input error",
        "3 unavailable",
        "4 internal error",
        "130 cancelled",
    )
    for text in (root, *(help_text(command) for command in commands)):
        for code in exit_codes:
            assert code in text


def test_detect_help_explains_target_image_and_json() -> None:
    text = help_text("detect")
    for option, description in (
        ("--target", "Linux platform, e.g. linux/arm64"),
        ("--image", "Override the digest-pinned image"),
        ("--json", "Write the target profile JSON to stdout"),
    ):
        assert option in text and description in text


def test_help_assertions_handle_forced_colour(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("COLUMNS", "60")

    def styled_console(**options: Any) -> Console:
        assert "FORCE_COLOR" not in os.environ
        assert os.environ["NO_COLOR"] == "1"
        assert os.environ["TERM"] == "dumb"
        assert os.environ["COLUMNS"] == "200"
        # Simulate a renderer that still emits ANSI under the plain environment.
        options.update(
            force_terminal=True,
            color_system="standard",
            no_color=False,
            legacy_windows=False,
        )
        return Console(**options)

    monkeypatch.setattr(rich_utils, "Console", styled_console)
    text = help_text("detect")
    assert "\x1b" not in text
    assert "--target" in text and "Write the target profile JSON to stdout" in text


def test_detect_keyboard_interrupt_exits_130_without_a_profile(tmp_path: Path) -> None:
    def interrupted(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        raise KeyboardInterrupt

    output = tmp_path / "profile.json"
    response = runner.invoke(
        cli.app,
        ["detect", "--target", "linux/arm64", "--output", str(output)],
        obj=JobService(executor=interrupted),
    )
    assert response.exit_code == 130
    assert response.stderr.strip() == "Detection cancelled."
    assert not output.exists()


def test_target_default_pins_match_s4_and_s5_evidence() -> None:
    evidence = Path(__file__).resolve().parents[1] / "docs" / "evidence"
    for cpu in ("arm64", "amd64"):
        pin = json.loads((evidence / f"s4_python_{cpu}.json").read_bytes())[
            "base_digest"
        ]
        assert resolve_python_target(f"linux/{cpu}")[1] == f"python@{pin}"
    recorded = {
        json.loads(item.read_bytes())["runner_image"].split("@")[1]
        for item in evidence.glob("s5b_verify_*.json")
    }
    assert resolve_python_target("linux/ppc64le")[1].split("@")[1] in recorded


def test_cli_detect_then_repair_with_profile_and_json_only(project: Path) -> None:
    docker = FakeDocker("2.1")
    service = JobService(executor=docker, index=FakeIndex())
    profile_path = project.parent / "environment.json"
    detected = runner.invoke(
        cli.app,
        ["detect", "--target", "linux/arm64", "--output", str(profile_path), "--json"],
        obj=service,
    )
    assert detected.exit_code == 0, detected.output
    saved = SavedProfile.model_validate_json(detected.stdout)
    assert saved == SavedProfile.model_validate_json(profile_path.read_bytes())
    assert saved.image in detected.stderr
    output = project.parent / "result"
    result = runner.invoke(
        cli.app,
        [
            "repair",
            "--project",
            str(project),
            "--profile",
            str(profile_path),
            "--output-dir",
            str(output),
            "--json",
        ],
        obj=service,
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["outcome"] == "repaired" and data["result"]["verified"]
    assert str(data["image"]) in result.stderr
    assert data == json.loads((output / "report.json").read_bytes())


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--target", "windows/arm64"], "Unknown Python target"),
        (["--target", "linux/riscv64"], "No pinned Python image"),
        (["--image", "python:latest"], "digest-pinned"),
        (["--strategy", "hybrid"], "Only the rule strategy"),
    ],
)
def test_invalid_inputs_do_not_call_executor(
    project: Path, options: list[str], message: str
) -> None:
    docker = FakeDocker()
    service = JobService(executor=docker, index=FakeIndex())
    args = [
        "repair",
        "--project",
        str(project),
        "--output-dir",
        str(project.parent / "output"),
    ]
    if "--target" not in options:
        args += ["--target", "linux/arm64"]
    result = runner.invoke(cli.app, [*args, *options], obj=service)
    assert result.exit_code == 2 and message in result.stderr
    assert not docker.calls


@pytest.mark.parametrize(
    "problem", ["inside", "existing", "non-python", "missing-manifest"]
)
def test_cli_refuses_invalid_project_or_output(project: Path, problem: str) -> None:
    docker = FakeDocker()
    output = project.parent / "output"
    if problem == "inside":
        output = project / "output"
    elif problem == "existing":
        output.mkdir()
    else:
        (project / MANIFEST).unlink()
        if problem == "non-python":
            (project / "other-manifest.toml").touch()
    result = runner.invoke(
        cli.app,
        [
            "repair",
            "--project",
            str(project),
            "--target",
            "linux/arm64",
            "--output-dir",
            str(output),
        ],
        obj=JobService(executor=docker, index=FakeIndex()),
    )
    assert result.exit_code == 2, result.output
    assert not docker.calls


@pytest.mark.parametrize(
    "problem", ["stale", "malformed", "mismatched-target", "changed-host"]
)
def test_cli_rejects_invalid_saved_profile(project: Path, problem: str) -> None:
    docker = FakeDocker()
    service = JobService(executor=docker, index=FakeIndex())
    profile = project.parent / "profile.json"
    saved = service.detect("linux/arm64", profile)
    docker.calls.clear()
    options = []
    if problem == "stale":
        profile.write_text(
            saved.model_copy(
                update={"generated_utc": datetime.now(UTC) - timedelta(days=2)}
            ).model_dump_json()
        )
    elif problem == "malformed":
        profile.write_text("{", encoding="utf-8")
    elif problem == "mismatched-target":
        options = ["--target", "linux/amd64"]
    else:
        docker.host_arch = "x86_64"
    result = runner.invoke(
        cli.app,
        [
            "repair",
            "--project",
            str(project),
            "--profile",
            str(profile),
            "--output-dir",
            str(project.parent / "output"),
            *options,
        ],
        obj=service,
    )
    assert result.exit_code == 2, result.output
    assert (project.parent / "output").exists() is False
    assert not docker.installs
    assert bool(docker.calls) == (problem == "changed-host")


@pytest.mark.parametrize(
    ("command", "result", "status"),
    [
        ("analyse", CommandResult(1), 1),
        ("repair", CommandResult(None), 3),
        ("repair", CommandResult(0), 0),
    ],
)
def test_cli_reports_terminal_statuses_without_zip(
    project: Path, command: str, result: CommandResult, status: int
) -> None:
    docker, index = FakeDocker(baseline=result), FakeIndex()
    output = project.parent / "output"
    response = runner.invoke(
        cli.app,
        [
            command,
            "--target",
            "linux/arm64",
            "--project",
            str(project),
            "--output-dir",
            str(output),
            "--json",
        ],
        obj=JobService(executor=docker, index=index),
    )
    assert response.exit_code == status, response.output
    data = json.loads(response.stdout)
    assert data["archive_sha256"] is None
    if command == "analyse":
        assert data["outcome"] == "baseline_failed"
    if status == 3:
        assert data["reason"].startswith("Execution environment unavailable.")
    assert not (output / ARCHIVE).exists() and not index.calls


def test_cli_case_uses_shared_service_and_publishes_no_oracle(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    root = project.parent / "cases"
    case = root / "synthetic-local"
    case.mkdir(parents=True)
    project.rename(case / "project")
    monkeypatch.setattr("reproproof.jobs.CASE_ROOT", root)
    code = b"raise SystemExit(0)\n"
    (case / "check.py").write_bytes(code)
    image = resolve_python_target("linux/arm64")[1]
    metadata = {
        "id": case.name,
        "ecosystem": "python",
        "outcome_class": "compatible",
        "target": {
            "os": "linux",
            "cpu": "arm64",
            "label": "linux/arm64",
            "runtime": "3.12.1",
            "image": "python:3.12.1-slim",
        },
        "failure_description": "",
        "expected_failure_class": None,
        "allowed_edits": [MANIFEST],
        "executable_files": [],
        "oracle": {
            "files": ["check.py"],
            "command": ["python", "{oracle}/check.py"],
            "expected_exit_status": 0,
        },
        "pins": {
            "runner_image_digest": image.split("@")[1],
            "source_tree_sha256": "a" * 64,
            "oracle_sha256": {"check.py": hashlib.sha256(code).hexdigest()},
            "dependency_artifacts": [],
        },
        "synthetic": True,
        "notes": "",
    }
    spec = case / "case.json"
    spec.write_text(json.dumps(metadata))
    docker = FakeDocker("2.1", oracle_results=[CommandResult(0), CommandResult(0)])
    output = project.parent / "repaired"
    response = runner.invoke(
        cli.app,
        ["repair", "--case", str(spec), "--output-dir", str(output), "--json"],
        obj=JobService(executor=docker, index=FakeIndex()),
    )
    assert response.exit_code == 0, response.output
    result = json.loads(response.stdout)
    assert result["validation"] == "supplied-oracle" and result["test_oracle_existed"]
    assert len(docker.oracle_runs) == 2
    from zipfile import ZipFile

    with ZipFile(output / ARCHIVE) as archive:
        assert archive.namelist() == [MANIFEST]
    analyse_docker = FakeDocker(baseline=CommandResult(0))
    analysed = runner.invoke(
        cli.app,
        [
            "analyse",
            "--case",
            str(spec),
            "--output-dir",
            str(project.parent / "analysed"),
            "--json",
        ],
        obj=JobService(executor=analyse_docker, index=FakeIndex()),
    )
    assert analysed.exit_code == 0, analysed.output
    assert not analyse_docker.oracle_runs
    assert json.loads(analysed.stdout)["test_oracle_existed"] is False


def repair_args(project: Path, output: Path) -> list[str]:
    return [
        "repair",
        "--project",
        str(project),
        "--output-dir",
        str(output),
        "--target",
        "linux/arm64",
    ]


@pytest.mark.parametrize(
    "problem", ["dangling-symlink", "dangling-junction", "missing-parent"]
)
def test_output_preflight_refuses_missing_parent_and_dangling_links(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    docker = FakeDocker()
    output = project.parent / "new"
    if problem == "missing-parent":
        output = output / "nested"
    else:
        method = "is_symlink" if problem == "dangling-symlink" else "is_junction"
        original = getattr(Path, method)
        monkeypatch.setattr(Path, method, lambda path: path == output or original(path))
    result = runner.invoke(
        cli.app,
        repair_args(project, output),
        obj=JobService(executor=docker, index=FakeIndex()),
    )
    assert result.exit_code == 2 and not docker.calls
    assert (
        "parent must already exist"
        if problem == "missing-parent"
        else "Output already exists"
    ) in result.stderr


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_output_rejects_linked_parent_anywhere_in_chain(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    parent = project.parent / "outside"
    (parent / "leaf").mkdir(parents=True)
    original = Path.lstat

    def lstat(path: Path) -> Any:
        if path == parent:
            return SimpleNamespace(
                st_mode=stat.S_IFLNK if kind == "symlink" else stat.S_IFDIR,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
                if kind == "junction"
                else 0,
            )
        return original(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    docker = FakeDocker()
    result = runner.invoke(
        cli.app,
        repair_args(project, parent / "leaf" / "new"),
        obj=JobService(executor=docker, index=FakeIndex()),
    )
    assert result.exit_code == 2 and "without links or junctions" in result.stderr
    assert not docker.calls


def test_step_longer_than_total_is_an_input_error_before_probe(project: Path) -> None:
    docker = FakeDocker()
    result = runner.invoke(
        cli.app,
        repair_args(project, project.parent / "new")
        + [
            "--step-timeout",
            "10",
            "--total-timeout",
            "9",
        ],
        obj=JobService(executor=docker, index=FakeIndex()),
    )
    assert (
        result.exit_code == 2
        and "--step-timeout cannot exceed --total-timeout" in result.stderr
    )
    assert not docker.calls


def test_detect_does_not_write_profile_for_unconfirmed_target(project: Path) -> None:
    from test_repair import OBSERVATION

    docker = FakeDocker(observation={**OBSERVATION, "machine": "x86_64"})
    output = project.parent / "profile.json"
    result = runner.invoke(
        cli.app,
        ["detect", "--target", "linux/arm64", "--output", str(output)],
        obj=JobService(executor=docker, index=FakeIndex()),
    )
    assert (
        result.exit_code == 3 and "Execution environment unavailable." in result.stderr
    )
    assert docker.calls and not output.exists()


@pytest.mark.parametrize(
    "problem",
    ["execution", "evidence-hash", "future", "boundary", "expired", "oldest-valid"],
)
def test_saved_profile_integrity_and_future_boundary_precede_execution(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    from reproproof.jobs import _profile_digest

    now = datetime(2026, 12, 19, 12, tzinfo=UTC)

    class Clock:
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return now

    monkeypatch.setattr("reproproof.jobs.datetime", Clock)
    docker = FakeDocker(baseline=CommandResult(0))
    service = JobService(executor=docker, index=FakeIndex())
    file = project.parent / "profile.json"
    saved = service.detect("linux/arm64", file)
    data = saved.model_dump(mode="json")
    if problem == "execution":
        data["profile"]["execution"] = "emulated"
    elif problem == "evidence-hash":
        data["profile"]["provenance"][0]["sha256"] = "f" * 64
    elif problem in ("future", "expired", "oldest-valid"):
        offsets = {
            "future": timedelta(microseconds=1),
            "expired": -timedelta(hours=24, microseconds=1),
            "oldest-valid": -timedelta(hours=24),
        }
        captured = now + offsets[problem]
        data["generated_utc"] = captured.isoformat()
        data["profile_sha256"] = _profile_digest(saved.image, captured, saved.profile)
    file.write_text(json.dumps(data))
    docker.calls.clear()
    args = repair_args(project, project.parent / "new") + ["--profile", str(file)]
    result = runner.invoke(cli.app, args, obj=service)
    if problem in ("boundary", "oldest-valid"):
        assert result.exit_code == 0 and docker.calls
    else:
        assert result.exit_code == 2 and not docker.calls
        assert (
            "stale" if problem in ("future", "expired") else "checksum"
        ) in result.stderr


@pytest.mark.parametrize("change", ["confirmation", "confirmation-target", "image"])
def test_rechecks_confirming_evidence_even_when_profile_checksum_is_valid(
    project: Path, change: str
) -> None:
    from reproproof.contracts import EnvironmentProfile
    from reproproof.jobs import _profile_digest

    docker = FakeDocker(baseline=CommandResult(0))
    service = JobService(executor=docker, index=FakeIndex())
    profile_path = project.parent / "profile.json"
    saved = service.detect("linux/arm64", profile_path)
    document = saved.profile.model_dump(mode="json")
    evidence = document["provenance"][0]
    if change == "confirmation":
        evidence["verdict"] = "inconclusive"
    elif change == "confirmation-target":
        evidence["target"]["abi"] = "different-abi"
    else:
        ref = json.loads(evidence["reference"])
        ref["image"] = "python@sha256:" + "f" * 64
        evidence["reference"] = json.dumps(ref, sort_keys=True)
    changed = EnvironmentProfile.model_validate_json(json.dumps(document))
    profile_path.write_text(
        saved.model_copy(
            update={
                "profile": changed,
                "profile_sha256": _profile_digest(
                    saved.image, saved.generated_utc, changed
                ),
            }
        ).model_dump_json(),
        encoding="utf-8",
    )
    docker.calls.clear()
    response = runner.invoke(
        cli.app,
        repair_args(project, project.parent / "new") + ["--profile", str(profile_path)],
        obj=service,
    )
    assert response.exit_code == 2 and not docker.calls
    assert (
        "inconsistent image evidence" if change == "image" else "inconsistent saved"
    ) in response.stderr


@pytest.mark.parametrize("command", ["analyse", "repair"])
@pytest.mark.parametrize(
    ("files", "secret_file"),
    [
        ({}, MANIFEST),
        ({MANIFEST: "-r included.txt"}, "included.txt"),
        ({MANIFEST: "-c limits.txt"}, "limits.txt"),
        ({MANIFEST: '--requirement="included file.txt"'}, "included file.txt"),
        ({MANIFEST: "--constraint=limits.txt"}, "limits.txt"),
        ({MANIFEST: "-r a/b.txt", "a/b.txt": "-r c.txt"}, "a/c.txt"),
        ({MANIFEST: "--requi\\\nrement included.txt"}, "included.txt"),
        ({MANIFEST: "-rincluded.txt \\"}, "included.txt"),
        (
            {MANIFEST: "-r loop.txt", "loop.txt": "-r requirements.txt\n-r secret.txt"},
            "secret.txt",
        ),
    ],
    ids=[
        "manifest",
        "requirement",
        "constraint",
        "long-requirement",
        "long-constraint",
        "relative-nested",
        "continuation",
        "eof-continuation",
        "cycle-then-secret",
    ],
)
def test_refuses_manifest_credentials_before_running_or_probing(
    project: Path, command: str, files: dict[str, str], secret_file: str
) -> None:
    secret = "synthetic-index-secret"
    content = f"--index-url https://user:{secret}@host.invalid/\n"
    for name in files.keys() | {secret_file}:
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        value = "sample-widget==2.0\n" if name == MANIFEST else ""
        value += content if name == secret_file else files[name]
        path.write_text(value, encoding="utf-8")
    output = project.parent / "result"
    docker, index = FakeDocker("2.1"), FakeIndex()
    response = runner.invoke(
        cli.app,
        [command, *repair_args(project, output)[1:], "--json"],
        obj=JobService(executor=docker, index=index),
    )
    assert response.exit_code == 3 and not docker.calls and not index.calls
    report = json.loads(response.stdout)
    assert report["outcome"] == report["state"] == "unavailable"
    assert report["reason"] == f"Credential-shaped source file: {secret_file}"
    assert not report["attempts"] and not (output / ARCHIVE).exists()
    assert secret_file in response.stderr and secret not in response.output
    for path in output.iterdir():
        assert secret not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("query", ["?token=", "?format=wheel&password="])
def test_repair_refuses_a_secret_query_in_a_direct_url(
    project: Path, query: str
) -> None:
    secret = "synthetic-direct-url-secret"
    (project / MANIFEST).write_text(
        "sample-widget==2.0\n"
        f"sample-wheel @ https://host.invalid/path/token=1.0.whl{query}{secret}\n",
        encoding="utf-8",
    )
    output = project.parent / "result"
    docker, index = FakeDocker("2.1"), FakeIndex()
    response = runner.invoke(
        cli.app,
        repair_args(project, output) + ["--json"],
        obj=JobService(executor=docker, index=index),
    )
    assert response.exit_code == 3 and not docker.calls and not index.calls
    report = json.loads(response.stdout)
    assert report["outcome"] == "unavailable"
    assert report["reason"] == f"Credential-shaped source file: {MANIFEST}"
    assert secret not in response.output and not (output / ARCHIVE).exists()
    for path in output.iterdir():
        assert secret not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("command", ["analyse", "repair"])
@pytest.mark.parametrize("link_kind", ["symlink", "junction"])
def test_linked_requirements_include_refused_during_acquisition(
    project: Path, command: str, link_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    linked_dir = project / "linked"
    linked_dir.mkdir()
    (linked_dir / "extra.txt").write_text("sample-other==1.0\n", encoding="utf-8")
    (project / MANIFEST).write_text(
        "sample-widget==2.0\n-r linked/extra.txt\n", encoding="utf-8"
    )
    original = Path.lstat

    def lstat(path: Path) -> Any:
        if path == linked_dir:
            # Exercise both stat shapes without depending on Windows link privileges.
            return SimpleNamespace(
                st_mode=stat.S_IFLNK if link_kind == "symlink" else stat.S_IFDIR,
                st_file_attributes=(
                    stat.FILE_ATTRIBUTE_REPARSE_POINT if link_kind == "junction" else 0
                ),
            )
        return original(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    output = project.parent / "result"
    docker, index = FakeDocker("2.1"), FakeIndex()
    response = runner.invoke(
        cli.app,
        [command, *repair_args(project, output)[1:], "--json"],
        obj=JobService(executor=docker, index=index),
    )
    assert response.exit_code == 2 and not docker.calls and not index.calls
    assert "Source link or junction: linked" in response.stderr
    assert not output.exists()


@pytest.mark.parametrize("command", ["analyse", "repair"])
@pytest.mark.parametrize(
    "layout", ["cycle", "missing", "depth-eight", "depth-nine", "escape", "remote"]
)
def test_requirements_include_bounds_before_running(
    project: Path, command: str, layout: str
) -> None:
    if layout == "cycle":
        directive = "-r loop.txt\n"
        (project / "loop.txt").write_text("-c ./requirements.txt\n", encoding="utf-8")
    elif layout == "missing":
        directive = "-r missing.txt\n"
    elif layout == "escape":
        directive = "-r ../outside.txt\n"
    elif layout == "remote":
        directive = "-r https://example.invalid/dependencies.txt\n"
    else:
        directive = "-r level1.txt\n"
        depth = 8 if layout == "depth-eight" else 9
        for level in range(1, depth + 1):
            (project / f"level{level}.txt").write_text(
                f"-r level{level + 1}.txt\n" if level < depth else "",
                encoding="utf-8",
            )
    (project / MANIFEST).write_text(
        "sample-widget==2.0\n" + directive, encoding="utf-8"
    )
    output = project.parent / "result"
    docker, index = FakeDocker(baseline=CommandResult(0)), FakeIndex()
    response = runner.invoke(
        cli.app,
        [command, *repair_args(project, output)[1:], "--json"],
        obj=JobService(executor=docker, index=index),
    )
    assert not index.calls
    report = json.loads(response.stdout)
    expected = {
        "depth-nine": "Requirements include depth exceeds 8: level9.txt",
        "escape": "Requirements include leaves the project",
        "remote": "Unsafe requirements include",
    }.get(layout)
    if expected:
        assert response.exit_code == 3 and not docker.calls
        assert report["outcome"] == "unavailable" and expected in report["reason"]
    else:
        assert response.exit_code == 0 and docker.calls
        assert report["outcome"] == "compatible"


@pytest.mark.parametrize("escapes", [False, True])
def test_cli_cancelled_and_escaped_interrupt_both_exit_130(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    escapes: bool,
) -> None:
    output = project.parent / "output"
    docker = FakeDocker()

    def interrupt(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] == "exec":
            raise KeyboardInterrupt
        return docker(argv, timeout=timeout, output_limit=output_limit)

    service = JobService(executor=interrupt, index=FakeIndex())
    if escapes:

        def run(job_id: str) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(service, "run", run)
    response = runner.invoke(
        cli.app, repair_args(project, output) + ["--json"], obj=service
    )
    assert response.exit_code == 130
    if escapes:
        assert not output.exists() and not response.stdout
    else:
        assert json.loads(response.stdout)["outcome"] == "cancelled"


@pytest.mark.parametrize("phase", ["execution", "publication", "report-validation"])
def test_cli_internal_error_is_short_and_only_reports_existing_results(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    from reproproof import jobs

    output = project.parent / "result"
    docker = FakeDocker("2.1")
    publish = jobs.publish_report

    def execute(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if phase == "execution" and argv[1] == "exec":
            raise RuntimeError("synthetic internal details")
        return docker(argv, timeout=timeout, output_limit=output_limit)

    def fail_publish(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("repaired") is not None:
            if phase == "report-validation":
                from reproproof.job_output import JobReport

                JobReport.model_validate({})
            raise RuntimeError("synthetic internal details")
        return publish(*args, **kwargs)

    if phase != "execution":
        monkeypatch.setattr(jobs, "publish_report", fail_publish)
    response = runner.invoke(
        cli.app,
        repair_args(project, output),
        obj=JobService(executor=execute, index=FakeIndex()),
    )
    assert response.exit_code == 4 and "Internal error." in response.stderr
    assert (
        "synthetic internal details" not in response.output
        and "Traceback" not in response.output
    )
    assert not (output / ARCHIVE).exists()
    assert (output / "report.json").is_file() == (phase != "execution")
    if phase != "execution":
        report = json.loads((output / "report.json").read_bytes())
        assert report["outcome"] == "internal_error" and report["state"] == "failure"
        assert report["reason"] == "Internal error."
        assert report["result"]["execution"]["state"] == "success"
        assert report["result"]["verified"] is False
