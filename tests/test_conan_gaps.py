import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import conan_probe_inner as inner
from scripts import find_conan_gaps as host

INVALID_REASON = "Current cppstd (98) is lower than the required C++ standard (11)."


def completed(
    out: str = "", err: str = "", status: int = 0
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], status, out, err)


def invalid(reference: str) -> subprocess.CompletedProcess[str]:
    return completed(
        err=f"ERROR: There are invalid packages:\n{reference}: Invalid: {INVALID_REASON}",
        status=1,
    )


def listing(package: str, *versions: str) -> subprocess.CompletedProcess[str]:
    return completed(
        json.dumps(
            {"conancenter": {f"{package}/{version}": {} for version in versions}}
        )
    )


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (completed(err="Install finished successfully"), ("ok", "")),
        (invalid("ctre/1.0"), ("invalid", INVALID_REASON)),
        (
            completed(err="Missing binary", status=1),
            ("missing_binary", "Missing binary"),
        ),
        (
            completed(err="ERROR: Package 'ctre/1.0' not resolved", status=1),
            ("conan", "ERROR: Package 'ctre/1.0' not resolved"),
        ),
        (
            completed(err="Temporary failure in name resolution", status=1),
            ("infrastructure", "Temporary failure in name resolution"),
        ),
        (completed(err="timed out", status=1), ("infrastructure", "timed out")),
        (
            completed(err="Connection refused", status=1),
            ("infrastructure", "Connection refused"),
        ),
    ],
)
def test_install_classification(
    result: subprocess.CompletedProcess[str], expected: tuple[str, str]
) -> None:
    assert inner.install_result(result, "ctre/1.0") == expected


def test_list_preserves_remote_order_and_filters_unrelated_references() -> None:
    payload: dict[str, dict[str, dict[str, str]]] = {
        "conancenter": {
            "ctre/1.0": {},
            "eigen/5.0": {},
            "ctre/1.10": {},
            "ctre/1.2": {},
        }
    }
    assert inner.listed_versions(json.dumps(payload), "ctre") == ["1.0", "1.10", "1.2"]
    with pytest.raises(TypeError, match="Missing ConanCenter"):
        inner.listed_versions('{"other-remote": {}}', "ctre")


@pytest.fixture
def profile(tmp_path: Path) -> Path:
    path = tmp_path / "profile"
    path.write_text(host.PROFILE, encoding="utf-8")
    return path


