import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from reproproof.cases import CaseSpec
from scripts.verify_case import pinned_image, snapshot, tree_hash

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "benchmarks" / "cases"
REPAIR = "npm-esbuild-ppc64le-repair"
COMPATIBLE = "npm-esbuild-ppc64le-compatible"
UNREPAIRABLE = "npm-lightningcss-ppc64le-unrepairable"
NODE = shutil.which("node")
VERSION = "0.28.2"


@pytest.mark.parametrize(
    ("case_id", "outcome", "failure"),
    [
        (REPAIR, "repair", "EBADPLATFORM"),
        (COMPATIBLE, "compatible", None),
        (UNREPAIRABLE, "unrepairable", "NativeBindingMissing"),
    ],
)
def test_npm_case_pins(case_id: str, outcome: str, failure: str | None) -> None:
    directory = CASES / case_id
    spec = CaseSpec.model_validate_json((directory / "case.json").read_bytes())
    assert spec.id == case_id and spec.outcome_class == outcome
    assert spec.expected_failure_class == failure
    assert spec.target.label == "linux/ppc64le"
    assert spec.oracle.command == ["node", "{oracle}/oracle.js"]
    assert spec.allowed_edits == ([] if outcome == "unrepairable" else ["package.json"])
    assert pinned_image(spec) == (
        "node:26.15.0-bookworm-slim@sha256:"
        "d982b7e739e5215a0adea645903eed36a7aefc0ace2dbca88be8670ed9f6ba15"
    )
    assert spec.pins.source_tree_sha256 == tree_hash(
        snapshot(directory / "project"), spec.executable_files
    )
    assert spec.pins.oracle_sha256 == {
        "oracle.js": hashlib.sha256((directory / "oracle.js").read_bytes()).hexdigest()
    }
    if outcome == "repair":
        assert spec.negative_patch and spec.pins.dependency_artifacts == []
        manifest = json.loads((CASES.parent / "fixes-manifest.json").read_bytes())
        entries = manifest[case_id]
        assert set(entries) == {f"{case_id}.patch", spec.negative_patch}
        assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in entries.values())
    else:
        assert spec.negative_patch is None


