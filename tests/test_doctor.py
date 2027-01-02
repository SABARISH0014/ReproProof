import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from test_cli import help_text, invoke_plain, plain_text
from test_repair import OBSERVATION

from reproproof import doctor, environment, jobs
from reproproof.contracts import EnvironmentProfile, ObservedTarget, TargetSpec
from reproproof.doctor import DoctorReport
from reproproof.environment import (
    CLEANUP_TIMEOUT,
    OUTPUT_LIMIT,
    TIMEOUT,
    CommandExecutor,
    CommandResult,
)
from reproproof.jobs import JobService
from reproproof.targets import PYTHON_DIGESTS
from scripts.check_doctor_output import check_doctor_output

ROOT = Path(__file__).resolve().parents[1]


class DoctorExecutor:
    def __init__(self, issue: str = "") -> None:
        self.issue = issue
        self.calls: list[tuple[str, ...]] = []

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        self.calls.append(tuple(argv))
        assert argv[0] == "docker" and argv[1] in {"version", "image", "run", "rm"}
        assert "--privileged" not in argv and "pull" not in argv
        assert timeout == (CLEANUP_TIMEOUT if argv[1] == "rm" else TIMEOUT)
        assert output_limit == OUTPUT_LIMIT
        if argv[1] == "version":
            assert tuple(argv[2:]) == ("--format", "{{.Server.Os}}/{{.Server.Arch}}")
            return (
                CommandResult(1, stderr=b"private.host.invalid")
                if self.issue == "daemon"
                else CommandResult(
                    0,
                    b"linux/mystery"
                    if self.issue == "unknown-cpu"
                    else b"linux/aarch64",
                )
            )
        if argv[1] == "image":
            assert argv[2] == "inspect" and "python@sha256:" in argv[-1]
            return (
                CommandResult(1, stderr=b"No such image")
                if self.issue == "image"
                else CommandResult(0, b"null")
            )
        if argv[1] == "rm":
            return CommandResult(0, argv[3].encode())
        assert (
            "--pull=never" in argv
            and "--read-only" in argv
            and "--cap-drop=ALL" in argv
        )
        assert argv[argv.index("--network") + 1] == "none"
        cpu = argv[argv.index("--platform") + 1].split("/")[1]
        if self.issue == "format":
            return CommandResult(
                125, stderr=b"exec format error at private.host.invalid"
            )
        if self.issue == "timeout":
            return CommandResult(
                None, interruption="timeout", stderr=b"token=synthetic-secret-value"
            )
        if self.issue == "cancel":
            raise KeyboardInterrupt
        if self.issue == "internal":
            raise RuntimeError("private.host.invalid")
        machine = {
            "arm64": "aarch64",
            "amd64": "x86_64",
            "ppc64le": "ppc64le",
            "riscv64": "riscv64",
            "s390x": "s390x",
        }[cpu]
        observation = json.dumps(OBSERVATION).replace("aarch64", machine).encode()
        return CommandResult(0, observation)


