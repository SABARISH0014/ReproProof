import hashlib
import importlib
import json
import os
import random
import stat
import subprocess
import sys
import tracemalloc
from collections import deque
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import UUID

import pytest

from reproproof import execution
from reproproof.acquisition import acquire_local
from reproproof.adapters.python import PythonAdapter
from reproproof.classifier import FailureClassification, _unknown, classify
from reproproof.contracts import JobState, RepairResult, TargetSpec
from reproproof.environment import CLEANUP_TIMEOUT, CommandResult, probe_target
from reproproof.execution import (
    ORACLE_CHILD,
    STEP_OUTPUT_LIMIT,
    InstallPolicy,
    ProjectContainer,
    Step,
    oracle_argv,
    project_container,
    step_subprocess_executor,
)
from reproproof.python_candidates import (
    CandidateRefused,
    propose_candidates,
    select_versions,
)
from reproproof.python_index import (
    INDEX_TIMEOUT,
    Distribution,
    IndexErrorResponse,
    Release,
)
from reproproof.repair import Attempt, SuppliedValidation, repair_project
from scripts.repair_python import CaseInputError, case_settings, main

IMAGE = "python@sha256:" + "b" * 64
TARGET = TargetSpec(os="linux", cpu="arm64", runtime="python 3.12", abi="any")
MANIFEST = "requirements.txt"
FAILED = CommandResult(
    1,
    stderr=(
        b"ERROR: Could not find a version that satisfies the requirement sample-widget==2.0 (from versions: 2.1, 2.2)\n"
        b"ERROR: No matching distribution found for sample-widget==2.0"
    ),
)
NO_VERSIONS = CommandResult(1, stderr=FAILED.stderr.replace(b"2.1, 2.2", b"none"))
CHECK_FILE = b"raise SystemExit(3)\n"
PINS = ("2.1", "2.2", "2.3", "2.4")
OBSERVATION = {
    "machine": "aarch64",
    "uname": {
        "system": "Linux",
        "release": "test",
        "version": "test",
        "machine": "aarch64",
    },
    "implementation": "CPython",
    "version_info": [3, 12, 1, "final", 0],
    "pointer_bits": 64,
    "soabi": "cpython-312-aarch64-linux-gnu",
    "ext_suffix": ".cpython-312-aarch64-linux-gnu.so",
    "libc": {"name": "glibc", "version": "2.36"},
    "platform_tags": ["linux_aarch64"],
}


def release(
    version: str, tag: str = "py3-none-any", *, yanked: bool = False
) -> Release:
    return Release(
        version, (Distribution(f"sample_widget-{version}-{tag}.whl", yanked),)
    )


class FakeIndex:
    def __init__(self) -> None:
        self.calls: list[tuple[str, float]] = []

    def releases(
        self, package: str, *, timeout: float = INDEX_TIMEOUT
    ) -> tuple[Release, ...]:
        self.calls.append((package, timeout))
        return tuple(release(pin) for pin in reversed(PINS))


class FakeDocker:
    def __init__(
        self,
        passing: str | None = None,
        *,
        baseline: CommandResult = FAILED,
        fail_confirmation: bool = False,
        candidate_results: dict[str, CommandResult | OSError] | None = None,
        observation: dict[str, object] | None = None,
        host_arch: str = "aarch64",
        oracle_results: Sequence[CommandResult | OSError] = (),
    ):
        self.passing = passing
        self.baseline = baseline
        self.fail_confirmation = fail_confirmation
        self.candidate_results = candidate_results or {}
        self.observation = OBSERVATION if observation is None else observation
        self.host_arch = host_arch
        self.oracle_results = deque(oracle_results)
        self.oracle_runs: list[tuple[str, Path, bytes]] = []
        self.calls: list[tuple[tuple[str, ...], float, int]] = []
        self.installs: list[str] = []
        self.workspaces: list[Path] = []
        self.tests: list[Path] = []
        self.containers: dict[str, Path] = {}
        self.installed: set[str] = set()

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        self.calls.append((tuple(argv), timeout, output_limit))
        if argv[1] == "image":
            return CommandResult(0, b"null")
        if argv[1] == "version":
            return CommandResult(0, f"linux/{self.host_arch}".encode())
        if argv[1] == "rm":
            self.containers.pop(argv[3])
            self.installed.discard(argv[3])
            return CommandResult(0, argv[3].encode())
        if argv[1] == "run":
            if "--mount" not in argv:
                return CommandResult(0, json.dumps(self.observation).encode())
            mount = argv[argv.index("--mount") + 1]
            name = argv[argv.index("--name") + 1]
            assert name not in self.containers
            self.containers[name] = Path(
                mount.removeprefix("type=bind,source=").removesuffix(",target=/work")
            )
            return CommandResult(0)
        assert argv[1] == "exec"
        name = argv[2]
        project = self.containers[name]
        if tuple(argv[3:]) == ("python", "-m", "pytest"):
            assert name in self.installed
            self.tests.append(project)
            return CommandResult(0)
        if (
            argv[3] == "python"
            and "-c" in argv[4:]
            and "/.reproproof-oracle-" in argv[-1]
        ):
            assert name in self.installed
            staged = project / argv[-1].removeprefix("/work/")
            assert not staged.stat().st_mode & stat.S_IWUSR
            self.oracle_runs.append((name, staged, staged.read_bytes()))
            result = self.oracle_results.popleft()
            if isinstance(result, OSError):
                raise result
            return result
        assert tuple(argv[3:8]) == ("python", "-m", "pip", "install", "--user")
        assert not list(project.glob(".reproproof-oracle-*"))
        self.workspaces.append(project)
        marker = project / "run-marker"
        assert not marker.exists()
        marker.touch()
        pin = (
            (project / MANIFEST).read_text().splitlines()[0].partition("==")[2].strip()
        )
        self.installs.append(pin)
        if pin in ("2.0", ""):
            if self.baseline.exit_code == 0:
                self.installed.add(name)
            return self.baseline
        if pin in self.candidate_results:
            outcome = self.candidate_results[pin]
            if isinstance(outcome, OSError):
                raise outcome
            if outcome.exit_code == 0:
                self.installed.add(name)
            return outcome
        if pin == self.passing and not (
            self.fail_confirmation and self.installs.count(pin) > 1
        ):
            self.installed.add(name)
            return CommandResult(0)
        return FAILED


@pytest.fixture
def source(tmp_path: Path) -> Path:
    project = tmp_path / "source"
    project.mkdir()
    (project / MANIFEST).write_bytes(b"sample-widget==2.0\n")
    return project


@pytest.mark.parametrize("number", (1, 2, 3))
def test_repaired_with_fresh_confirmation(source: Path, number: int) -> None:
    pin = PINS[number - 1]
    docker, index = FakeDocker(pin), FakeIndex()
    output = source.parent / "output"
    verified = repair_project(
        source, TARGET, IMAGE, (MANIFEST,), output, executor=docker, index=index
    )
    assert (verified.outcome, verified.reason) == (
        "repaired",
        "no project tests; install-only validation",
    )
    # Without a supplied oracle this is a limited repair.
    assert not verified.result.verified
    assert verified.repair_validation == "limited"
    assert (
        RepairResult.model_validate_json(verified.result.model_dump_json())
        == verified.result
    )
    assert docker.installs == ["2.0", *PINS[:number], pin]
    assert len(set(docker.workspaces)) == number + 2
    assert all(path != source and not path.exists() for path in docker.workspaces)
    assert index.calls == [("sample-widget", 15)]
    assert (source / MANIFEST).read_bytes() == b"sample-widget==2.0\n"
    assert list((output / "project").iterdir()) == [output / "project" / MANIFEST]
    assert (
        output / "project" / MANIFEST
    ).read_bytes() == f"sample-widget=={pin}\n".encode()
    assert f"+sample-widget=={pin}\n" in (output / "dependency.diff").read_text()


