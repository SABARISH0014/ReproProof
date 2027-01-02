import hashlib
import json
import os
import platform
import re
import sys
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from threading import current_thread, main_thread
from time import monotonic
from typing import Any, Literal

import pytest
from pydantic import ValidationError

from reproproof.adapters.python import PythonAdapter
from reproproof.conformance import AdapterFixture, check_adapter
from reproproof.contracts import (
    EnvironmentProfile,
    ExecutionResult,
    JobState,
    TargetSpec,
)
from reproproof.environment import (
    CLEANUP_TIMEOUT,
    CONTAINER_PROBE,
    OUTPUT_LIMIT,
    TIMEOUT,
    CommandResult,
    Interruption,
    ProbeUnavailable,
    probe_target,
    subprocess_executor,
)
from scripts.probe_environment import main

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "python@sha256:" + "a" * 64
TARGET = TargetSpec(os="linux", cpu="arm64", runtime="python 3.12", abi="any")
OBSERVATION = {
    "machine": "AARCH64",
    "uname": {
        "system": "Linux",
        "release": "6.12",
        "version": "test",
        "machine": "aarch64",
    },
    "implementation": "CPython",
    "version_info": [3, 12, 16, "final", 0],
    "soabi": "CPYTHON-312-AARCH64-LINUX-GNU",
    "ext_suffix": ".cpython-312-aarch64-linux-gnu.so",
    "libc": {"name": "glibc", "version": "2.41"},
    "pointer_bits": 64,
    "platform_tags": ["linux_aarch64"],
}
AVAILABLE = CommandResult(0, b"null\n")
DAEMON = CommandResult(0, b"linux/aarch64\n")


class FakeExecutor:
    def __init__(self, *results: CommandResult | BaseException) -> None:
        self.calls: list[tuple[tuple[str, ...], float, int]] = []
        self.results = deque(results)

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        self.calls.append((tuple(argv), timeout, output_limit))
        result = self.results.popleft()
        if isinstance(result, BaseException):
            raise result
        return result


def payload(**updates: Any) -> bytes:
    return json.dumps({**OBSERVATION, **updates}).encode()


def test_probe_docker_arguments_are_exact_and_profile_round_trips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import UUID

    monkeypatch.setattr("reproproof.environment.uuid4", lambda: UUID(int=1))
    raw = payload()
    executor = FakeExecutor(AVAILABLE, DAEMON, CommandResult(0, raw))
    profile = probe_target(executor, IMAGE, TARGET)
    assert executor.calls == [
        (
            (
                "docker",
                "image",
                "inspect",
                "--format",
                "{{json .Config.Volumes}}",
                IMAGE,
            ),
            TIMEOUT,
            OUTPUT_LIMIT,
        ),
        (
            ("docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"),
            TIMEOUT,
            OUTPUT_LIMIT,
        ),
        (
            (
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--name",
                "reproproof-probe-" + "0" * 31 + "1",
                "--platform",
                "linux/arm64",
                "--network",
                "none",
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
                "--entrypoint",
                "python",
                IMAGE,
                "-I",
                "-B",
                "-c",
                CONTAINER_PROBE,
            ),
            TIMEOUT,
            OUTPUT_LIMIT,
        ),
    ]
    assert EnvironmentProfile.model_validate_json(profile.model_dump_json()) == profile
    assert profile.observed.model_dump() == {
        "os": "linux",
        "cpu": "arm64",
        "runtime": "python 3.12",
        "abi": "cpython-312-aarch64-linux-gnu",
    }
    assert profile.execution == "native"
    (evidence,) = profile.provenance
    assert evidence.verdict == "supports"
    assert evidence.sha256 == hashlib.sha256(raw).hexdigest()
    proof = json.loads(evidence.reference)
    assert proof["host"] == {"os": "linux", "cpu": "arm64"}
    assert proof["image"] == IMAGE
    assert proof["libc"] == {"name": "glibc", "version": "2.41"}
    assert proof["platform_tags"] == ["linux_aarch64"]
    assert proof["pointer_bits"] == 64
    ExecutionResult(
        job_id="day-4",
        state=JobState.SUCCESS,
        input_sha256="a" * 64,
        source_tree_sha256="b" * 64,
        requested_execution="native",
        execution=profile.execution,
        environment=profile,
        exit_code=0,
        logs="Probe facts matched",
    )
    with pytest.raises(ValidationError, match="known execution matching"):
        ExecutionResult(
            job_id="day-4",
            state=JobState.SUCCESS,
            input_sha256="a" * 64,
            source_tree_sha256="b" * 64,
            requested_execution="emulated",
            execution=profile.execution,
            environment=profile,
            exit_code=0,
            logs="Probe facts matched",
        )