def test_fix_name_does_not_appear_in_tracked_files_outside_exemptions() -> None:
    found = subprocess.run(
        [
            "git",
            "grep",
            "-l",
            "-F",
            "@esbuild/linux-" + "ppc64",
            "--",
            ".",
            f":(exclude)benchmarks/cases/{COMPATIBLE}",
            ":(exclude,glob)docs/evidence/*npm*gaps*.json",
            ":(exclude,glob)**/.env*",
            ":(exclude,glob)**/*.patch",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert found.returncode == 1, found.stdout or found.stderr


@pytest.fixture
def fake_npm(tmp_path: Path) -> tuple[dict[str, str], Path]:
    assert NODE is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "fake-npm.cjs"
    script.write_text(
        r"""
const fs = require("node:fs");
const [operation, ...args] = process.argv.slice(2);
const log = {operation, args, cache: process.env.npm_config_cache};
fs.appendFileSync(process.env.NPM_TEST_LOG, JSON.stringify(log) + "\n");
if (operation === "ping") process.exit(Number(process.env.NPM_TEST_PING || 0));
if (operation !== "install") process.exit(99);
if (process.env.NPM_TEST_CODE) {
    console.error("npm error code " + process.env.NPM_TEST_CODE);
    process.exit(1);
}
""",
        encoding="utf-8",
    )
    if os.name == "nt":
        shim = bin_dir / "npm.cmd"
        shim.write_text(f'@"{NODE}" "%~dp0fake-npm.cjs" %*\n', encoding="utf-8")
        path = os.pathsep.join(
            (str(bin_dir), str(Path(os.environ["SystemRoot"]) / "System32"))
        )
    else:
        shim = bin_dir / "npm"
        shim.write_text(f'#!/bin/sh\nexec "{NODE}" "{script}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
        path = str(bin_dir)
    log = tmp_path / "npm.jsonl"
    return {**os.environ, "PATH": path, "NPM_TEST_LOG": str(log)}, log


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
@pytest.mark.parametrize(
    ("case_id", "ping", "install", "app", "exit_code", "output"),
    [
        (REPAIR, 0, "EBADPLATFORM", "", 1, "REPROPROOF_FAILURE_CLASS=EBADPLATFORM"),
        (REPAIR, 0, "ETARGET", "", 1, "REPROPROOF_FAILURE_CLASS=ETARGET"),
        (COMPATIBLE, 0, "E404", "", 1, "REPROPROOF_FAILURE_CLASS=E404"),
        (COMPATIBLE, 0, "OTHER", "", 1, "REPROPROOF_FAILURE_CLASS=InstallFailed"),
        (COMPATIBLE, 1, "", "", 75, "INFRASTRUCTURE_ERROR"),
        (COMPATIBLE, 0, "", f"console.log('{VERSION}')", 0, VERSION),
        (
            REPAIR,
            0,
            "",
            "console.log('wrong')",
            1,
            "REPROPROOF_FAILURE_CLASS=AppFailure",
        ),
        (
            UNREPAIRABLE,
            0,
            "",
            "require('fake-absent')",
            1,
            "REPROPROOF_FAILURE_CLASS=NativeBindingMissing",
        ),
        (
            UNREPAIRABLE,
            0,
            "",
            "throw Error('different failure')",
            1,
            "REPROPROOF_FAILURE_CLASS=AppFailure",
        ),
    ],
)
def test_node_oracle_uses_fake_npm(
    tmp_path: Path,
    fake_npm: tuple[dict[str, str], Path],
    case_id: str,
    ping: int,
    install: str,
    app: str,
    exit_code: int,
    output: str,
) -> None:
    assert NODE is not None
    env, log = fake_npm
    env.update(NPM_TEST_PING=str(ping), NPM_TEST_CODE=install)
    (tmp_path / "package.json").write_text(
        json.dumps(
            {"private": True, "dependencies": {"@fixture/example": "^1.2.3 || ~2.0"}}
        ),
        encoding="utf-8",
    )
    (tmp_path / "app.js").write_text(app, encoding="utf-8")
    result = subprocess.run(
        [NODE, str(CASES / case_id / "oracle.js")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert (result.returncode, result.stdout.strip()) == (exit_code, output), (
        result.stderr
    )
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [call["operation"] for call in calls] == (
        ["ping"] if ping else ["ping", "install"]
    )
    if not ping:
        assert {
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            "--no-update-notifier",
        }.issubset(calls[1]["args"])
        assert calls[1]["cache"] == calls[0]["cache"]
    assert calls[0]["cache"] and not Path(calls[0]["cache"]).exists()


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
@pytest.mark.parametrize(
    ("key", "value", "file"),
    [
        ("scripts", {}, None),
        ("overrides", {}, None),
        ("resolutions", {}, None),
        ("dependencies", {"demo": "file:../demo"}, None),
        ("dependencies", {"demo": "git+https://example.test/demo"}, None),
        ("dependencies", {"demo": "npm:other@1.0.0"}, None),
        ("dependencies", {"demo": "workspace:*"}, None),
        ("dependencies", {"demo": "link:../demo"}, None),
        ("private", True, ".npmrc"),
        ("private", True, "package-lock.json"),
        ("private", True, "npm-shrinkwrap.json"),
    ],
)
def test_node_oracle_rejects_unsafe_manifest(
    tmp_path: Path,
    fake_npm: tuple[dict[str, str], Path],
    key: str,
    value: object,
    file: str | None,
) -> None:
    assert NODE is not None
    env, log = fake_npm
    if file:
        (tmp_path / file).touch()
    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {"demo": "1.0.0"}, key: value}),
        encoding="utf-8",
    )
    result = subprocess.run(
        [NODE, str(CASES / REPAIR / "oracle.js")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert (result.returncode, result.stdout.strip()) == (
        2,
        "REPROPROOF_FAILURE_CLASS=InvalidManifest",
    )
    assert not log.exists()