@pytest.mark.parametrize(
    ("baseline", "passing", "fail_confirmation", "outcome", "attempt_count"),
    [
        (CommandResult(0), None, False, "compatible", 1),
        (FAILED, None, False, "not_repaired", 4),
        (FAILED, "2.1", True, "not_repaired", 3),
        (
            CommandResult(125, stderr=b"Docker daemon unavailable"),
            None,
            False,
            "unavailable",
            1,
        ),
        (CommandResult(None, interruption="timeout"), None, False, "unavailable", 1),
    ],
)
def test_nonrepair_outcomes(
    source: Path,
    baseline: CommandResult,
    passing: str | None,
    fail_confirmation: bool,
    outcome: str,
    attempt_count: int,
) -> None:
    index = FakeIndex()
    docker = FakeDocker(passing, baseline=baseline, fail_confirmation=fail_confirmation)
    output = source.parent / "never-published"
    report = repair_project(
        source, TARGET, IMAGE, (MANIFEST,), output, executor=docker, index=index
    )
    assert report.outcome == outcome
    assert len(report.attempts) == attempt_count
    assert not report.result.verified and not output.exists()
    assert (
        RepairResult.model_validate_json(report.result.model_dump_json())
        == report.result
    )
    assert len(index.calls) == (1 if outcome == "not_repaired" else 0)
    if outcome == "unavailable":
        assert report.result.execution.state == JobState.UNAVAILABLE
        assert report.attempts[-1].exit_code is None
    if baseline.interruption == "timeout":
        assert docker.calls[-1][0][:2] == ("docker", "rm")