@pytest.mark.parametrize(
    "machine,cpu,host_cpu,mode",
    [
        ("aarch64", "arm64", "arm64", "native"),
        ("ARM64", "arm64", "aarch64", "native"),
        ("AMD64", "amd64", "AMD64", "native"),
        ("x86_64", "amd64", "arm64", "emulated"),
        ("amd64", "amd64", "x86_64", "native"),
        ("ppc64le", "ppc64le", "arm64", "emulated"),
        ("s390x", "s390x", "arm64", "emulated"),
        ("riscv64", "riscv64", "arm64", "emulated"),
        ("armv7l", "arm/v7", "arm64", "emulated"),
        ("i686", "386", "arm64", "emulated"),
        ("mystery", "unknown", "arm64", "unknown"),
        ("ppc64le", "ppc64le", "mystery", "unknown"),
    ],
)
def test_cpu_mapping_and_execution_classification(
    machine: str,
    cpu: str,
    host_cpu: str,
    mode: str,
) -> None:
    executor = FakeExecutor(
        AVAILABLE,
        CommandResult(0, f"Windows/{host_cpu}\n".encode()),
        CommandResult(0, payload(machine=machine)),
    )
    profile = probe_target(executor, IMAGE, TARGET)
    assert profile.observed.cpu == cpu
    assert profile.execution == mode


