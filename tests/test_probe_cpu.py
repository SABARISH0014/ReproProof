import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import probe_cpu


def event(field: str, value: object) -> str:
    return probe_cpu.EVENT_PREFIX + json.dumps({field: value}) + "\n"


def test_parse_manifest_filters_os_architecture_and_arm_variant() -> None:
    index = {
        "manifests": [
            {
                "digest": "sha256:native",
                "platform": {
                    "os": "linux",
                    "architecture": "arm64",
                    "variant": "v8",
                },
            },
            {
                "digest": "sha256:x86",
                "platform": {"os": "linux", "architecture": "amd64"},
            },
            {
                "digest": "sha256:v7",
                "platform": {
                    "os": "linux",
                    "architecture": "arm",
                    "variant": "v7",
                },
            },
            {
                "digest": "sha256:v6",
                "platform": {
                    "os": "linux",
                    "architecture": "arm",
                    "variant": "v6",
                },
            },
            {
                "digest": "sha256:windows",
                "platform": {"os": "windows", "architecture": "amd64"},
            },
            {
                "digest": "sha256:attestation",
                "platform": {"os": "unknown", "architecture": "unknown"},
            },
        ]
    }
    assert probe_cpu.parse_manifest(json.dumps(index)) == {
        "linux/arm64": "sha256:native",
        "linux/amd64": "sha256:x86",
        "linux/arm/v7": "sha256:v7",
    }
    with pytest.raises(TypeError, match="image index"):
        probe_cpu.parse_manifest('{"schemaVersion": 2}')


@pytest.mark.parametrize(
    ("code", "output", "binary", "status"),
    [
        (0, "", True, "installed"),
        (1, "ERROR: No matching distribution found for numpy", True, "no_wheel"),
        (
            1,
            "ERROR: No matching distribution found for numpy-extra",
            True,
            "install_failed",
        ),
        (
            1,
            "Connection refused\nERROR: No matching distribution found for numpy",
            True,
            "install_failed",
        ),
        (1, "ERROR: No matching distribution found for numpy", False, "install_failed"),
    ],
)
def test_install_status(code: int, output: str, binary: bool, status: str) -> None:
    assert probe_cpu.classify_install(code, output, "numpy", binary) == status


