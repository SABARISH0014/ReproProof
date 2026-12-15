import json
import subprocess
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest

from scripts import probe_toolchains as probe

DIGEST = "sha256:" + "a" * 64
TOKEN = "a" * 32
OBSERVATIONS = (
    "S4_MACHINE aarch64\n"
    "S4_VERSION python=Python 3.12.16\n"
    "S4_VERSION pip=pip 26.0\n"
    "S4_FIXTURE_NS 2500000000\n"
)


def marked(output: str, token: str = TOKEN) -> str:
    return "".join(f"{token} {line}\n" for line in output.splitlines())


def manifest() -> str:
    return json.dumps(
        {
            "manifests": [
                {
                    "platform": {
                        "os": "linux",
                        "architecture": "arm64",
                        "variant": "v8",
                    },
                    "digest": DIGEST,
                },
                {
                    "platform": {"os": "windows", "architecture": "amd64"},
                    "digest": DIGEST,
                },
                {
                    "platform": {"os": "linux", "architecture": "amd64"},
                    "digest": "sha256:invalid",
                },
                {
                    "platform": {
                        "os": "linux",
                        "architecture": "arm64",
                        "variant": "v9",
                    },
                    "digest": "sha256:" + "b" * 64,
                },
                {
                    "platform": {"os": "unknown", "architecture": "unknown"},
                    "digest": DIGEST,
                },
            ]
        }
    )


def test_parse_versioned_tag_and_platform_digests() -> None:
    assert (
        probe.parse_base_tag("ARG BASE_IMAGE=python:3.12.16-slim\nFROM ${BASE_IMAGE}\n")
        == "python:3.12.16-slim"
    )
    assert probe.parse_digests(manifest()) == {"arm64": DIGEST}
    with pytest.raises(TypeError, match="image index"):
        probe.parse_digests('{"schemaVersion": 2}')


@pytest.mark.parametrize(
    "base",
    ["python", "python:latest", "node:slim", "python:3.12-slim", "python:3.12.16 slim"],
)
def test_base_tag_rejects_floating_or_malformed_reference(base: str) -> None:
    with pytest.raises(ValueError, match="versioned"):
        probe.parse_base_tag(f"ARG BASE_IMAGE={base}\n")


def test_parse_versions_ignores_noise_and_preserves_missing_fields() -> None:
    sample = probe.parse_sample(
        "unstructured registry output\nS4_MACHINE x86_64\nS4_FIXTURE_NS 999\n"
        + marked("S4_MACHINE unknown\n", "wrong-token")
        + marked(
            "S4_VERSION unwanted=secret\n"
            "S4_VERSION java=\nS4_VERSION mvn=\x1b[0mApache Maven 3.10.2\x1b[0m\n"
        )
        + marked(OBSERVATIONS)
        + marked(
            "S4_MACHINE x86_64\nS4_FIXTURE_NS 999\nS4_VERSION python=Spoofed\n"
            "S4_VERSION java=Late value\n"
        ),
        ("java", "mvn", "python"),
        TOKEN,
    )
    assert sample.machine == "aarch64"
    assert sample.tool_versions == {
        "java": None,
        "mvn": "Apache Maven 3.10.2",
        "python": "Python 3.12.16",
    }
    assert sample.fixture_seconds == 2.5


def test_version_cap_and_pip_path_is_removed() -> None:
    sample = probe.parse_sample(
        marked(
            "S4_VERSION pip=pip 26.0.1 from /private/site-packages/pip (python 3.12)\n"
            f"S4_VERSION gcc={'x' * 150}\n"
        ),
        ("pip", "gcc"),
        TOKEN,
    )
    assert sample.tool_versions == {"pip": "26.0.1", "gcc": "x" * 100}


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (OBSERVATIONS.replace("aarch64", "x86_64"), "ArchitectureMismatch"),
        (OBSERVATIONS.replace("S4_MACHINE aarch64\n", ""), "MissingObservation"),
        (OBSERVATIONS.replace("S4_FIXTURE_NS 2500000000\n", ""), "MissingObservation"),
    ],
)
def test_rejects_wrong_architecture_or_missing_observation(
    monkeypatch: pytest.MonkeyPatch, output: str, expected: str
) -> None:
    def execute(command: list[str], timeout: int) -> probe.Command:
        return probe.Command(2, marked(output, command[-1]))

    monkeypatch.setattr(probe, "run_command", execute)
    monkeypatch.setattr(probe, "cleanup_container", Mock(return_value=True))
    sample = probe.run_sample("docker", "fixture", "arm64", ("python",))
    assert sample.error_class == expected


def test_all_fixtures_pass_but_missing_tool_version_is_partial() -> None:
    evidence = probe.Evidence(
        "python", "linux/arm64", "python:3.12.16-slim", {"pip": None}
    )
    evidence.fixture_samples = [
        probe.Sample("aarch64", {"pip": None}, 2.5) for _ in range(3)
    ]
    probe.summarize(evidence)
    assert evidence.status == "partial"
    assert evidence.error_class == "MissingObservation"
    assert evidence.fixture_median_seconds == 2.5