@pytest.mark.parametrize(
    ("client_cpu", "daemon_cpu", "expected"),
    [("AMD64", "ARM64", "native"), ("ARM64", "AMD64", "emulated")],
)
def test_execution_mode_uses_daemon_cpu_not_local_python(
    client_cpu: str, daemon_cpu: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(platform, "machine", lambda: client_cpu)
    server = CommandResult(0, f"linux/{daemon_cpu}\n".encode())
    profile = probe_target(
        FakeExecutor(AVAILABLE, server, CommandResult(0, payload())), IMAGE, TARGET
    )
    assert profile.execution == expected
    assert json.loads(profile.provenance[0].reference)["host"] == {
        "os": "linux",
        "cpu": daemon_cpu.lower(),
    }


@pytest.mark.parametrize(
    "daemon",
    [CommandResult(1), OSError("daemon unavailable"), CommandResult(0, b"unexpected")],
)
def test_failed_or_unrecognised_daemon_query_is_unknown(
    daemon: CommandResult | OSError,
) -> None:
    profile = probe_target(
        FakeExecutor(AVAILABLE, daemon, CommandResult(0, payload())), IMAGE, TARGET
    )
    assert profile.observed.cpu == "arm64"
    assert profile.execution == "unknown"
    assert json.loads(profile.provenance[0].reference)["host"] == {
        "os": "unknown",
        "cpu": "unknown",
    }


@pytest.mark.parametrize("cpu", ["386", "armv7", "arm/v7", "armv7l", "unknown-machine"])
def test_unsupported_target_cpu_is_unavailable_before_docker(cpu: str) -> None:
    target = TARGET.model_copy(update={"cpu": cpu})
    executor = FakeExecutor()
    with pytest.raises(ProbeUnavailable, match="unsupported target CPU") as caught:
        probe_target(executor, IMAGE, target)
    assert caught.value.profile.requested == target
    assert set(caught.value.profile.observed.model_dump().values()) == {"unknown"}
    assert caught.value.profile.execution == "unknown"
    assert not executor.calls


@pytest.mark.parametrize(
    "image",
    [
        "python:3.12-slim",
        "python@sha256:abc",
        "-" + IMAGE,
        "registry/python:3.12@sha256:" + "a" * 64,
        "registry/-python@sha256:" + "a" * 64,
        "registry//python@sha256:" + "a" * 64,
        "registry/.python@sha256:" + "a" * 64,
        "registry/python_@sha256:" + "a" * 64,
    ],
)
def test_rejects_unpinned_and_option_like_images(image: str) -> None:
    executor = FakeExecutor()
    with pytest.raises(ValueError, match="digest-pinned"):
        probe_target(executor, image, TARGET)
    assert executor.calls == []


@pytest.mark.parametrize(
    "output",
    [
        b"{broken",
        b"Python 3.12\n",
        b"[]",
        b"{}\n{}",
        b"\xff",
        b'{"machine":true}',
        b'{"uname":[]}',
        b'{"version_info":[3,true]}',
        b'{"machine":"aarch64","machine":"x86_64"}',
        b'{"extra":NaN}',
        b" " * (OUTPUT_LIMIT + 1),
    ],
)
def test_unusable_probe_output_has_no_observed_target(output: bytes) -> None:
    executor = FakeExecutor(AVAILABLE, DAEMON, CommandResult(0, output))
    with pytest.raises(
        ProbeUnavailable, match="Invalid container probe output"
    ) as caught:
        probe_target(executor, IMAGE, TARGET)
    assert caught.value.profile.execution == "unknown"
    assert caught.value.profile.provenance[0].verdict == "inconclusive"
    assert caught.value.exit_code == 0


def test_missing_and_extra_probe_fields() -> None:
    executor = FakeExecutor(
        AVAILABLE, DAEMON, CommandResult(0, b'{"unrelated":{"nested":[1]}}')
    )
    profile = probe_target(executor, IMAGE, TARGET)
    assert set(profile.observed.model_dump().values()) == {"unknown"}
    assert profile.execution == "unknown"
    assert profile.provenance[0].verdict == "inconclusive"
    executor = FakeExecutor(
        AVAILABLE,
        DAEMON,
        CommandResult(
            0, payload(extra="unknown key", implementation="other", soabi="mystery")
        ),
    )
    profile = probe_target(executor, IMAGE, TARGET)
    assert profile.observed.runtime == profile.observed.abi == "unknown"
    assert profile.observed.cpu == "arm64"
    assert profile.provenance[0].verdict == "inconclusive"


def test_pypy_version_does_not_report_cpython_runtime() -> None:
    result = CommandResult(
        0, payload(implementation="PyPy", soabi="pypy310-pp73-aarch64-linux-gnu")
    )
    profile = probe_target(FakeExecutor(AVAILABLE, DAEMON, result), IMAGE, TARGET)
    assert profile.observed.runtime == "unknown"
    assert profile.provenance[0].verdict == "inconclusive"


def test_long_soabi_only_clears_abi() -> None:
    result = CommandResult(0, payload(soabi="cpython-312-aarch64-linux-" + "x" * 65))
    profile = probe_target(FakeExecutor(AVAILABLE, DAEMON, result), IMAGE, TARGET)
    assert profile.observed.model_dump() == {
        "os": "linux",
        "cpu": "arm64",
        "runtime": "python 3.12",
        "abi": "unknown",
    }


@pytest.mark.parametrize("field", ["soabi", "platform_tags"])
def test_inconsistent_architecture_cannot_support_profile(field: str) -> None:
    target = TARGET.model_copy(update={"cpu": "amd64"})
    fields = {
        "machine": "x86_64",
        "soabi": "cpython-312-x86_64-linux-gnu",
        "platform_tags": ["linux_x86_64"],
    }
    fields[field] = (
        "cpython-312-aarch64-linux-gnu" if field == "soabi" else ["linux_aarch64"]
    )
    profile = probe_target(
        FakeExecutor(AVAILABLE, DAEMON, CommandResult(0, payload(**fields))),
        IMAGE,
        target,
    )
    assert profile.observed.cpu == "amd64"
    assert profile.provenance[0].verdict == "inconclusive"
    reference = json.loads(profile.provenance[0].reference)
    assert "disagrees with observed CPU" in reference["reason"]
    if field == "soabi":
        assert profile.observed.abi == "unknown"
    else:
        assert reference["platform_tags"] == ["unknown"]


def test_reference_stays_bounded_and_deterministic_with_escaped_strings() -> None:
    image = "x" * 184 + "@sha256:" + "b" * 64
    assert len(image) == 256
    quotes = '"' * 160
    raw = payload(
        uname=dict.fromkeys(("system", "release", "version", "machine"), quotes),
        implementation=quotes,
        libc={"name": quotes, "version": quotes},
        ext_suffix=quotes,
        platform_tags=['"' * 80] * 8,
    )
    first = probe_target(
        FakeExecutor(AVAILABLE, DAEMON, CommandResult(0, raw)), image, TARGET
    )
    second = probe_target(
        FakeExecutor(AVAILABLE, DAEMON, CommandResult(0, raw)), image, TARGET
    )
    reference = first.provenance[0].reference
    assert len(reference) <= 4096
    assert json.loads(reference)["image"] == image
    assert first == second


def test_profile_validation_error_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def invalid_profile(*args: object) -> EnvironmentProfile:
        return EnvironmentProfile.model_validate({})

    monkeypatch.setattr("reproproof.environment._observed_profile", invalid_profile)
    executor = FakeExecutor(AVAILABLE, DAEMON, CommandResult(0, payload()))
    with pytest.raises(ProbeUnavailable, match="did not validate") as caught:
        probe_target(executor, IMAGE, TARGET)
    assert caught.value.profile.execution == "unknown"


@pytest.mark.parametrize(
    "updates",
    [
        {"machine": "ppc64le"},
        {"uname": {"system": "Windows"}},
        {"version_info": [3, 13]},
    ],
)
def test_mismatching_observations_produce_contradictory_evidence(
    updates: dict[str, object],
) -> None:
    profile = probe_target(
        FakeExecutor(AVAILABLE, DAEMON, CommandResult(0, payload(**updates))),
        IMAGE,
        TARGET,
    )
    assert not TARGET.accepts(profile.observed)
    assert profile.provenance[0].verdict == "contradicts"
    assert profile.provenance[0].target.accepts(profile.observed)


@pytest.mark.parametrize(
    "reason", ["timeout", "output limit", "interrupted", "read failure"]
)
def test_interrupted_container_is_killed_and_has_no_exit_code(
    reason: Interruption,
) -> None:
    executor = FakeExecutor(
        AVAILABLE,
        DAEMON,
        CommandResult(None, interruption=reason),
        CommandResult(0),
        CommandResult(0),
    )
    with pytest.raises(ProbeUnavailable) as caught:
        probe_target(executor, IMAGE, TARGET)
    assert caught.value.outcome == "unavailable"
    assert str(caught.value) == f"Container probe interrupted ({reason})"
    assert caught.value.exit_code is None
    assert caught.value.profile.execution == "unknown"
    run = executor.calls[2][0]
    container = run[run.index("--name") + 1]
    assert executor.calls[3] == (
        ("docker", "rm", "--force", container),
        CLEANUP_TIMEOUT,
        OUTPUT_LIMIT,
    )
    # Nothing was found, so it is checked once more.
    assert executor.calls[4:] == [executor.calls[3]]


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (CommandResult(1), "cleanup was not confirmed"),
        (OSError("missing"), "cleanup could not be started"),
    ],
)
def test_timeout_reports_failed_cleanup(
    result: CommandResult | OSError, message: str
) -> None:
    executor = FakeExecutor(
        AVAILABLE, DAEMON, CommandResult(None, interruption="timeout"), result, result
    )
    with pytest.raises(ProbeUnavailable, match=message) as caught:
        probe_target(executor, IMAGE, TARGET)
    assert caught.value.exit_code is None
    assert executor.calls[-1][0][:2] == ("docker", "rm")