def test_cli_runs_declared_tests_in_both_copies(
    source: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (source / "pytest.ini").touch()
    docker = FakeDocker("2.1")
    output = source.parent / "output"
    args = [
        "--project",
        str(source),
        "--platform",
        "linux/arm64",
        "--image",
        IMAGE,
        "--output-dir",
        str(output),
    ]
    assert main([*args, "--allow", MANIFEST], executor=docker, index=FakeIndex()) == 0
    value = json.loads(capsys.readouterr().out)
    assert value["outcome"] == "repaired" and not value["result"]["verified"]
    assert docker.tests == docker.workspaces[1:]
    starts = [argv for argv, _, _ in docker.calls if "--detach" in argv]
    names = [argv[argv.index("--name") + 1] for argv in starts]
    assert len(set(names)) == len(starts) == 3
    assert [
        argv[3] for argv, _, _ in docker.calls if argv[:2] == ("docker", "rm")
    ] == names
    assert not docker.containers and not docker.installed
    assert all(
        "project tests" in check["name"]
        for check in value["result"]["validation"]["tests"]
    )
    args[-1] = str(source.parent / "unused")
    assert main(args, executor=FakeDocker(), index=FakeIndex()) == 1
    assert json.loads(capsys.readouterr().out)["outcome"] == "not_repaired"


def test_step_arguments(source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("reproproof.execution.uuid4", lambda: UUID(int=2))
    copy = acquire_local(source)
    calls = []

    def execute(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        calls.append(tuple(argv))
        if argv[1] == "rm":
            assert timeout == 5 and output_limit == 16 * 1024
        else:
            assert 0 < timeout <= 8 and output_limit == STEP_OUTPUT_LIMIT
        return CommandResult(0)

    try:
        with project_container(
            execute, IMAGE, TARGET, copy, timeout=8, lifetime=60
        ) as container:
            install = ("python", "-m", "pip", "install", "-r", MANIFEST)
            assert container.run_step("install", install, timeout=8).exit_code == 0
            assert (
                container.run_step(
                    "build", ("python", "-m", "build"), timeout=8
                ).exit_code
                == 0
            )
            assert (
                container.run_step(
                    "test", ("python", "-m", "pytest"), timeout=8
                ).exit_code
                == 0
            )
    finally:
        copy.cleanup()
    uid = getattr(os, "getuid", lambda: 0)() or 65532
    gid = getattr(os, "getgid", lambda: 0)() or 65532
    name = f"reproproof-step-{UUID(int=2).hex}"
    assert calls == [
        (
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--name",
            name,
            "--platform",
            "linux/arm64",
            "--network",
            "bridge",
            "--memory",
            "2g",
            "--memory-swap",
            "2g",
            "--cpus",
            "2",
            "--pids-limit",
            "256",
            "--cap-drop=ALL",
            "--security-opt",
            "no-new-privileges",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,exec,nosuid,nodev,size=512m,mode=1777",
            "--detach",
            "--user",
            f"{uid}:{gid}",
            "--mount",
            f"type=bind,source={copy.workspace},target=/work",
            "--workdir",
            "/work",
            "--env",
            "HOME=/tmp",
            "--env",
            "TMPDIR=/tmp",
            "--env",
            "PYTHONUSERBASE=/tmp/reproproof-user",
            "--env",
            "PYTHONNOUSERSITE=",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--env",
            "PATH=/tmp/reproproof-user/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "--env",
            "PIP_CONFIG_FILE=/dev/null",
            "--env",
            "PIP_DISABLE_PIP_VERSION_CHECK=1",
            "--env",
            "PIP_NO_CACHE_DIR=1",
            "--env",
            "PYTEST_ADDOPTS=-o cache_dir=/tmp/reproproof-pytest-cache",
            "--entrypoint",
            "python",
            IMAGE,
            "-I",
            "-B",
            "-c",
            "import sys, time; time.sleep(float(sys.argv[1]))",
            "60",
        ),
        (
            "docker",
            "exec",
            name,
            "python",
            "-m",
            "pip",
            "install",
            "--user",
            "--only-binary=:all:",
            "-r",
            MANIFEST,
        ),
        ("docker", "network", "disconnect", "bridge", name),
        ("docker", "exec", name, "python", "-m", "build"),
        ("docker", "network", "connect", "bridge", name),
        ("docker", "exec", name, "python", "-m", "pytest"),
        ("docker", "rm", "--force", name),
    ]


@pytest.mark.parametrize(
    ("cpu", "arch"),
    [
        ("arm64", "aarch64"),
        ("amd64", "x86_64"),
        ("ppc64le", "ppc64le"),
        ("riscv64", "riscv64"),
        ("s390x", "s390x"),
    ],
)
def test_candidate_filters_and_order(cpu: str, arch: str) -> None:
    releases = (
        release("2.0.0"),
        release("2.0.1", "cp313-cp313-linux_" + arch),
        release("2.0.2", yanked=True),
        release("2.0.3rc1"),
        release("2.0.3.dev1"),
        release("2.0.3", "cp312-cp312-win_" + arch),
        release("2.0.4", "cp310-abi3-linux_" + arch),
        release("2.0.5", "cp312-cp312-linux_" + arch),
        release("1.9"),
        Release("2.0.6", (Distribution("sample_widget-2.0.6.tar.gz"),)),
        release("2.1"),
    )
    target = TargetSpec(os="linux", cpu=cpu, runtime="python 3.12", abi="any")
    assert select_versions(releases, "2.0", target) == ("2.0.4", "2.0.5", "2.0.6")


def test_pin_edit_preserves_physical_line(source: Path) -> None:
    original = b"\xef\xbb\xbfsample-widget[extra]==2.0 ; python_version > '3' # pinned\r\nsecond==3\r\n"
    (source / MANIFEST).write_bytes(original)
    adapter = PythonAdapter()
    manifest = adapter.detect(source)
    assert manifest is not None
    parsed = adapter.parse(source, manifest)
    classification = classify(FAILED.stderr, "python")
    index = FakeIndex()
    with pytest.raises(CandidateRefused, match="allowlist"):
        propose_candidates(source, parsed, classification, TARGET, (), index, timeout=5)
    assert not index.calls
    candidates = propose_candidates(
        source, parsed, classification, TARGET, (MANIFEST,), index, timeout=5
    )
    assert len(candidates) == 3
    for candidate, pin in zip(candidates, PINS[:3], strict=True):
        replacement = candidate.edits[0].replacement
        assert replacement is not None and replacement.encode() == original.replace(
            b"2.0", pin.encode()
        )


def test_refuses_unsupported_and_runtime_without_explicit_pin(source: Path) -> None:
    index = FakeIndex()
    unsupported = b"sample-widget @ https://example.invalid/sample.whl\n"
    (source / MANIFEST).write_bytes(unsupported)
    adapter = PythonAdapter()
    manifest = adapter.detect(source)
    assert manifest is not None
    parsed = adapter.parse(source, manifest)
    assert parsed.unsupported and not parsed.graph.dependencies
    with pytest.raises(CandidateRefused, match="supported requirement"):
        propose_candidates(
            source,
            parsed,
            classify(FAILED.stderr, "python"),
            TARGET,
            (MANIFEST,),
            index,
            timeout=5,
        )
    (source / MANIFEST).write_bytes(b"sample-widget==2.0\n")
    runtime = FailureClassification(
        "runtime", "high", "synthetic", "different==2.0", "sample-widget"
    )
    with pytest.raises(CandidateRefused, match="both the package and current pin"):
        propose_candidates(
            source,
            adapter.parse(source, manifest),
            runtime,
            TARGET,
            (MANIFEST,),
            index,
            timeout=5,
        )
    assert not index.calls


def test_platform_evidence_names_wheel_distribution() -> None:
    diagnosis = classify(
        b"ERROR: sample_widget-2.0-cp312-cp312-win_amd64.whl is not a supported wheel on this platform",
        "python",
    )
    assert (diagnosis.category, diagnosis.package) == ("platform", "sample-widget")


def test_diff_preserves_a_pin_without_a_final_newline(source: Path) -> None:
    (source / MANIFEST).write_bytes(b"sample-widget==2.0")
    output = source.parent / "output"
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        output,
        executor=FakeDocker("2.1"),
        index=FakeIndex(),
    )
    assert report.outcome == "repaired"
    assert (output / "project" / MANIFEST).read_bytes() == b"sample-widget==2.1"
    assert (
        (output / "dependency.diff")
        .read_bytes()
        .endswith(
            b"-sample-widget==2.0\n\\ No newline at end of file\n"
            b"+sample-widget==2.1\n\\ No newline at end of file\n"
        )
    )


def test_step_drains_large_logs_and_classifies_failure(source: Path) -> None:
    script = (
        "import sys\n"
        "for stream in (sys.stdout.buffer, sys.stderr.buffer):\n"
        "    for _ in range(80): stream.write(b'old output\\n' * 4096)\n"
        f"sys.stderr.buffer.write({FAILED.stderr!r})\n"
        "raise SystemExit(1)\n"
    )
    tracemalloc.start()
    try:
        result = step_subprocess_executor(
            (sys.executable, "-c", script), timeout=20, output_limit=STEP_OUTPUT_LIMIT
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result.exit_code == 1 and result.interruption is None
    assert len(result.stdout) == len(result.stderr) == 256 * 1024
    assert result.stderr.endswith(FAILED.stderr)
    assert peak < 2 * 1024 * 1024
    docker = FakeDocker("2.1", baseline=result)
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=docker,
        index=FakeIndex(),
    )
    assert report.outcome == "repaired"
    diagnosis = report.attempts[0].classification
    assert diagnosis is not None and diagnosis.category == "version"


def test_cli_routes_probe_and_project_steps_to_separate_capture_modes(
    source: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    docker = FakeDocker(baseline=CommandResult(0))

    def probe(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        assert "--mount" not in argv
        assert timeout == 30 and output_limit == 16 * 1024
        return docker(argv, timeout=timeout, output_limit=output_limit)

    def step(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        assert argv[1] in ("run", "exec", "rm")
        assert output_limit == (16 * 1024 if argv[1] == "rm" else 256 * 1024)
        return docker(argv, timeout=timeout, output_limit=output_limit)

    monkeypatch.setattr("scripts.repair_python.subprocess_executor", probe)
    monkeypatch.setattr("reproproof.repair.subprocess_executor", probe)
    monkeypatch.setattr("reproproof.repair.step_subprocess_executor", step)
    args = [
        "--project",
        str(source),
        "--platform",
        "linux/arm64",
        "--image",
        IMAGE,
        "--output-dir",
        str(source.parent / "output"),
    ]
    assert main(args, index=FakeIndex()) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "compatible"


def test_attempt_startup_timeout_cleans_up_without_executing_install(
    source: Path,
) -> None:
    docker = FakeDocker()
    index = FakeIndex()

    def executor(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        result = docker(argv, timeout=timeout, output_limit=output_limit)
        if "--detach" in argv:
            return CommandResult(None, interruption="timeout")
        return result

    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=executor,
        index=index,
    )
    assert (
        report.outcome == "unavailable" and report.attempts[0].interruption == "timeout"
    )
    assert not docker.installs and not index.calls and not docker.containers
    assert docker.calls[-1][0][:2] == ("docker", "rm")


def test_attempt_records_unconfirmed_container_cleanup(source: Path) -> None:
    docker = FakeDocker(baseline=CommandResult(0))

    def executor(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] == "rm":
            return CommandResult(1)
        return docker(argv, timeout=timeout, output_limit=output_limit)

    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=executor,
        index=FakeIndex(),
    )
    assert report.outcome == "compatible"
    assert "Docker cleanup was not confirmed" in report.attempts[0].logs


TIMEOUT = CommandResult(None, stderr=FAILED.stderr, interruption="timeout")


@pytest.mark.parametrize(
    ("simulated", "passing", "expected", "pins"),
    [
        ({"2.1": TIMEOUT}, "2.2", "repaired", ["2.1", "2.2", "2.2"]),
        (dict.fromkeys(PINS[:3], TIMEOUT), None, "unavailable", list(PINS[:3])),
        ({"2.1": TIMEOUT, "2.3": TIMEOUT}, None, "not_repaired", list(PINS[:3])),
        ({"2.1": FileNotFoundError()}, None, "unavailable", ["2.1"]),
        (
            {"2.1": CommandResult(125, stderr=b"Cannot connect to the Docker daemon")},
            None,
            "unavailable",
            ["2.1"],
        ),
    ],
)
def test_candidate_interruptions(
    source: Path,
    simulated: dict[str, CommandResult | OSError],
    passing: str | None,
    expected: str,
    pins: list[str],
) -> None:
    docker = FakeDocker(passing, candidate_results=simulated)
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=docker,
        index=FakeIndex(),
    )
    assert report.outcome == expected and docker.installs == ["2.0", *pins]
    assert report.attempts[1].state == JobState.UNAVAILABLE
    assert report.attempts[1].exit_code is None and report.attempts[1].interruption
    diagnosis = report.attempts[1].classification
    assert diagnosis is not None and diagnosis.category == "unknown"
    assert diagnosis.rule_id.startswith("execution.")
    assert (
        RepairResult.model_validate_json(report.result.model_dump_json())
        == report.result
    )
    if expected == "not_repaired":
        assert report.result.execution.exit_code == 1
        contradictions = [
            item.reference
            for item in report.result.evidence
            if item.verdict == "contradicts"
        ]
        assert len(contradictions) == 1
        assert "pin-2 (exit 1" in contradictions[0]
        assert "pin-1" not in contradictions[0] and "pin-3" not in contradictions[0]


@pytest.mark.parametrize(
    "scenario", ["unclassified", "transitive", "credential", "budget"]
)
def test_no_contradiction_without_a_failed_candidate(
    source: Path, scenario: str
) -> None:
    if scenario == "transitive":
        (source / MANIFEST).write_text("different-widget==2.0\n")
    if scenario == "credential":
        (source / MANIFEST).write_bytes(
            b"sample-widget==2.0\n# password=synthetic-private-value\n"
        )
    docker = FakeDocker(
        baseline=CommandResult(1, stderr=b"build did not complete")
        if scenario == "unclassified"
        else FAILED
    )
    index = FakeIndex()
    tick = 0.0

    def execute(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        nonlocal tick
        result = docker(argv, timeout=timeout, output_limit=output_limit)
        if scenario == "budget" and tuple(argv[:2]) == ("docker", "exec"):
            tick = 600
        return result

    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=execute,
        index=index,
        clock=lambda: tick,
    )
    assert report.outcome == (
        "unavailable" if scenario == "budget" else "not_repaired"
    ) and [attempt.label for attempt in report.attempts] == ["baseline"]
    assert not any(item.verdict == "contradicts" for item in report.result.evidence)
    assert bool(index.calls) == (scenario == "credential")
    if scenario == "credential":
        assert (
            "credential-shaped" in report.reason
            and "synthetic-private-value" not in report.result.model_dump_json()
        )
    assert (
        RepairResult.model_validate_json(report.result.model_dump_json())
        == report.result
    )


def test_timeout_diagnostic_takes_priority_over_dependency_failure(
    source: Path,
) -> None:
    docker = FakeDocker(
        baseline=CommandResult(
            1, stderr=FAILED.stderr + b"\nERROR: request timed out\n"
        )
    )
    index = FakeIndex()
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=docker,
        index=index,
    )
    assert report.outcome == "unavailable" and report.attempts[0].exit_code is None
    assert report.attempts[0].interruption == "execution.timeout"
    assert not index.calls


@pytest.mark.parametrize("inside", [True, False])
def test_invalid_output_location_fails_before_probe(source: Path, inside: bool) -> None:
    output = source / "future" if inside else source.parent / "existing"
    if not inside:
        output.mkdir()
    docker = FakeDocker()
    with pytest.raises(
        ValueError if inside else FileExistsError,
        match="outside" if inside else "already exists",
    ):
        repair_project(
            source,
            TARGET,
            IMAGE,
            (MANIFEST,),
            output,
            executor=docker,
            index=FakeIndex(),
        )
    assert not docker.calls


def test_mismatched_probe_prevents_execution(source: Path) -> None:
    docker = FakeDocker(
        baseline=CommandResult(0), observation={**OBSERVATION, "machine": "x86_64"}
    )
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=docker,
        index=FakeIndex(),
    )
    assert report.outcome == "unavailable" and "did not confirm" in report.reason
    assert not docker.installs and not report.attempts


@pytest.mark.parametrize("character", [",", "\n", "\r"])
def test_step_rejects_ambiguous_mount_path(
    source: Path, character: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = acquire_local(source)
    try:
        fake_path = copy.workspace / f"bad{character}path"
        with monkeypatch.context() as patch:
            patch.setattr(Path, "is_dir", lambda self: True)
            patch.setattr(Path, "is_symlink", lambda self: False)
            patch.setattr(Path, "is_junction", lambda self: False)
            docker = FakeDocker()
            with (
                pytest.raises(ValueError, match="unsafe for a Docker mount"),
                project_container(
                    docker,
                    IMAGE,
                    TARGET,
                    replace(copy, workspace=fake_path),
                    timeout=1,
                    lifetime=1,
                ),
            ):
                pytest.fail("Invalid mount reached container startup")
            assert not docker.calls
    finally:
        copy.cleanup()


@pytest.mark.parametrize("family", ["glibc", "musl"])
def test_platform_candidates_use_libc_and_prefer_wheels(family: str) -> None:
    observation = {
        **OBSERVATION,
        "libc": {"name": family, "version": "2.36" if family == "glibc" else "1.2.4"},
    }
    profile = probe_target(FakeDocker(observation=observation), IMAGE, TARGET)
    releases = (
        Release("2.1", (Distribution("sample_widget-2.1.tar.gz"),)),
        release("2.2", "cp312-cp312-manylinux_2_37_aarch64"),
        release("2.3", "cp312-cp312-musllinux_1_2_aarch64"),
        release("2.4", "cp312-cp312-manylinux_2_36_aarch64"),
        release("2.5", "cp312-cp312-musllinux_1_3_aarch64"),
    )
    wheel_version = "2.4" if family == "glibc" else "2.3"
    assert select_versions(
        releases, "2.0", TARGET, profile=profile, platform_failure=True
    ) == (wheel_version, "2.1")
    assert select_versions(releases, "2.0", TARGET, profile=profile) == (
        "2.1",
        wheel_version,
    )


def test_requires_python_filters_distributions_using_observed_patch() -> None:
    profile = probe_target(FakeDocker(), IMAGE, TARGET)
    releases = (
        Release(
            "2.1",
            (Distribution("sample_widget-2.1.tar.gz", requires_python=">=3.12.2"),),
        ),
        Release(
            "2.2",
            (
                Distribution(
                    "sample_widget-2.2-py3-none-any.whl", requires_python="!=3.12.*"
                ),
            ),
        ),
        Release(
            "2.3",
            (
                Distribution(
                    "sample_widget-2.3-py3-none-any.whl",
                    requires_python="==3.12.*,>=3.12.1,<3.13",
                ),
            ),
        ),
        Release(
            "2.4",
            (
                Distribution(
                    "sample_widget-2.4-py3-none-any.whl", requires_python="~=3.12.1"
                ),
            ),
        ),
        Release(
            "2.5",
            (
                Distribution(
                    "sample_widget-2.5-py3-none-any.whl", requires_python=">3.12.1"
                ),
                Distribution("sample_widget-2.5.tar.gz", requires_python=">=3.12.1"),
            ),
        ),
    )
    assert select_versions(releases, "2.0", TARGET, profile=profile) == (
        "2.3",
        "2.4",
        "2.5",
    )


def test_equal_distances_prefer_the_lower_release() -> None:
    assert select_versions((release("2.3"), release("2.1")), "2.2", TARGET) == (
        "2.1",
        "2.3",
    )


def test_platform_repair_uses_probe_details_for_candidate_order(source: Path) -> None:
    class PlatformIndex:
        def releases(
            self, package: str, *, timeout: float = INDEX_TIMEOUT
        ) -> tuple[Release, ...]:
            return (
                Release("2.1", (Distribution("sample_widget-2.1.tar.gz"),)),
                release("2.2", "cp312-cp312-musllinux_1_2_aarch64"),
                release("2.3", "cp312-cp312-manylinux_2_36_aarch64"),
            )

    baseline = CommandResult(
        1,
        stderr=b"ERROR: sample_widget-2.0-cp312-cp312-win_amd64.whl is not a supported wheel on this platform",
    )
    docker = FakeDocker("2.3", baseline=baseline)
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=docker,
        index=PlatformIndex(),
    )
    assert report.outcome == "repaired"
    assert docker.installs == ["2.0", "2.3", "2.3"]


def test_cli_preserves_useful_manifest_and_sanitized_index_error(
    source: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = [
        "--project",
        str(source),
        "--platform",
        "linux/arm64",
        "--image",
        IMAGE,
        "--output-dir",
        str(source.parent / "output"),
        "--allow",
        MANIFEST,
    ]

    class BrokenIndex:
        def releases(
            self, package: str, *, timeout: float = INDEX_TIMEOUT
        ) -> tuple[Release, ...]:
            raise IndexErrorResponse(
                "Index request failed password=synthetic-private-value " + "x" * 400
            )

    assert main(args, executor=FakeDocker(), index=BrokenIndex()) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["reason"].startswith("Index request failed [redacted]")
    assert len(result["reason"]) <= 300 and "synthetic-private-value" not in json.dumps(
        result
    )
    (source / MANIFEST).unlink()
    (source / "pyproject.toml").write_text("invalid = [")
    assert main(args, executor=FakeDocker(), index=FakeIndex()) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "Invalid pyproject.toml"


@pytest.mark.parametrize(
    "kind", ["supported", "unsupported", "unrelated", "source-only"]
)
def test_named_unknown_resolver_miss_controls_wheel_search(
    source: Path, kind: str
) -> None:
    class SourceIndex(FakeIndex):
        def releases(
            self, package: str, *, timeout: float = INDEX_TIMEOUT
        ) -> tuple[Release, ...]:
            self.calls.append((package, timeout))
            return (
                Release("2.1", (Distribution("sample_widget-2.1.tar.gz"),)),
                release("2.2", "cp312-cp312-linux_s390x"),
            )

    if kind == "unsupported":
        (source / MANIFEST).write_text(
            "sample-widget @ https://example.invalid/file.whl\n"
        )
    index = SourceIndex() if kind == "source-only" else FakeIndex()
    docker = FakeDocker(
        "2.1",
        baseline=CommandResult(1, stderr=b"Unrelated failure")
        if kind == "unrelated"
        else NO_VERSIONS,
    )
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=docker,
        index=index,
    )
    assert report.install_policy == "wheel-only"
    assert (
        report.attempts[0].classification is not None
        and report.attempts[0].classification.category == "unknown"
    )
    assert bool(index.calls) == (kind in ("supported", "source-only"))
    assert report.outcome == ("repaired" if kind == "supported" else "not_repaired")
    if kind == "source-only":
        assert report.reason == "No installable candidate"
        assert len(report.attempts) == 1


def test_wheel_only_skips_a_closer_source_release() -> None:
    releases = (
        Release("2.1", (Distribution("sample_widget-2.1.tar.gz"),)),
        release("2.2"),
    )
    assert select_versions(releases, "2.0", TARGET, wheel_only=True) == ("2.2",)
    assert select_versions(releases, "2.0", TARGET) == ("2.1", "2.2")


@pytest.mark.parametrize(
    ("status_codes", "passing", "expected"),
    [
        ((3, 3), "2.1", "repaired"),
        ((3, 1), "2.1", "not_repaired"),
        ((1,), None, "not_repaired"),
        ((3,), None, "compatible"),
    ],
)
def test_supplied_oracle_uses_attempt_container_and_expected_status(
    source: Path,
    status_codes: tuple[int, ...],
    passing: str | None,
    expected: str,
) -> None:
    validation = SuppliedValidation(
        (("python", "{oracle}/check.py"),), 3, (("check.py", CHECK_FILE),)
    )
    docker = FakeDocker(
        passing,
        baseline=FAILED if passing else CommandResult(0),
        oracle_results=[
            CommandResult(code, stderr=NO_VERSIONS.stderr) for code in status_codes
        ],
    )
    index = FakeIndex()
    output = source.parent / "output"
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        output,
        executor=docker,
        index=index,
        supplied_validation=validation,
    )
    assert report.outcome == expected and "install-only" not in report.reason
    assert len(docker.oracle_runs) == len(status_codes)
    assert len({name for name, _, _ in docker.oracle_runs}) == len(status_codes)
    assert all(
        data == CHECK_FILE and not file.exists() for _, file, data in docker.oracle_runs
    )
    assert not list(source.glob(".reproproof-oracle-*"))
    assert bool(index.calls) == bool(passing)
    assert report.result.verified == (expected == "repaired")
    if expected == "repaired":
        assert sorted(path.name for path in (output / "project").iterdir()) == [
            MANIFEST
        ]
        assert report.result.validation is not None
        assert all(
            "supplied oracle" in item.name for item in report.result.validation.tests
        )
    else:
        assert not output.exists()
    if expected == "not_repaired":
        assert report.attempts[-1].step == "oracle"
        assert "expected 3" in report.attempts[-1].logs


