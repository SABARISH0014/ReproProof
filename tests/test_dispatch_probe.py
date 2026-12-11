import argparse
import hashlib
import json
import platform
import runpy
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import dispatch_probe


def test_parse_run_id_uses_the_exact_dispatch_title() -> None:
    output = json.dumps(
        [
            {"databaseId": 991, "displayTitle": "S3 another-dispatch"},
            {"databaseId": 123, "displayTitle": "S3 probe-id"},
        ]
    )
    assert dispatch_probe.parse_run_id(output, "probe-id") == 123
    assert dispatch_probe.parse_run_id(output, "probe") is None
    with pytest.raises(dispatch_probe.ProbeError, match="Multiple"):
        dispatch_probe.parse_run_id(
            json.dumps(
                [
                    {"databaseId": 991, "displayTitle": "S3 probe-id"},
                    {"databaseId": 123, "displayTitle": "S3 probe-id"},
                ]
            ),
            "probe-id",
        )


def test_poll_waits_for_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    cli = Mock(
        side_effect=[
            '{"status":"queued"}',
            '{"status":"in_progress"}',
            '{"status":"completed","conclusion":"success"}',
        ]
    )
    wait = Mock()
    monkeypatch.setattr(dispatch_probe, "gh", cli)
    monkeypatch.setattr(dispatch_probe, "monotonic", lambda: 0)
    monkeypatch.setattr(dispatch_probe, "sleep", wait)
    assert dispatch_probe.poll_run("gh", 123, 60)["conclusion"] == "success"
    assert wait.call_count == 2
    assert all(call.args[1:4] == ("run", "view", "123") for call in cli.call_args_list)


def test_poll_respects_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    cli = Mock(return_value='{"status":"queued"}')
    wait = Mock()
    monkeypatch.setattr(dispatch_probe, "gh", cli)
    monkeypatch.setattr(dispatch_probe, "monotonic", Mock(side_effect=[4, 5]))
    monkeypatch.setattr(dispatch_probe, "sleep", wait)
    with pytest.raises(dispatch_probe.ProbeError, match="Timed out"):
        dispatch_probe.poll_run("gh", 123, 5)
    wait.assert_called_once_with(1)


def write_artifact(
    directory: Path, *, os_name: str = "Darwin", cpu: str = "arm64"
) -> None:
    profile = {"os": os_name, "architecture": cpu, "python_version": "3.12.16"}
    (directory / "env.json").write_text(json.dumps(profile), encoding="utf-8")
    (directory / "result.json").write_text(
        json.dumps(
            {
                **profile,
                "requested_label": "macos-15",
                "exit_status": 0,
                "timings": {"install_seconds": 3.0, "check_seconds": 0.2},
            }
        ),
        encoding="utf-8",
    )
    lines = [
        f"{hashlib.sha256((directory / name).read_bytes()).hexdigest()}  {name}\n"
        for name in ("env.json", "result.json")
    ]
    (directory / "checksums.txt").write_text("".join(lines), encoding="ascii")


def test_checksum_verification_rejects_tampering(tmp_path: Path) -> None:
    write_artifact(tmp_path)
    assert dispatch_probe.verify_checksums(tmp_path)
    (tmp_path / "env.json").write_text("tampered", encoding="utf-8")
    assert not dispatch_probe.verify_checksums(tmp_path)


def test_fixture_writes_dispatcher_compatible_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fixture = dispatch_probe.ROOT / "fixtures" / "dispatch" / "check.py"
    run_fixture = runpy.run_path(str(fixture))["main"]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("S3_TARGET_OS", "macos-15")
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    monkeypatch.setattr(platform, "python_version", lambda: "3.12.16")
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    write_artifact(tmp_path)
    (tmp_path / "result.json").unlink()
    (tmp_path / "checksums.txt").unlink()

    assert run_fixture() == 0
    assert run.call_count == 2
    install = run.call_args_list[0].args[0]
    assert "--require-hashes" in install
    assert Path(install[-1]) == fixture.with_name("requirements.txt")
    assert "xn--bcher-kva.example" in run.call_args_list[1].args[0][-2]
    assert dispatch_probe.verify_checksums(tmp_path)
    evidence = dispatch_probe.Evidence("macos-15")
    dispatch_probe.verify_profile(tmp_path, evidence)
    assert evidence.execution == "native" and evidence.exit_status == 0