@pytest.mark.parametrize(
    "error", [KeyboardInterrupt(), RuntimeError("unexpected executor error")]
)
def test_unexpected_executor_exception_kills_named_container_and_propagates(
    error: BaseException,
) -> None:
    executor = FakeExecutor(
        AVAILABLE, DAEMON, error, CommandResult(0), CommandResult(0)
    )
    with pytest.raises(type(error)) as caught:
        probe_target(executor, IMAGE, TARGET)
    assert caught.value is error
    run, kill = executor.calls[2][0], executor.calls[3][0]
    assert kill == ("docker", "rm", "--force", run[run.index("--name") + 1])
    assert executor.calls[4:] == [executor.calls[3]]


def test_nonzero_exit_with_valid_json_is_unavailable_and_reports_sanitized_stderr() -> (
    None
):
    error = b"x" * 700 + b"\r\n\x00 exec\tformat\n error"
    executor = FakeExecutor(AVAILABLE, DAEMON, CommandResult(126, payload(), error))
    with pytest.raises(ProbeUnavailable, match="exec format error") as caught:
        probe_target(executor, IMAGE, TARGET)
    assert caught.value.exit_code == 126
    assert caught.value.profile.execution == "unknown"
    assert len(str(caught.value).split(": ", 1)[1]) == 512
    assert str(caught.value).isprintable()