@pytest.fixture
def local_checks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def invoke(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        assert tuple(argv[1:4]) == ("-I", "-B", "-c")
        assert 0 < timeout <= 5 and output_limit == 1024
        calls.append(
            next(name for name, code in doctor.LOCAL_CHECKS.items() if code == argv[-1])
        )
        return CommandResult(0)

    monkeypatch.setattr(doctor, "subprocess_executor", invoke)
    return calls


@pytest.mark.parametrize(
    "targets", [[], ["linux/arm64", "linux/amd64"], ["linux/arm64", "linux/arm64"]]
)
def test_doctor_reports_local_readiness(
    targets: list[str], local_checks: list[str], output_style: None
) -> None:
    fake = DoctorExecutor()
    args = ["doctor", "--json"]
    for target in targets:
        args += ["--target", target]
    response = invoke_plain(args, JobService(executor=fake))
    assert response.exit_code == 0, response.output
    assert response.stderr == ""
    report = DoctorReport.model_validate_json(response.stdout)
    assert report.ready and report.report_version == "1"
    assert report.python_version and report.package_version
    assert [item.target for item in report.checks if item.check == "probe"] == (
        list(dict.fromkeys(targets)) or [f"linux/{cpu}" for cpu in PYTHON_DIGESTS]
    )
    assert (
        next(item.reason for item in report.checks if item.check == "daemon")
        == "Docker daemon linux/arm64"
    )
    assert (
        next(item.status for item in report.checks if item.check == "index") == "warn"
    )
    assert local_checks == ["docker", "temp", "disk"]
    inspected = [argv[-1] for argv in fake.calls if argv[1] == "image"]
    assert inspected == [
        f"python@{PYTHON_DIGESTS[target.split('/')[1]]}"
        for target in (
            list(dict.fromkeys(targets)) or [f"linux/{cpu}" for cpu in PYTHON_DIGESTS]
        )
    ]


@pytest.mark.parametrize(
    ("issue", "reason"),
    [
        ("daemon", "Docker daemon unavailable"),
        ("unknown-cpu", "Docker daemon linux/unknown"),
        ("image", "Pinned image unavailable locally"),
        ("format", "Emulation not registered"),
        ("timeout", "Hardened probe could not confirm the target"),
    ],
)
def test_doctor_failure_is_bounded_and_safe(
    issue: str, reason: str, local_checks: list[str], output_style: None
) -> None:
    fake = DoctorExecutor(issue)
    response = invoke_plain(
        ["doctor", "--target", "linux/ppc64le"], JobService(executor=fake)
    )
    assert response.exit_code == 1
    output = plain_text(response.output)
    assert reason in output and "Summary: checks failed" in output
    if issue == "unknown-cpu":
        assert "fail daemon: Docker daemon linux/unknown" in output
        assert "Use a Docker daemon that reports a supported CPU architecture" in output
    assert "Package index reachability is not checked" in output
    for value in ("Traceback", "private.host.invalid", "synthetic-secret-value"):
        assert value not in output
    if issue == "format":
        assert (
            "docker run --privileged --rm tonistiigi/binfmt --install ppc64le" in output
        )
    if issue in {"daemon", "unknown-cpu", "image"}:
        assert not any(call[1] == "run" for call in fake.calls)
    if issue == "timeout":
        assert fake.calls[-1][1] == "rm"


@pytest.mark.parametrize("check", ["docker", "temp", "disk"])
def test_doctor_fails_when_local_check_is_unavailable(
    check: str, monkeypatch: pytest.MonkeyPatch, output_style: None
) -> None:
    fake = DoctorExecutor()
    monkeypatch.setattr(doctor, "_local", lambda name: check != name)
    response = invoke_plain(
        ["doctor", "--target", "linux/arm64", "--json"], JobService(executor=fake)
    )
    assert response.exit_code == 1
    report = DoctorReport.model_validate_json(response.stdout)
    assert next(item.status for item in report.checks if item.check == check) == "fail"
    if check == "docker":
        assert not fake.calls


@pytest.mark.parametrize(
    ("issue", "target", "code", "message"),
    [
        ("", "linux/unknown", 2, "Unknown Python target"),
        ("cancel", "linux/arm64", 130, "Doctor cancelled."),
        ("internal", "linux/arm64", 4, "Internal error."),
    ],
)
def test_doctor_error_exits(
    issue: str,
    target: str,
    code: int,
    message: str,
    local_checks: list[str],
    output_style: None,
) -> None:
    fake = DoctorExecutor(issue)
    response = invoke_plain(["doctor", "--target", target], JobService(executor=fake))
    assert response.exit_code == code
    assert message in plain_text(response.stderr)
    assert (
        "private.host.invalid" not in response.output
        and "Traceback" not in response.output
    )
    if code == 2:
        assert not fake.calls and not local_checks


def test_doctor_help(output_style: None) -> None:
    output = help_text("doctor")
    assert "--target" in output and "--json" in output and "--image" in output
    assert "0 ready" in output and "130 cancelled" in output


@pytest.mark.parametrize("failed", [True, False])
def test_doctor_model_and_schema_agree_about_readiness(failed: bool) -> None:
    schema = json.loads((ROOT / "docs/reports/doctor-v1.schema.json").read_bytes())
    assert schema == DoctorReport.model_json_schema()
    checks = [
        {"check": "disk", "status": "fail" if failed else "warn", "reason": "Example"}
    ]
    payload = {
        "python_version": "3.12.0",
        "package_version": "0.1.0",
        "ready": not failed,
        "checks": checks,
    }
    assert DoctorReport.model_validate(payload).ready is not failed
    rule = schema["if"]["properties"]["checks"]["contains"]["properties"]["status"][
        "const"
    ]
    branch = "then" if any(item["status"] == rule for item in checks) else "else"
    assert payload["ready"] is schema[branch]["properties"]["ready"]["const"]
    payload["ready"] = failed
    with pytest.raises(ValueError, match="Readiness must agree"):
        DoctorReport.model_validate(payload)
    payload["ready"] = "true"
    with pytest.raises(ValueError, match="valid boolean"):
        DoctorReport.model_validate(payload)


@pytest.mark.parametrize("issue", ["target", "verdict"])
def test_probe_confirmation_requires_both_target_and_verdict(
    issue: str,
    local_checks: list[str],
    monkeypatch: pytest.MonkeyPatch,
    output_style: None,
) -> None:
    actual = doctor.probe_target

    def inconsistent(
        executor: CommandExecutor, image: str, target: TargetSpec
    ) -> EnvironmentProfile:
        profile = actual(executor, image, target)
        if issue == "target":
            return profile.model_copy(
                update={
                    "observed": ObservedTarget(
                        os="linux", cpu="amd64", runtime="python 3.12", abi="unknown"
                    )
                }
            )
        return profile.model_copy(
            update={
                "provenance": (
                    profile.provenance[0].model_copy(
                        update={"verdict": "inconclusive"}
                    ),
                )
            }
        )

    monkeypatch.setattr(doctor, "probe_target", inconsistent)
    response = invoke_plain(
        ["doctor", "--json", "--target", "linux/arm64"],
        JobService(executor=DoctorExecutor()),
    )
    assert response.exit_code == 1
    assert not DoctorReport.model_validate_json(response.stdout).ready


@pytest.mark.parametrize("cpu", ["riscv64", "s390x"])
@pytest.mark.parametrize("repo", ["python", "host:5000/team/python"])
def test_doctor_custom_image(
    cpu: str, repo: str, local_checks: list[str], output_style: None
) -> None:
    fake = DoctorExecutor()
    image = f"{repo}@sha256:" + "a" * 64
    response = invoke_plain(
        ["doctor", "--json", "--target", f"linux/{cpu}", "--image", image],
        JobService(executor=fake),
    )
    assert (
        response.exit_code == 0
        and DoctorReport.model_validate_json(response.stdout).ready
    )
    assert [call[-1] for call in fake.calls if call[1] == "image"] == [image]


@pytest.mark.parametrize(
    "args",
    [
        ["--image", "python@sha256:" + "a" * 64],
        [
            "--target",
            "linux/arm64",
            "--target",
            "linux/arm64",
            "--image",
            "python@sha256:" + "a" * 64,
        ],
        ["--target", "linux/arm64", "--image", "python:latest"],
        *[
            ["--target", "linux/arm64", "--image", image]
            for image in (
                "host:5000/team/python:latest@sha256:" + "a" * 64,
                "Host:5000/team/python@sha256:" + "a" * 64,
                "host:5000/team/python@sha256:" + "a" * 63,
                "user@host:5000/team/python@sha256:" + "a" * 64,
                "https://host:5000/team/python@sha256:" + "a" * 64,
            )
        ],
    ],
)
def test_doctor_validates_image_before_checks(
    args: list[str], local_checks: list[str], output_style: None
) -> None:
    fake = DoctorExecutor()
    response = invoke_plain(["doctor", *args], JobService(executor=fake))
    assert response.exit_code == 2 and not local_checks and not fake.calls


@pytest.mark.parametrize(
    ("free", "expected"), [(512 * 1024**2 - 1, 1), (512 * 1024**2, 0)]
)
def test_disk_boundary(free: int, expected: int) -> None:
    setup = (
        "import shutil,tempfile; tempfile.gettempdir = lambda: 'unused'; "
        f"shutil.disk_usage = lambda _: type('Disk', (), {{'free': {free}}})(); "
    )
    check = subprocess.run(
        [sys.executable, "-I", "-B", "-c", setup + doctor.LOCAL_CHECKS["disk"]],
        timeout=5,
        check=False,
    )
    assert check.returncode == expected


def test_local_oserror_is_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*args: object, **kwargs: object) -> CommandResult:
        raise OSError("synthetic error")

    monkeypatch.setattr(doctor, "subprocess_executor", unavailable)
    assert doctor._local("temp") is False


