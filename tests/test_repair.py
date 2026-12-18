import json
import os
import sys
import tracemalloc
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from reproproof.acquisition import acquire_local
from reproproof.adapters.python import PythonAdapter
from reproproof.classifier import FailureClassification, classify
from reproproof.contracts import JobState, RepairResult, TargetSpec
from reproproof.environment import CommandResult, probe_target
from reproproof.execution import (
    STEP_OUTPUT_LIMIT,
    STEP_SCRIPT,
    run_step,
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
from reproproof.repair import repair_project
from scripts.repair_python import main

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
    ):
        self.passing = passing
        self.baseline = baseline
        self.fail_confirmation = fail_confirmation
        self.candidate_results = candidate_results or {}
        self.observation = OBSERVATION if observation is None else observation
        self.calls: list[tuple[tuple[str, ...], float, int]] = []
        self.installs: list[str] = []
        self.workspaces: list[Path] = []
        self.tests: list[Path] = []

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        self.calls.append((tuple(argv), timeout, output_limit))
        if argv[1] == "image":
            return CommandResult(0, b"null")
        if argv[1] == "version":
            return CommandResult(0, b"linux/aarch64")
        if argv[1] == "kill":
            return CommandResult(0)
        assert argv[1] == "run"
        if "--mount" not in argv:
            return CommandResult(0, json.dumps(self.observation).encode())
        mount = argv[argv.index("--mount") + 1]
        project = Path(
            mount.removeprefix("type=bind,source=").removesuffix(",target=/work")
        )
        step = argv[argv.index("-c") + 2]
        if step == "test":
            assert (project / "run-marker").exists()
            self.tests.append(project)
            return CommandResult(0)
        self.workspaces.append(project)
        marker = project / "run-marker"
        assert not marker.exists()
        marker.touch()
        pin = (project / MANIFEST).read_text().splitlines()[0].split("==")[1].strip()
        self.installs.append(pin)
        if pin == "2.0":
            return self.baseline
        if pin in self.candidate_results:
            outcome = self.candidate_results[pin]
            if isinstance(outcome, OSError):
                raise outcome
            return outcome
        if pin == self.passing and not (
            self.fail_confirmation and self.installs.count(pin) > 1
        ):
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
    assert verified.result.verified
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
        assert docker.calls[-1][0][:2] == ("docker", "kill")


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
    assert value["outcome"] == "repaired" and value["result"]["verified"]
    assert docker.tests == docker.workspaces[1:]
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
        assert timeout == 8 and output_limit == STEP_OUTPUT_LIMIT
        return CommandResult(0)

    command = ("python", "-m", "pip", "install", "-r", MANIFEST)
    try:
        run_step(execute, IMAGE, TARGET, copy, "install", command, timeout=8)
        run_step(
            execute, IMAGE, TARGET, copy, "test", ("python", "-m", "pytest"), timeout=8
        )
        run_step(
            execute, IMAGE, TARGET, copy, "build", ("python", "-m", "build"), timeout=8
        )
    finally:
        copy.cleanup()
    uid = getattr(os, "getuid", lambda: 0)() or 65532
    gid = getattr(os, "getgid", lambda: 0)() or 65532
    assert calls[0] == (
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--name",
        f"reproproof-step-{UUID(int=2).hex}",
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
        "/tmp:rw,noexec,nosuid,nodev,size=16m",
        "--user",
        f"{uid}:{gid}",
        "--mount",
        f"type=bind,source={copy.workspace},target=/work",
        "--workdir",
        "/work",
        "--entrypoint",
        "python",
        IMAGE,
        "-I",
        "-B",
        "-c",
        STEP_SCRIPT,
        "install",
        *command,
    )
    assert [call[call.index("--network") + 1] for call in calls] == [
        "bridge",
        "bridge",
        "none",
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
        assert "--mount" in argv and output_limit == 256 * 1024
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
        if scenario == "budget" and "--mount" in argv:
            tick = 601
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
    assert report.outcome == "not_repaired" and [
        attempt.label for attempt in report.attempts
    ] == ["baseline"]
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
            with pytest.raises(ValueError, match="unsafe for a Docker mount"):
                run_step(
                    docker,
                    IMAGE,
                    TARGET,
                    replace(copy, workspace=fake_path),
                    "install",
                    ("python",),
                    timeout=1,
                )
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