def test_oracle_child_can_import_only_the_container_user_site(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_base = tmp_path / "user"
    monkeypatch.setenv("PYTHONUSERBASE", str(user_base))
    site_path = Path(
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import site; print(site.getusersitepackages())",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout.strip()
    )
    site_path.mkdir(parents=True)
    (site_path / "attempt_dependency.py").write_text("VALUE = 23\n")
    app = tmp_path / "check.py"
    app.write_text(
        "import attempt_dependency, sys\nassert sys.flags.isolated\nprint(attempt_dependency.VALUE)\n"
    )
    process = subprocess.run(
        [sys.executable, "-I", "-c", ORACLE_CHILD, "-I", "-B", str(app)],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert process.stdout.strip() == "23"


@pytest.mark.parametrize("flags", [("-I",), ("-X", "utf8")])
def test_actual_oracle_launcher_exposes_user_site_with_python_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: tuple[str, ...],
) -> None:
    monkeypatch.setenv("PYTHONUSERBASE", str(tmp_path / "isolated user base"))
    location = subprocess.check_output(
        [sys.executable, "-I", "-c", "import site; print(site.getusersitepackages())"],
        text=True,
        timeout=10,
    ).strip()
    user_site = Path(location)
    user_site.mkdir(parents=True)
    (user_site / "attempt_dependency.py").write_text("VALUE = 23\n")
    app = tmp_path / "supplied check.py"
    app.write_text(
        "import sys, attempt_dependency\n"
        "assert sys.flags.isolated if sys.argv[1] == '-I' else sys.flags.utf8_mode\n"
        "print(attempt_dependency.VALUE)\n"
    )
    command = oracle_argv(sys.executable, (sys.executable, *flags, str(app), flags[0]))
    process = subprocess.run(
        command, capture_output=True, text=True, timeout=10, check=True
    )
    assert process.stdout.strip() == "23"


def test_non_python_oracle_is_also_sent_through_the_launcher() -> None:
    command = ("custom-check", "--input", "/work/supplied-input")

    def execute(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        assert argv == ("docker", "exec", "synthetic", *oracle_argv("python", command))
        return CommandResult(0)

    container = ProjectContainer(execute, "synthetic", CommandResult(0))
    assert container.run_step("oracle", command, timeout=10).exit_code == 0


def test_cli_case_reads_only_approved_case_and_pinned_files(
    source: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = source.parent / "benchmarks" / "cases"
    folder = root / "synthetic-python"
    folder.mkdir(parents=True)
    source.rename(folder / "project")
    monkeypatch.setattr("scripts.repair_python.CASE_ROOT", root)
    case = folder / "case.json"
    spec = {
        "id": folder.name,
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
            "expected_exit_status": 3,
        },
        "pins": {
            "runner_image_digest": IMAGE.partition("@")[2],
            "source_tree_sha256": "a" * 64,
            "oracle_sha256": {"check.py": hashlib.sha256(CHECK_FILE).hexdigest()},
            "dependency_artifacts": [],
        },
        "synthetic": True,
        "notes": "",
    }
    case.write_text(json.dumps(spec))
    (folder / "check.py").write_bytes(CHECK_FILE)
    output = source.parent / "output"
    args = ["--case", str(case), "--output-dir", str(output)]
    docker = FakeDocker(baseline=CommandResult(0), oracle_results=[CommandResult(3)])
    assert main(args, executor=docker, index=FakeIndex()) == 0
    result = json.loads(capsys.readouterr().out)
    assert (
        result["outcome"] == "compatible" and result["install_policy"] == "wheel-only"
    )
    assert result["result"]["job"]["allowed_edits"] == [MANIFEST]
    assert docker.calls[0][0][-1] == IMAGE
    (folder / "check.py").write_bytes(b"altered")
    blocked = FakeDocker()
    assert main(args, executor=blocked, index=FakeIndex()) == 2
    assert (
        "pinned digest" in json.loads(capsys.readouterr().out)["reason"]
        and not blocked.calls
    )

    def reject_read(path: Path, limit: int) -> bytes:
        pytest.fail(f"Unexpected file read: {path.name}")

    monkeypatch.setattr("scripts.repair_python.read_regular_file", reject_read)
    args[1] = str(source.parent / "case.json")
    assert main(args, executor=blocked, index=FakeIndex()) == 2
    assert (
        "benchmarks/cases" in json.loads(capsys.readouterr().out)["reason"]
        and not blocked.calls
    )


@pytest.mark.parametrize(
    ("options", "lower", "upper", "budget", "has_binary"),
    [
        (["--install-policy", "allow-source"], 239, 240, 600, False),
        (["--step-timeout", "9", "--total-timeout", "20"], 8, 9, 20, True),
    ],
)
def test_cli_policy_and_timeout_flags(
    source: Path,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    lower: int,
    upper: int,
    budget: int,
    has_binary: bool,
) -> None:
    docker = FakeDocker(baseline=CommandResult(0), host_arch="x86_64")
    args = [
        "--project",
        str(source),
        "--platform",
        "linux/arm64",
        "--image",
        IMAGE,
        "--output-dir",
        str(source.parent / "output"),
        *options,
    ]
    assert main(args, executor=docker, index=FakeIndex()) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["install_policy"] == ("wheel-only" if has_binary else "allow-source")
    assert result["result"]["job"]["budget"]["timeout_seconds"] == budget
    command, timeout, _ = next(call for call in docker.calls if call[0][1] == "exec")
    assert ("--only-binary=:all:" in command) == has_binary
    assert lower < timeout <= upper


def supplied_oracle(*flags: str, status: int = 0) -> SuppliedValidation:
    return SuppliedValidation(
        (("python", *flags, "{oracle}/check.py"),), status, (("check.py", CHECK_FILE),)
    )


@pytest.mark.parametrize(
    ("first_install", "oracle_codes", "oracle_log", "expected", "pins"),
    [
        (0, (1,), b"ordinary failure", "not_repaired", ["2.0", "2.1"]),
        (0, (1,), NO_VERSIONS.stderr, "not_repaired", ["2.0", "2.1"]),
        (1, (0, 0), b"", "repaired", ["2.0", "2.1", "2.2", "2.2"]),
        (1, (0, 0), NO_VERSIONS.stderr, "repaired", ["2.0", "2.1", "2.2", "2.2"]),
    ],
)
def test_oracle_verdict_cannot_select_a_different_candidate(
    source: Path,
    first_install: int,
    oracle_codes: tuple[int, ...],
    oracle_log: bytes,
    expected: str,
    pins: list[str],
) -> None:
    docker = FakeDocker(
        candidate_results={
            "2.1": CommandResult(first_install),
            "2.2": CommandResult(0),
        },
        oracle_results=[
            CommandResult(code, stderr=oracle_log) for code in oracle_codes
        ],
    )
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=docker,
        index=FakeIndex(),
        supplied_validation=supplied_oracle("-I"),
    )
    assert docker.installs == pins and len(docker.oracle_runs) == len(oracle_codes)
    assert report.outcome == expected and report.result.verified == (
        expected == "repaired"
    )
    commands = [
        argv for argv, _, _ in docker.calls if argv[1] == "exec" and "-I" in argv
    ]
    assert len(commands) == len(oracle_codes)
    assert all(
        argv[3:] == oracle_argv("python", ("python", "-I", argv[-1]))
        for argv in commands
    )
    if expected == "not_repaired":
        assert report.reason == "The supplied oracle failed on the selected candidate"


def test_baseline_oracle_failure_bypasses_candidate_search_even_with_named_evidence(
    source: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def misleading_oracle(label: str, result: CommandResult, expected: int) -> Attempt:
        return Attempt(
            label,
            JobState.FAILURE,
            "oracle",
            1,
            "Oracle failed",
            classify(NO_VERSIONS.stderr, "python"),
        )

    def unexpected_search(*args: object, **kwargs: object) -> None:
        pytest.fail("Baseline oracle failure reached candidate selection")

    monkeypatch.setattr("reproproof.repair._oracle_failure", misleading_oracle)
    monkeypatch.setattr("reproproof.repair.propose_candidates", unexpected_search)
    docker = FakeDocker(baseline=CommandResult(0), oracle_results=[CommandResult(1)])
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=docker,
        index=FakeIndex(),
        supplied_validation=supplied_oracle(),
    )
    assert report.outcome == "not_repaired" and docker.installs == ["2.0"]
    assert report.attempts[0].classification is not None
    assert report.attempts[0].classification.package == "sample-widget"


def test_declared_test_failure_rejects_candidate_before_oracle(source: Path) -> None:
    (source / "pytest.ini").touch()
    docker = FakeDocker(
        "2.2",
        candidate_results={"2.1": CommandResult(0)},
        oracle_results=[CommandResult(0), CommandResult(0)],
    )

    def run(argv: Sequence[str], *, timeout: float, output_limit: int) -> CommandResult:
        result = docker(argv, timeout=timeout, output_limit=output_limit)
        if argv[1] == "exec" and argv[-1] == "pytest":
            project = docker.containers[argv[2]]
            if (project / MANIFEST).read_text().strip().endswith("==2.1"):
                return CommandResult(1, stderr=b"declared test failed")
        return result

    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=run,
        index=FakeIndex(),
        supplied_validation=supplied_oracle(),
    )
    assert report.outcome == "repaired"
    assert docker.installs == ["2.0", "2.1", "2.2", "2.2"]
    assert report.attempts[1].step == "test"
    assert len(docker.oracle_runs) == 2