def test_pip_report_identifies_requested_wheel(monkeypatch: pytest.MonkeyPatch) -> None:
    def install(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert "--only-binary=:all:" in command
        assert command[-1] == "pyyaml"
        report = Path(command[command.index("--report") + 1])
        report.write_text(
            json.dumps(
                {
                    "install": [
                        {"metadata": {"name": "unrelated"}},
                        {
                            "metadata": {"name": "PyYAML"},
                            "download_info": {
                                "url": "https://example.test/PyYAML-6-py3-none-any.whl?ignored"
                            },
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(probe_cpu.subprocess, "run", install)
    result = probe_cpu.pip_install("pyyaml")
    assert result["status"] == "installed"
    assert result["wheel_filename"] == "PyYAML-6-py3-none-any.whl"
    assert result["source_filename"] is None
    assert result["seconds"] >= 0


@pytest.mark.parametrize(
    ("sample_status", "package_status", "expected"),
    [
        ("ok", "installed", "ok"),
        ("ok", "no_wheel", "partial"),
        ("error", "installed", "error"),
        ("timeout", "installed", "timeout"),
    ],
)
def test_platform_status(
    sample_status: str, package_status: str, expected: str
) -> None:
    samples = [
        {"status": sample_status, "pure_python_install": {"status": "installed"}}
    ]
    packages = {
        "numpy": {
            "status": package_status,
            "wheel_filename": "numpy.whl",
            "functional_check": True,
        }
    }
    assert probe_cpu.platform_status(samples, {"tags": ["tag"]}, packages) == expected


def test_timeout_force_removes_only_its_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Mock(
        side_effect=[
            subprocess.TimeoutExpired(
                "docker", 600, output=event("worker_started", 104).encode()
            ),
            subprocess.CompletedProcess("docker", 0, stdout="", stderr=""),
        ]
    )
    monkeypatch.setattr(probe_cpu.subprocess, "run", run)
    monkeypatch.setattr(probe_cpu, "time", lambda: 100)
    sample, events = probe_cpu.run_sample(
        "docker", "linux/amd64", "sha256:test", "script", True
    )

    invoke, cleanup = run.call_args_list
    command = invoke.args[0]
    name = command[command.index("--name") + 1]
    assert command[:11] == [
        "docker",
        "run",
        "--rm",
        "--platform",
        "linux/amd64",
        "--memory",
        "2g",
        "--cpus",
        "2",
        "--pids-limit",
        "256",
    ]
    assert command[13:] == [
        "-i",
        "python:3.12-slim@sha256:test",
        "python",
        "-",
        "--worker",
        "full",
    ]
    assert invoke.kwargs["timeout"] == 600 and invoke.kwargs["input"] == "script"
    assert cleanup.args[0] == ["docker", "rm", "-f", name]
    assert sample["status"] == "timeout" and sample["cleanup_confirmed"] is True
    assert sample["startup_seconds"] == 4 and sample["exit_code"] is None
    assert events == {"worker_started": 104}


def test_evidence_shape_and_sample_medians(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    index = {
        "manifests": [
            {
                "platform": {"os": "linux", "architecture": "arm64"},
                "digest": "sha256:control",
            }
        ]
    }
    environment = {
        "tags": ["example-tag"],
        "soabi": "example-abi",
        "machine": "aarch64",
    }
    wheel = {
        "status": "installed",
        "wheel_filename": "package.whl",
        "functional_check": True,
    }
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess(
                "inspect", 0, stdout=json.dumps(index), stderr=""
            ),
            *[
                subprocess.CompletedProcess(
                    "run",
                    0,
                    stderr="",
                    stdout=event("worker_started", 100 + startup)
                    + event("pure_python", {"status": "installed", "seconds": install})
                    + (
                        event("environment", environment)
                        + "".join(
                            event(package, wheel) for package in probe_cpu.PACKAGES
                        )
                        if index == 0
                        else ""
                    ),
                )
                for index, (startup, install) in enumerate(((4, 3), (1, 1), (2, 2)))
            ],
        ]
    )
    monkeypatch.setattr(probe_cpu, "ROOT", tmp_path)
    monkeypatch.setattr(probe_cpu.platform, "machine", lambda: "ARM64")
    monkeypatch.setattr(probe_cpu.shutil, "which", lambda _: "docker")
    monkeypatch.setattr(probe_cpu, "time", lambda: 100)
    monkeypatch.setattr(probe_cpu.subprocess, "run", run)

    probe_cpu.main()

    assert run.call_args_list[0].args[0] == [
        "docker",
        "buildx",
        "imagetools",
        "inspect",
        "--raw",
        "python:3.12-slim",
    ]
    assert [call.args[0][-1] for call in run.call_args_list[1:]] == [
        "full",
        "timing",
        "timing",
    ]
    directory = tmp_path / "docs" / "evidence"
    summary = json.loads((directory / "s2_summary.json").read_text(encoding="utf-8"))
    assert len(summary["platforms"]) == len(probe_cpu.PLATFORMS)
    native, absent = summary["platforms"][:2]
    assert native == json.loads(
        (directory / "s2_linux_arm64.json").read_text(encoding="utf-8")
    )
    assert (
        native["image_digest"] == "sha256:control" and native["execution"] == "native"
    )
    assert native["status"] == "ok" and native["environment"] == environment
    assert native["packages"] == dict.fromkeys(probe_cpu.PACKAGES, wheel)
    assert native["timings"]["startup_median_seconds"] == 2
    assert native["timings"]["pure_python_install_median_seconds"] == 2
    assert len(native["timings"]["samples"]) == 3
    assert datetime.fromisoformat(native["timestamp_utc"]).utcoffset() == timedelta(0)
    assert absent["status"] == "no_image" and absent["execution"] == "emulated"
    assert absent["image_digest"] is absent["environment"] is None
    assert (directory / "s2_linux_arm_v7.json").is_file()


def test_worker_checks_wheels_and_tries_one_source_install(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install = Mock(
        side_effect=[
            {"status": "installed"},
            {"status": "no_wheel"},
            {"status": "no_wheel"},
            {"status": "installed"},
            {"status": "installed", "source_filename": "markupsafe.tar.gz"},
        ]
    )
    check = Mock(return_value=True)
    monkeypatch.setattr(probe_cpu, "pip_install", install)
    monkeypatch.setattr(probe_cpu, "functional_check", check)
    monkeypatch.setattr(probe_cpu, "observe_environment", lambda: {"tags": []})
    probe_cpu.container_worker(full_probe=True)
    assert [call.args[0] for call in install.call_args_list] == [
        "six",
        "markupsafe",
        "pyyaml",
        "numpy",
        "markupsafe",
    ]
    assert install.call_args.kwargs == {"binary": False, "timeout": 300}
    assert [call.args[0] for call in check.call_args_list] == ["numpy", "markupsafe"]
    reports = probe_cpu.read_events(capsys.readouterr().out)
    assert reports["markupsafe"]["status"] == "no_wheel"
    assert reports["source_fallback"]["package"] == "markupsafe"
    assert reports["source_fallback"]["functional_check"] is True


def test_docker_unavailable_writes_reports(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run = Mock()
    monkeypatch.setattr(probe_cpu, "ROOT", tmp_path)
    monkeypatch.setattr(probe_cpu.shutil, "which", lambda _: None)
    monkeypatch.setattr(probe_cpu.subprocess, "run", run)

    probe_cpu.main()

    run.assert_not_called()
    reports = list((tmp_path / "docs" / "evidence").glob("s2_*.json"))
    assert len(reports) == len(probe_cpu.PLATFORMS) + 1
    for path in reports:
        record = json.loads(path.read_text(encoding="utf-8"))
        if path.name != "s2_summary.json":
            assert record["status"] == "unavailable"
            assert record["image_digest"] is None
            assert record["timings"]["samples"] == []