@pytest.mark.parametrize(
    ("errors", "status", "category", "expected_median"),
    [
        ([None, None, None], "ok", None, 2.0),
        ([None, "CalledProcessError", None], "partial", "CalledProcessError", 2.0),
        ([None, "TimeoutExpired", None], "timeout", "TimeoutExpired", 2.0),
        (["CalledProcessError"] * 3, "error", "CalledProcessError", None),
        (["ArchitectureMismatch", None, None], "error", "ArchitectureMismatch", 2.5),
    ],
)
def test_status_and_median(
    errors: list[str | None],
    status: str,
    category: str | None,
    expected_median: float | None,
) -> None:
    evidence = probe.Evidence(
        "python", "linux/arm64", "python:3.12-slim", {"python": None}
    )
    evidence.fixture_samples = [
        probe.Sample("aarch64", {"python": "Python 3.12"}, float(index), error)
        for index, error in enumerate(errors, 1)
    ]
    probe.summarize(evidence)
    assert evidence.status == status and evidence.error_class == category
    assert evidence.fixture_median_seconds == expected_median


def test_timeout_cleans_only_the_named_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execute = Mock(
        side_effect=[
            subprocess.TimeoutExpired(
                "docker", 900, output=marked(OBSERVATIONS).encode()
            ),
            subprocess.CompletedProcess("docker", 0, stdout="", stderr=""),
        ]
    )
    monkeypatch.setattr(
        probe, "uuid4", Mock(side_effect=[UUID(int=1), UUID(hex=TOKEN)])
    )
    monkeypatch.setattr(probe.subprocess, "run", execute)
    sample = probe.run_sample("docker", "fixture-image", "arm64", ("python", "pip"))

    invoke, cleanup = execute.call_args_list
    command = invoke.args[0]
    assert command == [
        "docker",
        "run",
        "--rm",
        "--platform",
        "linux/arm64",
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
        "--name",
        f"reproproof-s4-{UUID(int=1).hex}",
        "--pull=never",
        "fixture-image",
        TOKEN,
    ]
    assert invoke.kwargs["timeout"] == 900
    assert cleanup.args[0] == [
        "docker",
        "rm",
        "-f",
        command[command.index("--name") + 1],
    ]
    assert sample.error_class == "TimeoutExpired" and sample.cleanup_confirmed is True
    assert sample.tool_versions["python"] == "Python 3.12.16"


def test_interrupt_cleans_and_retries_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    execute = Mock(
        side_effect=[
            KeyboardInterrupt(),
            subprocess.CompletedProcess("docker", 1, stdout="", stderr="retryable"),
            subprocess.CompletedProcess("docker", 0, stdout="", stderr=""),
        ]
    )
    monkeypatch.setattr(probe.subprocess, "run", execute)
    with pytest.raises(KeyboardInterrupt):
        probe.run_sample("docker", "fixture", "arm64", ("python",))
    launch, cleanup, retry = [call.args[0] for call in execute.call_args_list]
    assert (
        cleanup == retry == ["docker", "rm", "-f", launch[launch.index("--name") + 1]]
    )


def test_cleanup_failure_is_reported_after_one_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execute = Mock(
        side_effect=[
            subprocess.TimeoutExpired("docker", 900),
            subprocess.CompletedProcess("docker", 1, stdout="", stderr="failure"),
            subprocess.TimeoutExpired("docker", 15),
        ]
    )
    monkeypatch.setattr(probe.subprocess, "run", execute)
    sample = probe.run_sample("docker", "fixture", "arm64", ("python",))
    assert execute.call_count == 3
    assert sample.error_class == "TimeoutExpired" and sample.cleanup_confirmed is False


def test_build_timeout_skips_fixture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    execute = Mock(return_value=probe.Command(900, "", "TimeoutExpired"))
    sample = Mock()
    monkeypatch.setattr(probe, "run_command", execute)
    monkeypatch.setattr(probe, "run_sample", sample)
    evidence = probe.Evidence(
        "python", "linux/arm64", "python:3.12.16-slim", {}, base_digest=DIGEST
    )
    probe.probe_image("docker", "arm64", evidence, tmp_path)
    assert evidence.status == "timeout" and evidence.error_class == "TimeoutExpired"
    assert evidence.build_seconds == 900 and evidence.fixture_samples == []
    sample.assert_not_called()


