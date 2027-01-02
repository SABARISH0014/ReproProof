import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from reproproof.cases import CaseSpec
from scripts.verify_case import pinned_image, snapshot, tree_hash

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "benchmarks" / "cases"
REPAIR = "npm-esbuild-ppc64le-repair"
COMPATIBLE = "npm-esbuild-ppc64le-compatible"
UNREPAIRABLE = "npm-lightningcss-ppc64le-unrepairable"
LOCKED = "npm-swc-arm64-repair"
REGISTRY = "https://registry.npmjs.org/"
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
const log = {
    operation, args, cache: process.env.npm_config_cache,
    configs: [process.env.npm_config_userconfig, process.env.npm_config_globalconfig],
};
fs.appendFileSync(process.env.NPM_TEST_LOG, JSON.stringify(log) + "\n");
if (operation === "ping") process.exit(Number(process.env.NPM_TEST_PING || 0));
if (!["install", "ci"].includes(operation)) process.exit(99);
if (process.env.NPM_TEST_NOISE) console.error("x".repeat(3 * 1024 * 1024));
if (process.env.NPM_TEST_CODE) {
    console.error("npm error code " + process.env.NPM_TEST_CODE);
    // Not exit(): outside Windows it can drop text that is still waiting.
    process.exitCode = 1;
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


def test_locked_case_pins() -> None:
    directory = CASES / LOCKED
    spec = CaseSpec.model_validate_json((directory / "case.json").read_bytes())
    assert spec.id == LOCKED and spec.outcome_class == "repair"
    assert spec.expected_failure_class == "EBADPLATFORM"
    assert spec.target.label == "linux/arm64"
    assert spec.oracle.command == ["node", "{oracle}/oracle.js"]
    assert spec.allowed_edits == ["package.json", "package-lock.json"]
    digest = json.loads((ROOT / "docs/evidence/s4_node_arm64.json").read_bytes())
    assert pinned_image(spec) == f"{digest['base_tag']}@{digest['base_digest']}"
    assert spec.pins.source_tree_sha256 == tree_hash(
        snapshot(directory / "project"), []
    )
    oracle = hashlib.sha256((directory / "oracle.js").read_bytes()).hexdigest()
    assert spec.pins.oracle_sha256 == {"oracle.js": oracle}
    manifest = json.loads((CASES.parent / "fixes-manifest.json").read_bytes())[LOCKED]
    assert set(manifest) == {f"{LOCKED}.patch", f"{LOCKED}-negative.patch"}
    assert len(set(manifest.values())) == 2


def test_locked_project_declares_and_locks_one_exact_version() -> None:
    project = CASES / LOCKED / "project"
    manifest = json.loads((project / "package.json").read_bytes())
    packages = json.loads((project / "package-lock.json").read_bytes())["packages"]
    [(name, version)] = manifest["dependencies"].items()
    locked = packages[f"node_modules/{name}"]
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
    assert locked["version"] == version
    assert packages[""]["dependencies"] == manifest["dependencies"]
    assert "linux" in locked["os"] and locked["cpu"] == ["x64"]
    assert not any(entry.get("hasInstallScript") for entry in packages.values())


def locked_project(
    folder: Path,
    *,
    manifest: Mapping[str, object] | None = None,
    lock: Mapping[str, object] | None = None,
    root: Mapping[str, object] | None = None,
    entry: Mapping[str, object] | None = None,
    packages: Mapping[str, object] | None = None,
) -> None:
    """A small made-up project. Each argument replaces or adds fields."""
    first: dict[str, object] = {
        "version": "1.2.3",
        "resolved": f"{REGISTRY}@fixture/example/-/example-1.2.3.tgz",
        "integrity": f"sha512-{'A' * 86}==",
    }
    dependencies = {"@fixture/example": "1.2.3"}
    (folder / "package.json").write_text(
        json.dumps(
            {"private": True, "dependencies": dependencies} | dict(manifest or {})
        ),
        encoding="utf-8",
    )
    (folder / "package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "requires": True,
                "packages": {
                    "": {"dependencies": dependencies} | dict(root or {}),
                    "node_modules/@fixture/example": first | dict(entry or {}),
                }
                | dict(packages or {}),
            }
            | dict(lock or {})
        ),
        encoding="utf-8",
    )
    (folder / "app.js").write_text("console.log('42')", encoding="utf-8")