def test_credential_shaped_stderr_is_discarded_entirely() -> None:
    error = (
        b"do not disclose this diagnostic\n" + b"Bearer" + b" \t" + b"synthetic-value"
    )
    executor = FakeExecutor(AVAILABLE, DAEMON, CommandResult(1, payload(), error))
    with pytest.raises(ProbeUnavailable) as caught:
        probe_target(executor, IMAGE, TARGET)
    assert str(caught.value) == "Container probe exited with status 1"
    assert "do not disclose" not in caught.value.profile.provenance[0].reference


def test_start_failure_diagnoses_stderr_equivalent() -> None:
    executor = FakeExecutor(AVAILABLE, DAEMON, OSError("exec\tformat error"))
    with pytest.raises(
        ProbeUnavailable, match="Docker run could not be started: exec format error"
    ) as caught:
        probe_target(executor, IMAGE, TARGET)
    assert caught.value.exit_code is None


def test_missing_docker_executable_is_unavailable() -> None:
    executor = FakeExecutor(FileNotFoundError("docker"))
    with pytest.raises(
        ProbeUnavailable, match="Docker executable could not be started"
    ) as caught:
        probe_target(executor, IMAGE, TARGET)
    assert caught.value.exit_code is None
    assert len(executor.calls) == 1


def test_missing_image_is_unavailable_without_run_or_pull() -> None:
    executor = FakeExecutor(CommandResult(1, stderr=b"No such image"))
    with pytest.raises(ProbeUnavailable, match="unavailable locally") as caught:
        probe_target(executor, IMAGE, TARGET)
    assert caught.value.outcome == "unavailable"
    assert caught.value.profile.execution == "unknown"
    assert len(executor.calls) == 1 and executor.calls[0][0][:3] == (
        "docker",
        "image",
        "inspect",
    )


def test_image_declared_volumes_are_rejected_without_running_it() -> None:
    executor = FakeExecutor(CommandResult(0, b'{"/external":{}}'))
    with pytest.raises(ProbeUnavailable, match="declares volumes"):
        probe_target(executor, IMAGE, TARGET)
    assert len(executor.calls) == 1


def test_subprocess_executor_caps_combined_output_and_times_out() -> None:
    result = subprocess_executor(
        [
            sys.executable,
            "-c",
            "import sys;sys.stdout.write('x'*100);sys.stderr.write('y'*100)",
        ],
        timeout=5,
        output_limit=128,
    )
    assert result.exit_code is None and result.interruption == "output limit"
    assert len(result.stdout) + len(result.stderr) == 128
    start = monotonic()
    result = subprocess_executor(
        [sys.executable, "-c", "import time;time.sleep(30)"],
        timeout=0.2,
        output_limit=128,
    )
    assert result.exit_code is None and result.interruption == "timeout"
    assert monotonic() - start < 5


def test_subprocess_executor_reports_pipe_read_failure_and_stops_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = os.read

    def read_or_fail(fd: int, count: int) -> bytes:
        if current_thread() is not main_thread():
            raise OSError("pipe read failed")
        return read(fd, count)

    monkeypatch.setattr("reproproof.environment.os.read", read_or_fail)
    start = monotonic()
    result = subprocess_executor(
        [sys.executable, "-c", "import time;time.sleep(30)"],
        timeout=5,
        output_limit=128,
    )
    assert result.exit_code is None and result.interruption == "read failure"
    assert monotonic() - start < 5


def test_container_probe_emits_stdlib_observations() -> None:
    result = subprocess_executor(
        [sys.executable, "-I", "-B", "-c", CONTAINER_PROBE],
        timeout=5,
        output_limit=OUTPUT_LIMIT,
    )
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert set(data) == {
        "machine",
        "uname",
        "implementation",
        "version_info",
        "soabi",
        "ext_suffix",
        "libc",
        "pointer_bits",
        "platform_tags",
    }
    assert data["implementation"] == sys.implementation.name
    assert data["version_info"][:2] == list(sys.version_info[:2])