@pytest.mark.parametrize("extra", ["../env.json", "env.json", "other.json"])
def test_checksum_manifest_rejects_unknown_paths_and_duplicates(
    tmp_path: Path, extra: str
) -> None:
    write_artifact(tmp_path)
    with (tmp_path / "checksums.txt").open("a", encoding="ascii") as manifest:
        manifest.write("0" * 64 + f"  {extra}\n")
    assert not dispatch_probe.verify_checksums(tmp_path)


@pytest.mark.parametrize(
    ("os_name", "cpu", "message", "execution"),
    [
        ("Linux", "arm64", "Observed OS", None),
        ("Darwin", "x86_64", "Observed CPU", "emulated"),
    ],
)
def test_profile_rejects_mismatch(
    tmp_path: Path, os_name: str, cpu: str, message: str, execution: str | None
) -> None:
    write_artifact(tmp_path, os_name=os_name, cpu=cpu)
    evidence = dispatch_probe.Evidence("macos-15")
    assert dispatch_probe.verify_checksums(tmp_path)
    with pytest.raises(dispatch_probe.ProbeError, match=message):
        dispatch_probe.verify_profile(tmp_path, evidence)
    assert evidence.execution == execution
    assert evidence.observed_profile == {
        "os": os_name,
        "architecture": cpu,
        "python_version": "3.12.16",
    }


def test_allowlist_rejects_injected_and_unknown_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detect = Mock()
    monkeypatch.setattr(dispatch_probe.shutil, "which", detect)
    assert dispatch_probe.validate_label("windows-11-arm") == "windows-11-arm"
    for value in ("self-hosted", "windows-2025\nPATH=/tmp"):
        with pytest.raises(argparse.ArgumentTypeError, match="approved"):
            dispatch_probe.dispatch(dispatch_probe.Evidence(value), 100)
    detect.assert_not_called()


def test_dispatch_downloads_and_verifies_the_correlated_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[tuple[str, ...]] = []

    def respond(_executable: str, *arguments: str, deadline: float) -> str:
        requests.append(arguments)
        match arguments[:2]:
            case ("auth", "status") | ("workflow", "run"):
                return ""
            case ("run", "list"):
                return '[{"databaseId":54,"displayTitle":"S3 fake-id"}]'
            case ("run", "view"):
                return json.dumps(
                    {
                        "status": "completed",
                        "conclusion": "success",
                        "createdAt": "2026-12-11T01:00:00Z",
                        "jobs": [
                            {
                                "startedAt": "2026-12-11T01:00:10Z",
                                "completedAt": "2026-12-11T01:00:15Z",
                            },
                            {
                                "startedAt": "2026-12-11T01:00:35Z",
                                "completedAt": "2026-12-11T01:01:00Z",
                            },
                        ],
                    }
                )
            case ("run", "download"):
                assert arguments[2:5] == ("54", "--name", "s3-probe")
                write_artifact(Path(arguments[-1]))
                return ""
            case _:
                pytest.fail("Unexpected CLI command")

    monkeypatch.setattr(dispatch_probe.shutil, "which", lambda _: "gh")
    monkeypatch.setattr(dispatch_probe, "uuid4", Mock(return_value=Mock(hex="fake-id")))
    monkeypatch.setattr(dispatch_probe, "gh", respond)
    evidence = dispatch_probe.Evidence("macos-15")
    dispatch_probe.dispatch(evidence, 60)
    assert requests[1] == (
        "workflow",
        "run",
        "dispatch-probe.yml",
        "--ref",
        "main",
        "-f",
        "target_os=macos-15",
        "-f",
        "probe_id=fake-id",
    )
    assert evidence.run_id == 54 and evidence.conclusion == "success"
    assert evidence.checksum_verified is True and evidence.execution == "native"
    assert evidence.queue_seconds == 10 and evidence.run_seconds == 50
    assert evidence.exit_status == 0
    assert evidence.fixture_timings == {"install_seconds": 3.0, "check_seconds": 0.2}


def test_dispatch_fails_clearly_when_gh_is_missing_or_unauthenticated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = dispatch_probe.Evidence("ubuntu-latest")
    monkeypatch.setattr(dispatch_probe.shutil, "which", lambda _: None)
    cli = Mock(side_effect=dispatch_probe.ProbeError("Fixture authentication error"))
    monkeypatch.setattr(dispatch_probe, "gh", cli)
    with pytest.raises(dispatch_probe.ProbeError, match="unavailable"):
        dispatch_probe.dispatch(evidence, 60)
    cli.assert_not_called()
    monkeypatch.setattr(dispatch_probe.shutil, "which", lambda _: "gh")
    with pytest.raises(dispatch_probe.ProbeError, match="authentication"):
        dispatch_probe.dispatch(evidence, 60)
    assert cli.call_count == 1