@pytest.mark.parametrize("phase", ["baseline", "selected", "confirmation"])
@pytest.mark.parametrize(
    "result",
    [
        CommandResult(None, interruption="timeout"),
        CommandResult(None, startup_failed=True),
        OSError("synthetic missing Docker executable"),
        CommandResult(127),
        CommandResult(137),
        CommandResult(1),
    ],
)
def test_oracle_infrastructure_is_unavailable_without_contradiction(
    source: Path,
    phase: str,
    result: CommandResult | OSError,
) -> None:
    baseline = phase == "baseline"
    statuses = [CommandResult(0), result] if phase == "confirmation" else [result]
    docker = FakeDocker(
        "2.1",
        baseline=CommandResult(0) if baseline else FAILED,
        oracle_results=statuses,
    )
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=docker,
        index=FakeIndex(),
        supplied_validation=supplied_oracle(),
    )
    infrastructure = isinstance(result, OSError) or result.exit_code != 1
    assert report.outcome == ("unavailable" if infrastructure else "not_repaired")
    assert not report.result.verified and report.attempts[-1].step == "oracle"
    assert report.attempts[-1].exit_code == (None if infrastructure else 1)
    if isinstance(result, OSError) or result.startup_failed:
        assert report.attempts[-1].startup_failed
    assert any(item.verdict == "contradicts" for item in report.result.evidence) == (
        not infrastructure and not baseline
    )
    assert docker.installs == (
        ["2.0"]
        if baseline
        else ["2.0", "2.1", "2.1"]
        if phase == "confirmation"
        else ["2.0", "2.1"]
    )
    if not baseline and not infrastructure:
        assert report.reason == "The supplied oracle failed on the selected candidate"