def test_inner_report_early_stop_window_and_error_isolation(
    profile: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plans = iter(
        [
            completed("Conan version 2.35.0\n"),
            listing("ok", "1", "2", "3-rc"),
            completed(err="Install finished successfully"),
            listing("gap", "1", "2", "3"),
            invalid("gap/3"),
            completed(err="Install finished successfully"),
            listing("limited", "1", "2", "3"),
            invalid("limited/3"),
            invalid("limited/2"),
            listing("binary", "1", "2", "3"),
            invalid("binary/3"),
            completed(err="Missing binary", status=1),
            completed(err="ERROR: Package 'missing/*' not resolved", status=1),
            listing("network", "1", "2"),
            completed(err="Temporary failure in name resolution", status=1),
            completed("not JSON"),
            listing("empty"),
            listing("last", "1"),
            completed(err="Install finished successfully"),
        ]
    )
    runner = Mock(side_effect=plans)
    packages = [
        "ok",
        "gap",
        "limited",
        "binary",
        "missing",
        "network",
        "malformed",
        "empty",
        "last",
        "last",
    ]
    report = inner.discover(packages, profile, tmp_path, limit=2, runner=runner)
    assert next(plans, None) is None
    assert [row["package"] for row in report["ok_packages"]] == ["ok", "last"]
    assert report["candidates"] == [
        {
            "package": "gap",
            "latest_version": "3",
            "latest_reason": INVALID_REASON,
            "newest_older_ok_version": "2",
            "gap_range": ">2,<=3",
            "versions_examined": 2,
        }
    ]
    assert report["never_available"] == [
        {
            "package": "limited",
            "latest_version": "3",
            "latest_reason": INVALID_REASON,
            "versions_examined": 2,
        }
    ]
    assert report["missing_binary"][0]["package"] == "binary"
    assert report["missing_binary"][0]["version"] == "2"
    assert [(row["package"], row["kind"]) for row in report["errors"]] == [
        ("missing", "conan"),
        ("network", "infrastructure"),
        ("malformed", "conan"),
        ("empty", "conan"),
    ]
    assert report["errors"][1]["error"] == "Temporary failure in name resolution"
    assert report["skipped_releases"] == {"ok": ["3-rc"]}
    assert report["tool_versions"]["conan"] == "2.35.0"
    assert report["profile"] == {
        "os": "Linux",
        "arch": "armv8",
        "compiler": "gcc",
        "compiler.version": "14",
        "compiler.libcxx": "libstdc++11",
        "compiler.cppstd": "gnu17",
        "build_type": "Release",
    }
    assert "window" in report["never_available_note"]
    calls = [call.args for call in runner.call_args_list]
    assert all(env["CONAN_HOME"] == str(tmp_path / "conan-home") for _, env in calls)
    assert calls[1][0] == ["list", "ok/*", "-r=conancenter", "--format=json"]
    assert calls[2][0] == [
        "install",
        "--requires=ok/2",
        "--build=never",
        "--output-folder",
        str(tmp_path / "out"),
        f"-pr:h={profile}",
        f"-pr:b={profile}",
    ]
    assert [command[1] for command, _ in calls if command[0] == "install"] == [
        "--requires=ok/2",
        "--requires=gap/3",
        "--requires=gap/2",
        "--requires=limited/3",
        "--requires=limited/2",
        "--requires=binary/3",
        "--requires=binary/2",
        "--requires=network/2",
        "--requires=last/1",
    ]
    assert capsys.readouterr().err.splitlines() == [
        "ok: 1 versions examined, ok",
        "gap: 2 versions examined, candidate",
        "limited: 2 versions examined, never_available",
        "binary: 2 versions examined, missing_binary",
        "missing: 0 versions examined, error",
        "network: 1 versions examined, error",
        "malformed: 0 versions examined, error",
        "empty: 0 versions examined, error",
        "last: 1 versions examined, ok",
    ]


def test_prerelease_opt_in_uses_list_order(profile: Path, tmp_path: Path) -> None:
    runner = Mock(
        side_effect=[
            completed("Conan version 2.35.0"),
            listing("ctre", "1.2", "1.10", "1.2-pre"),
            completed(err="Install finished successfully"),
        ]
    )
    report = inner.discover(
        ["ctre"], profile, tmp_path, include_prereleases=True, runner=runner
    )
    assert report["skipped_releases"] == {}
    assert report["ok_packages"][0]["latest_version"] == "1.2-pre"


def test_listing_infrastructure_error_is_isolated(
    profile: Path, tmp_path: Path
) -> None:
    runner = Mock(
        side_effect=[
            completed("Conan version 2.35.0"),
            completed(err="Connection refused", status=1),
            listing("eigen", "1"),
            completed(err="Install finished successfully"),
        ]
    )
    report = inner.discover(["ctre", "eigen"], profile, tmp_path, runner=runner)
    assert report["errors"] == [
        {
            "package": "ctre",
            "versions_examined": 0,
            "kind": "infrastructure",
            "error": "Connection refused",
        }
    ]
    assert report["ok_packages"][0]["package"] == "eigen"


def test_host_docker_command_and_report(
    profile: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    packages = tmp_path / "packages.txt"
    packages.write_text("# comment\neigen # inline\n", encoding="utf-8")
    report = inner.discover(
        ["ctre"],
        profile,
        tmp_path,
        runner=Mock(
            side_effect=[
                completed("Conan version 2.35.0"),
                listing("ctre", "1", "2"),
                invalid("ctre/2"),
                completed(err="Install finished successfully"),
            ]
        ),
    )
    capsys.readouterr()
    mounted: list[Path] = []

    def docker(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        mount = Path(command[17].removesuffix(":/in:ro"))
        mounted.append(mount)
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
            "-v",
            f"{mount}:/in:ro",
            "python:custom",
            "sh",
            "-c",
            host.BOOTSTRAP,
        ]
        assert timeout == 90
        assert {file.name for file in mount.iterdir()} == {
            "requirements-tools.txt",
            "conan_probe_inner.py",
            "profile",
            "request.json",
        }
        assert (
            mount / "requirements-tools.txt"
        ).read_bytes() == host.REQUIREMENTS.read_bytes()
        assert (mount / "conan_probe_inner.py").read_bytes() == host.INNER.read_bytes()
        assert (mount / "profile").read_text(encoding="utf-8") == host.PROFILE
        assert json.loads((mount / "request.json").read_bytes()) == {
            "packages": ["ctre", "eigen"],
            "max_versions": 3,
            "include_prereleases": True,
            "timeout": 90,
        }
        assert "ctre" not in host.BOOTSTRAP and "eigen" not in host.BOOTSTRAP
        assert "--require-hashes --only-binary=:all:" in host.BOOTSTRAP
        return completed(
            json.dumps(report, indent=2), "ctre: 2 versions examined, candidate\n"
        )

    assert (
        host.main(
            [
                "ctre",
                "--packages-file",
                str(packages),
                "--image",
                "python:custom",
                "--max-versions",
                "3",
                "--include-prereleases",
                "--timeout",
                "90",
            ],
            runner=docker,
        )
        == 0
    )
    output = capsys.readouterr()
    assert output.out == json.dumps(report, separators=(",", ":")) + "\n"
    assert json.loads(output.out)["candidates"][0]["package"] == "ctre"
    assert output.err == "ctre: 2 versions examined, candidate\n"
    assert len(mounted) == 1 and not mounted[0].exists()


@pytest.mark.parametrize("inside_container", [False, True])
def test_host_timeout_cleans_temp_inputs(
    capsys: pytest.CaptureFixture[str],
    inside_container: bool,
) -> None:
    mounted: list[Path] = []

    def docker(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        mounted.append(Path(command[17].removesuffix(":/in:ro")))
        assert command[18] == host.DEFAULT_IMAGE
        assert timeout == 3600
        if inside_container:
            return completed(err="eigen: 1 versions examined, ok\n", status=124)
        raise subprocess.TimeoutExpired(
            command, timeout, stderr=b"eigen: 1 versions examined, ok\n"
        )

    assert host.main(["eigen"], runner=docker) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert (
        output.err
        == "eigen: 1 versions examined, ok\nConan probe timed out after 3600 seconds.\n"
    )
    assert len(mounted) == 1 and not mounted[0].exists()


@pytest.mark.parametrize(
    ("result", "error"),
    [
        (completed("not JSON"), "did not return valid JSON"),
        (completed("[]"), "did not return a JSON object"),
        (completed(status=125), "container exited 125"),
    ],
)
def test_host_rejects_bad_container_results(
    result: subprocess.CompletedProcess[str],
    error: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert host.main(["eigen"], runner=Mock(return_value=result)) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert error in output.err