def test_default_doctor_path_issues_only_exact_docker_commands(
    monkeypatch: pytest.MonkeyPatch,
    output_style: None,
) -> None:
    fake = DoctorExecutor("timeout")

    def capture(
        argv: Sequence[str], *, timeout: float, output_limit: int, **kwargs: object
    ) -> CommandResult:
        if argv[0] == sys.executable:
            assert tuple(argv[1:4]) == ("-I", "-B", "-c")
            return CommandResult(0)
        return fake(argv, timeout=timeout, output_limit=output_limit)

    monkeypatch.setattr(environment, "_capture_process", capture)
    monkeypatch.setattr(jobs, "_capture_process", capture)
    response = invoke_plain(["doctor", "--json", "--target", "linux/arm64"])
    assert response.exit_code == 1
    version = ("docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}")
    image = f"python@{PYTHON_DIGESTS['arm64']}"
    name = fake.calls[3][5]
    assert name.startswith("reproproof-probe-")
    assert fake.calls == [
        version,
        ("docker", "image", "inspect", "--format", "{{json .Config.Volumes}}", image),
        version,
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
            image,
            "-I",
            "-B",
            "-c",
            environment.CONTAINER_PROBE,
        ),
        ("docker", "rm", "--force", name),
    ]


@pytest.mark.parametrize(
    ("code", "ready", "expected"),
    [
        (0, True, None),
        (1, False, None),
        (0, False, "readiness"),
        (1, True, "readiness"),
        (4, False, "exit status"),
        (0, "true", "JSON Schema"),
    ],
)
def test_ci_doctor_smoke_validates_exit_and_json(
    code: int, ready: bool | str, expected: str | None
) -> None:
    def invoke(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        assert tuple(args) == ("reproproof", "doctor", "--json")
        return subprocess.CompletedProcess(
            args,
            code,
            stdout=json.dumps(
                {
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
            ).encode(),
        )

    if expected is None:
        check_doctor_output(invoke)
    else:
        with pytest.raises(ValueError, match=expected):
            check_doctor_output(invoke)


@pytest.mark.parametrize("mutation", ["utf16", "invalid-utf8", "extra", "nested-extra"])
def test_ci_doctor_smoke_requires_utf8_and_closed_schema(mutation: str) -> None:
    check = {"check": "docker", "status": "ok", "reason": "Synthetic"}
    payload: dict[str, object] = {
        "python_version": "3.12.0",
        "package_version": "0.1.0",
        "ready": True,
        "checks": [check],
    }
    if mutation == "extra":
        payload["unexpected"] = "private"
    if mutation == "nested-extra":
        check["unexpected"] = "private"
    content = json.dumps(payload).encode("utf-16" if mutation == "utf16" else "utf-8")
    if mutation == "invalid-utf8":
        content = content.replace(b"Synthetic", b"\xff")
    with pytest.raises(
        ValueError, match="JSON Schema" if "extra" in mutation else "utf-8"
    ):
        check_doctor_output(
            lambda args: subprocess.CompletedProcess(args, 0, stdout=content)
        )