@pytest.mark.parametrize(("install_seconds", "total"), [(9, 12), (10, 10)])
def test_wall_deadline_skips_underfunded_oracle_and_caps_cleanup(
    source: Path,
    install_seconds: int,
    total: int,
) -> None:
    docker = FakeDocker(baseline=CommandResult(0))
    tick = 0.0

    def execute(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        nonlocal tick
        if argv[1] == "rm":
            # The cleanup has its own limit. Every other command must fit in the time.
            assert timeout == CLEANUP_TIMEOUT
        else:
            assert 0 < timeout <= total - tick
        result = docker(argv, timeout=timeout, output_limit=output_limit)
        if argv[1] == "exec":
            assert timeout > install_seconds - 0.1
            tick += install_seconds
        elif argv[1] == "rm":
            tick += timeout
        return result

    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=execute,
        index=FakeIndex(),
        supplied_validation=supplied_oracle(),
        clock=lambda: tick,
        step_timeout=10,
        wall_seconds=total,
    )
    assert report.outcome == "unavailable" and tick <= total + CLEANUP_TIMEOUT
    assert docker.installs == ["2.0"] and not docker.oracle_runs
    assert report.attempts[-1].step == ("install" if total == 10 else "oracle")
    assert report.attempts[-1].interruption == "wall-clock budget"