def test_cpp_requires_lock_and_resolves_both_base_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_stage = probe.stage_context

    def stage(context: Path, ecosystem: str) -> None:
        original_stage(context, ecosystem)
        (context / "fixture" / "requirements-tools.txt").write_text(
            "# fixture lock", encoding="utf-8"
        )

    def stage_without_lock(context: Path, ecosystem: str) -> None:
        stage(context, ecosystem)
        (context / "fixture" / "requirements-tools.txt").unlink()

    execute = Mock()
    monkeypatch.setattr(probe, "run_command", execute)
    monkeypatch.setattr(probe, "stage_context", stage_without_lock)
    assert {cell.error_class for cell in probe.probe_toolchain("cpp", "docker")} == {
        "MissingToolchainLock"
    }
    execute.assert_not_called()

    monkeypatch.setattr(probe, "stage_context", stage)
    runtime_digest = "sha256:" + "c" * 64
    execute.side_effect = [
        probe.Command(1, manifest()),
        probe.Command(1, manifest().replace(DIGEST, runtime_digest)),
        probe.Command(3, "", "CalledProcessError"),
    ]
    native, absent = probe.probe_toolchain("cpp", "docker")
    assert (
        native.base_digest == DIGEST and native.python_runtime_digest == runtime_digest
    )
    assert absent.status == "unresolved"
    build = execute.call_args.args[0]
    assert f"BASE_IMAGE=gcc@{DIGEST}" in build
    assert f"PYTHON_IMAGE=python@{runtime_digest}" in build


def test_evidence_files_and_digest_build_arguments(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    original_root = probe.ROOT
    original_stage = probe.stage_context
    toolchain = probe.TOOLCHAINS["python"]
    monkeypatch.setattr(probe, "ROOT", tmp_path)
    monkeypatch.setattr(probe, "TOOLCHAINS", {"python": toolchain})
    monkeypatch.setattr(probe.shutil, "which", lambda _: "docker")

    def stage(context: Path, ecosystem: str) -> None:
        with monkeypatch.context() as local:
            local.setattr(probe, "ROOT", original_root)
            original_stage(context, ecosystem)
        assert {
            p.relative_to(context).as_posix() for p in context.rglob("*") if p.is_file()
        } == {
            "Dockerfile",
            "run.sh",
            "fixture/requirements.txt",
            "fixture/check.sh",
            "fixture/verify_six.py",
        }

    def sample_output(command: list[str], timeout: int) -> probe.Command:
        return probe.Command(3, marked(OBSERVATIONS, command[-1]))

    execute = Mock(
        side_effect=[
            probe.Command(0.5, manifest()),
            probe.Command(4.25, ""),
            *[sample_output] * 3,
        ]
    )

    def run(command: list[str], timeout: int) -> probe.Command:
        result = execute(command, timeout)
        return result(command, timeout) if callable(result) else result

    monkeypatch.setattr(probe, "stage_context", stage)
    monkeypatch.setattr(probe, "run_command", run)
    monkeypatch.setattr(probe, "cleanup_container", Mock(return_value=True))
    probe.main([])
    assert execute.call_args_list[0].args[0] == [
        "docker",
        "buildx",
        "imagetools",
        "inspect",
        "--raw",
        "python:3.12.16-slim",
    ]
    build = execute.call_args_list[1].args[0]
    assert build[3:6] == ["--platform", "linux/arm64", "--load"]
    assert f"BASE_IMAGE=python@{DIGEST}" in build
    assert execute.call_count == 5
    directory = tmp_path / "docs" / "evidence"
    native = json.loads(
        (directory / "s4_python_arm64.json").read_text(encoding="utf-8")
    )
    absent = json.loads(
        (directory / "s4_python_amd64.json").read_text(encoding="utf-8")
    )
    summary = json.loads((directory / "s4_summary.json").read_text(encoding="utf-8"))
    assert summary["cells"] == [native, absent]
    assert (
        native["base_tag"] == "python:3.12.16-slim" and native["base_digest"] == DIGEST
    )
    assert native["build_seconds"] == 4.25 and native["fixture_median_seconds"] == 2.5
    assert native["status"] == "ok" and native["machine"] == "aarch64"
    assert len(native["fixture_samples"]) == 3
    assert (
        absent["status"] == "unresolved"
        and absent["error_class"] == "PlatformManifestUnavailable"
    )
    assert absent["build_seconds"] is absent["base_digest"] is absent["machine"] is None
    assert absent["tool_versions"] == {"python": None, "pip": None}


def test_cli_runs_only_rust_amd64(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    images = json.loads(manifest())
    images["manifests"].append(
        {"platform": {"os": "linux", "architecture": "amd64"}, "digest": DIGEST}
    )
    inspect = Mock(return_value=probe.Command(0.5, json.dumps(images)))
    build = Mock()
    monkeypatch.setattr(probe.shutil, "which", Mock(return_value="docker"))
    monkeypatch.setattr(probe, "run_command", inspect)
    monkeypatch.setattr(probe, "probe_image", build)
    probe.main(
        [
            "--ecosystem",
            "rust",
            "--platform",
            "linux/amd64",
            "--output-dir",
            str(tmp_path),
        ]
    )
    inspect.assert_called_once()
    assert "rust:" in inspect.call_args.args[0][-1]
    build.assert_called_once()
    assert build.call_args.args[:2] == ("docker", "amd64")
    assert {path.name for path in tmp_path.iterdir()} == {
        "s4_rust_amd64.json",
        "s4_summary.json",
    }
    cell = json.loads((tmp_path / "s4_rust_amd64.json").read_bytes())
    assert (cell["ecosystem"], cell["platform"], cell["base_digest"]) == (
        "rust",
        "linux/amd64",
        DIGEST,
    )