def run_locked_oracle(folder: Path, env: dict[str, str]) -> tuple[int, str]:
    assert NODE is not None
    result = subprocess.run(
        [NODE, str(CASES / LOCKED / "oracle.js")],
        cwd=folder,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert not result.stderr
    return result.returncode, result.stdout.strip()


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
@pytest.mark.parametrize(
    ("ping", "code", "app", "expected"),
    [
        (0, "", "console.log('42')", (0, "42")),
        (0, "", "process.stdout.write('42\\r\\n')", (0, "42")),
        (0, "", "console.log('43')", (1, "REPROPROOF_FAILURE_CLASS=AppFailure")),
        (0, "", "throw Error('x')", (1, "REPROPROOF_FAILURE_CLASS=AppFailure")),
        (
            0,
            "",
            "console.log('42');process.exit(1)",
            (1, "REPROPROOF_FAILURE_CLASS=AppFailure"),
        ),
        (0, "EBADPLATFORM", "", (1, "REPROPROOF_FAILURE_CLASS=EBADPLATFORM")),
        (0, "ETARGET", "", (1, "REPROPROOF_FAILURE_CLASS=ETARGET")),
        (0, "E404", "", (1, "REPROPROOF_FAILURE_CLASS=E404")),
        (0, "EUSAGE", "", (1, "REPROPROOF_FAILURE_CLASS=InstallFailed")),
        (0, "EINTEGRITY", "", (1, "REPROPROOF_FAILURE_CLASS=InstallFailed")),
        (0, "ECONNRESET", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "ETIMEDOUT", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "E503", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "E429", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "E408", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "EHOSTDOWN", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "ENETRESET", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "EADDRNOTAVAIL", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "ECONNECTIONTIMEOUT", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "ERESPONSETIMEOUT", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "ETRANSFERTIMEOUT", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "FETCH_ERROR", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "FETCH_ABORTED", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "EPIPE", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "EPROTO", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "EAI_FAIL", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "CERT_HAS_EXPIRED", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "UNABLE_TO_VERIFY_LEAF_SIGNATURE", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "ERR_SSL_WRONG_VERSION_NUMBER", "", (75, "INFRASTRUCTURE_ERROR")),
        (0, "ERR_STREAM_PREMATURE_CLOSE", "", (75, "INFRASTRUCTURE_ERROR")),
        (1, "", "", (75, "INFRASTRUCTURE_ERROR")),
    ],
)
def test_locked_oracle_results(
    tmp_path: Path,
    fake_npm: tuple[dict[str, str], Path],
    ping: int,
    code: str,
    app: str,
    expected: tuple[int, str],
) -> None:
    env, log = fake_npm
    env.update(NPM_TEST_PING=str(ping), NPM_TEST_CODE=code)
    locked_project(tmp_path)
    (tmp_path / "app.js").write_text(app, encoding="utf-8")
    assert run_locked_oracle(tmp_path, env) == expected
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [call["operation"] for call in calls] == (
        ["ping"] if ping else ["ping", "ci"]
    )
    assert all(f"--registry={REGISTRY}" in call["args"] for call in calls)
    if not ping:
        assert "--ignore-scripts" in calls[1]["args"]
        for config in calls[1]["configs"]:
            assert Path(config).parent == Path(calls[1]["cache"])
        assert not {"--force", "-f"} & set(calls[1]["args"])
    assert calls[0]["cache"] and not Path(calls[0]["cache"]).exists()


OTHER = f"{REGISTRY}other/-/other-1.2.3.tgz"
FOREIGN = "https://example.test/@fixture/example/-/example-1.2.3.tgz"


def download(name: str, version: str = "1.0.0", **more: object) -> dict[str, object]:
    return {
        "version": version,
        "resolved": f"{REGISTRY}{name}/-/{name.split('/')[-1]}-{version}.tgz",
        "integrity": f"sha512-{'A' * 86}==",
    } | more


def install(*names: str) -> str:
    """Node text that makes packages, in place of the made-up npm."""
    return "const f=require('fs');" + "".join(
        f"f.mkdirSync('node_modules/{name}',{{recursive:true}});"
        f"f.writeFileSync('node_modules/{name}/package.json','{{}}');"
        for name in names
    )


def same_range(name: str, spec: str) -> dict[str, Mapping[str, object]]:
    """The same odd dependency in package.json and in the lockfile."""
    dependencies = {"dependencies": {name: spec}}
    return {"manifest": dependencies, "root": dependencies}


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
def test_locked_oracle_accepts_usual_lockfile_entries(
    tmp_path: Path, fake_npm: tuple[dict[str, str], Path]
) -> None:
    env, _ = fake_npm
    locked_project(
        tmp_path,
        **same_range("@fixture/example", "^1.2.3"),
        entry={
            "dependencies": {"b": ">=1 <3 || ~4.0"},
            "peerDependencies": {"@scope/c": "*"},
        },
        packages={
            "node_modules/b": download("b", "2.0.0-rc.1", peer=True),
            "node_modules/@fixture/example/node_modules/@scope/c": download(
                "@scope/c", hasInstallScript=True
            ),
            "node_modules/b/node_modules/d.js": download("d.js", optional=True),
            "node_modules/@team-node_modules/e": download("@team-node_modules/e"),
        },
    )
    assert run_locked_oracle(tmp_path, env) == (0, "42")


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
@pytest.mark.parametrize(
    ("limits", "installed", "expected"),
    [
        ({"optional": True}, False, 75),
        ({"optional": True, "cpu": ["!fixture"]}, False, 75),
        ({"optional": True}, True, 1),
        ({"optional": True, "os": ["fixture"]}, False, 1),
        ({"optional": True, "cpu": ["fixture"]}, False, 1),
        ({"optional": True, "os": ["!linux", "!win32", "!darwin"]}, False, 1),
        ({}, False, 1),
    ],
)
def test_locked_oracle_sees_a_failed_optional_download(
    tmp_path: Path,
    fake_npm: tuple[dict[str, str], Path],
    limits: dict[str, object],
    installed: bool,
    expected: int,
) -> None:
    env, _ = fake_npm
    parent = {"optionalDependencies": {"b": "1.0.0"}}
    locked_project(
        tmp_path, entry=parent, packages={"node_modules/b": download("b") | limits}
    )
    names = ["@fixture/example", *(["b"] if installed else [])]
    app = install(*names) + "throw Error('no native part')"
    (tmp_path / "app.js").write_text(app, encoding="utf-8")
    assert run_locked_oracle(tmp_path, env)[0] == expected


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
def test_locked_oracle_ignores_packages_of_a_left_out_package(
    tmp_path: Path, fake_npm: tuple[dict[str, str], Path]
) -> None:
    env, _ = fake_npm
    other = {"os": ["fixture"], "dependencies": {"c": "1.0.0"}}
    locked_project(
        tmp_path,
        entry={"optionalDependencies": {"b": "1.0.0"}},
        packages={
            "node_modules/b": download("b", optional=True) | other,
            "node_modules/c": download("c", optional=True),
        },
    )
    app = install("@fixture/example") + "throw Error('no native part')"
    (tmp_path / "app.js").write_text(app, encoding="utf-8")
    assert run_locked_oracle(tmp_path, env) == (
        1,
        "REPROPROOF_FAILURE_CLASS=AppFailure",
    )


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
@pytest.mark.parametrize(
    ("missing", "expected"),
    [
        ("node_modules/b/node_modules/c", 1),
        ("node_modules/@fixture/example/node_modules/c", 75),
    ],
)
def test_locked_oracle_looks_for_the_right_one_of_two_equal_names(
    tmp_path: Path,
    fake_npm: tuple[dict[str, str], Path],
    missing: str,
    expected: int,
) -> None:
    """The main package asks for c. The package b is for another system."""
    env, _ = fake_npm
    other = {"os": ["fixture"], "dependencies": {"c": "1.0.0"}}
    locked_project(
        tmp_path,
        entry={"optionalDependencies": {"b": "1.0.0", "c": "1.0.0"}},
        packages={
            "node_modules/b": download("b", optional=True) | other,
            "node_modules/c": download("c", optional=True),
            missing: download("c", optional=True),
        },
    )
    app = install("@fixture/example", "c") + "throw Error('no native part')"
    (tmp_path / "app.js").write_text(app, encoding="utf-8")
    assert run_locked_oracle(tmp_path, env)[0] == expected


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
def test_locked_oracle_finds_a_missing_package_of_a_nested_one(
    tmp_path: Path, fake_npm: tuple[dict[str, str], Path]
) -> None:
    env, _ = fake_npm
    nested = "@fixture/example/node_modules/b"
    locked_project(
        tmp_path,
        packages={
            f"node_modules/{nested}": download("b", dependencies={"c": "1.0.0"}),
            "node_modules/c": download("c", optional=True),
        },
    )
    app = install("@fixture/example", nested) + "throw Error('no native part')"
    (tmp_path / "app.js").write_text(app, encoding="utf-8")
    assert run_locked_oracle(tmp_path, env) == (75, "INFRASTRUCTURE_ERROR")


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
def test_locked_oracle_reads_the_code_after_much_output(
    tmp_path: Path, fake_npm: tuple[dict[str, str], Path]
) -> None:
    env, _ = fake_npm
    env.update(NPM_TEST_NOISE="1", NPM_TEST_CODE="ECONNRESET")
    locked_project(tmp_path)
    assert run_locked_oracle(tmp_path, env) == (75, "INFRASTRUCTURE_ERROR")


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
@pytest.mark.parametrize(
    "change",
    [
        {"manifest": {"scripts": {}}},
        {"manifest": {"overrides": {}}},
        {"manifest": {"optionalDependencies": {}}},
        {"manifest": {"dependencies": {}}, "root": {"dependencies": {}}},
        {"manifest": {"dependencies": {"@fixture/example": "1.2.4"}}},
        {"manifest": {"dependencies": {"@fixture/example": "file:../x"}}},
        {"root": {"dependencies": {"@fixture/example": "1.2.4"}}},
        {"root": {"dependencies": {"@fixture/example": "1.2.3", "b": "1.0.0"}}},
        {"root": {"optionalDependencies": {}}},
        {"lock": {"lockfileVersion": 2}},
        {"lock": {"dependencies": {}}},
        {"lock": {"packages": {}}},
        {"entry": {"resolved": "https://example.test/example-1.2.3.tgz"}},
        {"entry": {"resolved": OTHER}},
        {"entry": {"resolved": FOREIGN}},
        {"entry": {"resolved": OTHER, "name": "other"}},
        {"entry": {"name": "@fixture/example"}},
        {"entry": {"version": "1.2.4"}},
        {"entry": {"integrity": None}},
        {"entry": {"integrity": "sha1-AAAA"}},
        {"entry": {"link": True}},
        {"entry": {"inBundle": True}},
        {"packages": {"node_modules/b": {}}},
        {"packages": {"../outside": {}}},
        {"packages": {"../node_modules/b": download("b")}},
        {"packages": {"node_modules/../node_modules/b": download("b")}},
        {"packages": {"node_modules/B": download("B")}},
        {"entry": {"bundleDependencies": ["b"]}},
        {"entry": {"dependencies": {"b": "https://example.test/b.tgz"}}},
        {"entry": {"optionalDependencies": {"b": "git+ssh://example.test/b"}}},
        {"entry": {"peerDependencies": {"b": "github:x/b"}}},
        {
            "entry": {
                "version": "latest",
                "resolved": f"{REGISTRY}@fixture/example/-/example-latest.tgz",
            }
        },
        same_range("@fixture/example", "file:../x"),
        same_range("@fixture/example", "*"),
        same_range("not-locked", "1.0.0"),
        same_range("../x", "1.0.0"),
    ],
)
def test_locked_oracle_rejects_unsafe_project(
    tmp_path: Path,
    fake_npm: tuple[dict[str, str], Path],
    change: dict[str, Mapping[str, object]],
) -> None:
    env, log = fake_npm
    locked_project(tmp_path, **change)
    assert run_locked_oracle(tmp_path, env) == (
        2,
        "REPROPROOF_FAILURE_CLASS=InvalidManifest",
    )
    assert not log.exists()


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
@pytest.mark.parametrize(
    "state",
    [".npmrc", "npm-shrinkwrap.json", "node_modules", "missing", "large", "folder"],
)
def test_locked_oracle_rejects_other_files(
    tmp_path: Path, fake_npm: tuple[dict[str, str], Path], state: str
) -> None:
    env, log = fake_npm
    locked_project(tmp_path)
    lock = tmp_path / "package-lock.json"
    if state == "missing":
        lock.unlink()
    elif state == "folder":
        lock.unlink()
        lock.mkdir()
    elif state == "large":
        lock.write_bytes(lock.read_bytes() + b" " * 1024 * 1024)
    else:
        (tmp_path / state).touch()
    assert run_locked_oracle(tmp_path, env)[0] == 2
    assert not log.exists()


@pytest.mark.skipif(NODE is None, reason="Node is not on PATH")
def test_locked_oracle_accepts_the_project_of_the_case(
    tmp_path: Path, fake_npm: tuple[dict[str, str], Path]
) -> None:
    env, _ = fake_npm
    env["NPM_TEST_CODE"] = "EBADPLATFORM"
    project = tmp_path / "project"
    shutil.copytree(CASES / LOCKED / "project", project)
    assert run_locked_oracle(project, env) == (
        1,
        "REPROPROOF_FAILURE_CLASS=EBADPLATFORM",
    )