def test_step_timeout_does_not_round_above_240(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = 320.36879570332366
    assert (started + 240) - started == 240.00000000000006
    monkeypatch.setattr(execution, "monotonic", lambda: started)
    received = []

    def executor(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        received.append(timeout)
        return CommandResult(0)

    container = ProjectContainer(executor, "synthetic", CommandResult(0))
    assert container.run_step("test", ("python", "-V"), timeout=240).exit_code == 0
    assert len(received) == 1 and 0 < received[0] <= 240


def test_step_timeout_respects_limits_across_clock_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    randomizer = random.Random(3)
    starts = [320.36879570332366]
    starts.extend(randomizer.uniform(0, 512) for _ in range(250))
    starts.extend(
        10.0**power + randomizer.random() for power in range(5, 10) for _ in range(150)
    )
    received: list[float] = []

    def executor(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        received.append(timeout)
        return CommandResult(0)

    container = ProjectContainer(executor, "synthetic", CommandResult(0))
    for started in starts:
        for remaining_total, elapsed in ((600, 0), (239.9, 0.1), (600, 17.25)):
            configured_limit = min(240, remaining_total)
            now = started + elapsed
            clock = iter((started, now))
            monkeypatch.setattr(execution, "monotonic", clock.__next__)
            assert (
                container.run_step(
                    "test", ("python", "-V"), timeout=configured_limit
                ).exit_code
                == 0
            )
            assert 0 < received.pop() <= configured_limit - (now - started)


def test_run_step_with_expired_budget_returns_interruption() -> None:
    docker = FakeDocker()
    result = ProjectContainer(docker, "synthetic", CommandResult(0)).run_step(
        "oracle",
        ("python",),
        timeout=0,
    )
    assert result.interruption == "timeout" and not docker.calls


def test_second_step_needs_a_full_budget_after_successful_install(source: Path) -> None:
    (source / "pytest.ini").touch()
    docker = FakeDocker(baseline=CommandResult(0))
    tick = 0.0

    def run(argv: Sequence[str], *, timeout: float, output_limit: int) -> CommandResult:
        nonlocal tick
        if argv[1] == "exec":
            assert tuple(argv[3:7]) == ("python", "-m", "pip", "install")
            tick += 9
        return docker(argv, timeout=timeout, output_limit=output_limit)

    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=run,
        index=FakeIndex(),
        clock=lambda: tick,
        step_timeout=10,
        wall_seconds=12,
    )
    assert docker.installs == ["2.0"] and not docker.tests
    assert report.outcome == "unavailable" and report.attempts[-1].step == "test"
    assert report.attempts[-1].interruption == "wall-clock budget"


def test_budget_can_expire_between_step_planning_and_dispatch(
    source: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tick = 0.0
    run_step = ProjectContainer.run_step

    def delayed(
        container: ProjectContainer,
        step: Step,
        command: Sequence[str],
        *,
        timeout: float,
        install_policy: InstallPolicy,
    ) -> CommandResult:
        nonlocal tick
        tick += 9
        return run_step(
            container, step, command, timeout=timeout, install_policy=install_policy
        )

    monkeypatch.setattr(ProjectContainer, "run_step", delayed)
    docker = FakeDocker(baseline=CommandResult(0))
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=docker,
        index=FakeIndex(),
        clock=lambda: tick,
        step_timeout=10,
        wall_seconds=12,
    )
    assert report.outcome == "unavailable" and not docker.installs


@pytest.mark.parametrize(
    "rule",
    [
        "execution.environment",
        "execution.interrupted",
        "execution.timeout",
        "execution.oom",
        "execution.ambiguous-architecture",
        "evidence.ambiguous",
        "evidence.insufficient",
        "validation.oracle",
    ],
)
def test_other_unknown_rules_cannot_supply_candidate_package(
    source: Path, rule: str
) -> None:
    assert _unknown(rule, "synthetic", package="sample-widget").package is None
    adapter = PythonAdapter()
    manifest = adapter.detect(source)
    assert manifest is not None
    index = FakeIndex()
    with pytest.raises(CandidateRefused):
        propose_candidates(
            source,
            adapter.parse(source, manifest),
            FailureClassification(
                "unknown",
                "low",
                rule,
                package="sample-widget",
            ),
            TARGET,
            (MANIFEST,),
            index,
            timeout=5,
        )
    assert not index.calls


@pytest.mark.parametrize("kind", ["outside-junction", "root-junction", "file-symlink"])
@pytest.mark.parametrize("guard", ["resolution", "reparse"])
def test_case_resolution_and_reparse_guards_are_independent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    guard: str,
) -> None:
    root = tmp_path / "cases"
    folder = root / "synthetic-case"
    folder.mkdir(parents=True)
    case = folder / "case.json"
    case.touch()
    monkeypatch.setattr("scripts.repair_python.CASE_ROOT", root)
    resolved = (
        root / "case.json"
        if kind == "root-junction"
        else tmp_path / folder.name / "case.json"
    )
    real_resolve = Path.resolve
    real_lstat = Path.lstat

    def fake_resolve(path: Path, strict: bool = False) -> Path:
        if path == case:
            return resolved if guard == "resolution" else case
        return real_resolve(path, strict=strict)

    def fake_lstat(path: Path) -> object:
        if path == (case if kind == "file-symlink" else folder):
            return SimpleNamespace(
                st_mode=stat.S_IFLNK if kind == "file-symlink" else stat.S_IFDIR,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
            )
        return real_lstat(path)

    def unexpected_read(path: Path, limit: int) -> bytes:
        pytest.fail("Case file was opened through an unsafe path")

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    if guard == "resolution":
        monkeypatch.setattr("scripts.repair_python.is_link", lambda info: False)
    else:
        monkeypatch.setattr(Path, "lstat", fake_lstat)
    monkeypatch.setattr("scripts.repair_python.read_regular_file", unexpected_read)
    with pytest.raises(CaseInputError):
        case_settings(case)


@pytest.mark.parametrize(
    "path", [r"\\?\E:\local\case.json", r"\\server\share\case.json"]
)
def test_case_rejects_windows_device_and_unc_paths_before_normalization(
    path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_normalization(path: Path) -> str:
        pytest.fail("Windows device or UNC path reached filesystem normalization")

    monkeypatch.setattr(
        "scripts.repair_python.os",
        SimpleNamespace(
            path=SimpleNamespace(abspath=unexpected_normalization),
        ),
    )
    with pytest.raises(CaseInputError, match="local"):
        case_settings(Path(path))


def test_case_filename_is_checked_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cases"
    folder = root / "synthetic-case"
    folder.mkdir(parents=True)
    metadata = folder / "alternate.json"
    metadata.touch()
    monkeypatch.setattr("scripts.repair_python.CASE_ROOT", root)

    def unexpected_read(path: Path, limit: int) -> bytes:
        pytest.fail("A different metadata filename was accepted")

    monkeypatch.setattr("scripts.repair_python.read_regular_file", unexpected_read)
    with pytest.raises(CaseInputError):
        case_settings(metadata)


@pytest.mark.skipif(
    os.name != "nt", reason="Windows directory junction integration test"
)
@pytest.mark.parametrize("root_target", [False, True])
def test_case_rejects_real_windows_junction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root_target: bool,
) -> None:
    root = tmp_path / "cases"
    root.mkdir()
    alias = root / "synthetic-case"
    target = root if root_target else tmp_path / "outside" / alias.name
    target.mkdir(parents=True, exist_ok=True)
    (target / "case.json").touch()
    create_junction = importlib.import_module("_winapi").CreateJunction
    create_junction(str(target), str(alias))
    try:
        assert alias.is_junction() and (alias / "case.json").is_file()
        monkeypatch.setattr("scripts.repair_python.CASE_ROOT", root)
        with pytest.raises(CaseInputError):
            case_settings(alias / "case.json")
    finally:
        alias.rmdir()


@pytest.mark.parametrize(
    ("option", "keyword"),
    [
        ("--step-timeout", "step_timeout"),
        ("--total-timeout", "wall_seconds"),
    ],
)
@pytest.mark.parametrize(
    ("seconds", "valid"), [(0, False), (1, True), (86400, True), (86401, False)]
)
def test_timeout_flag_boundaries(
    source: Path,
    monkeypatch: pytest.MonkeyPatch,
    option: str,
    keyword: str,
    seconds: int,
    valid: bool,
) -> None:
    seen = []

    def run(*args: object, **kwargs: object) -> None:
        seen.append(kwargs[keyword])
        raise ValueError("stop after checking parsed timeout")

    monkeypatch.setattr("scripts.repair_python.repair_project", run)
    args = [
        "--project",
        str(source),
        "--platform",
        "linux/arm64",
        "--image",
        IMAGE,
        "--output-dir",
        str(source.parent / "output"),
        option,
        str(seconds),
    ]
    if option == "--step-timeout":
        args.extend(("--total-timeout", "86400"))
    if valid:
        assert main(args, executor=FakeDocker(), index=FakeIndex()) == 2
        assert seen == [seconds]
    else:
        with pytest.raises(SystemExit) as rejected:
            main(args, executor=FakeDocker(), index=FakeIndex())
        assert rejected.value.code == 2 and not seen


def test_cli_rejects_step_longer_than_total_before_probing(
    source: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    docker = FakeDocker()
    with pytest.raises(SystemExit) as rejected:
        main(
            [
                "--project",
                str(source),
                "--platform",
                "linux/arm64",
                "--image",
                IMAGE,
                "--output-dir",
                str(source.parent / "output"),
                "--step-timeout",
                "11",
                "--total-timeout",
                "10",
            ],
            executor=docker,
            index=FakeIndex(),
        )
    assert rejected.value.code == 2
    assert "--step-timeout cannot exceed --total-timeout" in capsys.readouterr().err
    assert not docker.calls


def test_direct_call_reports_step_longer_than_total_before_probing(
    source: Path,
) -> None:
    docker = FakeDocker()
    report = repair_project(
        source,
        TARGET,
        IMAGE,
        (),
        source.parent / "output",
        executor=docker,
        index=FakeIndex(),
        step_timeout=11,
        wall_seconds=10,
    )
    assert (report.outcome, report.reason) == (
        "unavailable",
        "Insufficient wall-clock budget",
    )
    assert report.result.execution.state == JobState.UNAVAILABLE and not report.attempts
    assert not docker.calls


@pytest.mark.parametrize("parameter", ["step", "total"])
@pytest.mark.parametrize(
    "seconds", [1, 86400, 0, 86401, -1, float("nan"), float("inf")]
)
def test_direct_call_validates_timeout_bounds(
    source: Path, parameter: str, seconds: float
) -> None:
    docker = FakeDocker(baseline=CommandResult(0))

    def run() -> str:
        return repair_project(
            source,
            TARGET,
            IMAGE,
            (),
            source.parent / "output",
            executor=docker,
            index=FakeIndex(),
            step_timeout=cast(int, seconds) if parameter == "step" else 1,
            wall_seconds=cast(int, seconds) if parameter == "total" else 86400,
            clock=lambda: 0.0,
        ).outcome

    if seconds in (1, 86400):
        assert run() == "compatible"
    else:
        with pytest.raises(ValueError, match=f"Invalid {parameter} timeout"):
            run()
        assert not docker.calls