def test_python_adapter_injection_and_static_default(tmp_path: Path) -> None:
    executor = FakeExecutor(AVAILABLE, DAEMON, CommandResult(0, payload()))
    adapter = PythonAdapter(prober=lambda target: probe_target(executor, IMAGE, target))
    assert adapter.probe_runtime(tmp_path, TARGET).execution == "native"
    assert PythonAdapter().probe_runtime(tmp_path, TARGET).execution == "unknown"
    assert len(executor.calls) == 3


@pytest.mark.parametrize("scenario", ["success", "missing", "any"])
def test_full_adapter_kit_accepts_injected_probe_profiles(
    tmp_path: Path, scenario: Literal["success", "missing", "any"]
) -> None:
    manifest = "requirements.txt"
    (tmp_path / manifest).write_text("demo==1\n", encoding="utf-8")
    target = TARGET
    if scenario == "success":
        executor = FakeExecutor(AVAILABLE, DAEMON, CommandResult(0, payload()))
    elif scenario == "missing":
        executor = FakeExecutor(CommandResult(1, stderr=b"No such image"))
    else:
        executor = FakeExecutor()
        target = TargetSpec(os="any", cpu="any", runtime="any", abi="any")
    adapter = PythonAdapter(
        prober=lambda request: probe_target(executor, IMAGE, request)
    )
    check_adapter(
        adapter,
        tmp_path,
        AdapterFixture(manifest, (("demo", "==1"),), target, (manifest,)),
    )
    assert len(executor.calls) == {"success": 3, "missing": 1, "any": 0}[scenario]


@pytest.mark.parametrize(
    "overrides", [{"cpu": "386"}, {"os": "any"}, {"cpu": "any"}, {"runtime": "any"}]
)
def test_injected_adapter_returns_unavailable_profile(
    tmp_path: Path, overrides: dict[str, str]
) -> None:
    target = TARGET.model_copy(update=overrides)
    executor = FakeExecutor()
    adapter = PythonAdapter(
        prober=lambda request: probe_target(executor, IMAGE, request)
    )
    profile = adapter.probe_runtime(tmp_path, target)
    assert profile.requested == target
    assert set(profile.observed.model_dump().values()) == {"unknown"}
    assert profile.provenance[0].verdict == "inconclusive"
    assert json.loads(profile.provenance[0].reference)["reason"]
    assert not executor.calls


@pytest.mark.parametrize(
    "platform,architecture,expected",
    [
        (
            "linux/arm64",
            "aarch64",
            "d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35",
        ),
        (
            "linux/ppc64le",
            "ppc64le",
            "916d9f5fca009a95d591ee72fb758d75758923ae9fac57df3899b08eec73cfb4",
        ),
    ],
)
def test_cli_reports_profiles_using_recorded_pins(
    platform: str, architecture: str, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    executor = FakeExecutor(
        AVAILABLE,
        DAEMON,
        CommandResult(
            0,
            payload(
                machine=architecture,
                soabi=f"cpython-312-{architecture}-linux-gnu",
                platform_tags=[f"linux_{architecture}"],
            ),
        ),
    )
    assert main(["--platform", platform], executor=executor) == 0
    profile = EnvironmentProfile.model_validate_json(capsys.readouterr().out)
    assert profile.requested.runtime == "python 3.12"
    assert executor.calls[0][0][-1] == "python@sha256:" + expected


def test_cli_missing_image_exits_nonzero_with_clear_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    executor = FakeExecutor(CommandResult(1, stderr=b"No such image"))
    assert (
        main(
            ["--platform", "linux/arm64", "--image", IMAGE],
            executor=executor,
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "Pinned image is unavailable locally" in captured.err
    assert EnvironmentProfile.model_validate_json(captured.out).execution == "unknown"


def test_probe_sources_have_no_private_patch_paths() -> None:
    pattern = re.compile(
        r"reproproof-" + r"(?:golden|staging)|known[-_]fix|\.patch\b", re.IGNORECASE
    )
    for name in (
        "src/reproproof/environment.py",
        "src/reproproof/adapters/python.py",
        "scripts/probe_environment.py",
    ):
        assert not pattern.search((ROOT / name).read_text(encoding="utf-8"))
