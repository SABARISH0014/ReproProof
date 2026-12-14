import hashlib
import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from reproproof.cases import CaseSpec
from scripts.verify_case import pinned_image, snapshot, tree_hash

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "benchmarks" / "cases"
REPAIR = "cargo-tokio-arm64-repair"
COMPATIBLE = "cargo-tokio-arm64-compatible"
EXPECTED = "tokio runtime ready\n"
GIT = shutil.which("git")


def find_shell() -> str | None:
    shell = shutil.which("sh")
    if shell is None and os.name == "nt" and GIT is not None:
        git_shell = Path(GIT).parents[1] / "usr" / "bin" / "sh.exe"
        if git_shell.is_file():
            return str(git_shell)
    return shell


SH = find_shell()
requires_shell = pytest.mark.skipif(
    SH is None, reason="POSIX sh (including Git Bash) is unavailable"
)


@pytest.mark.parametrize(
    ("case_id", "outcome", "failure"),
    [
        (REPAIR, "repair", "RustVersionTooOld"),
        (COMPATIBLE, "compatible", None),
    ],
)
def test_cargo_case_pins(case_id: str, outcome: str, failure: str | None) -> None:
    directory = CASES / case_id
    spec = CaseSpec.model_validate_json((directory / "case.json").read_bytes())
    assert (spec.id, spec.ecosystem, spec.outcome_class) == (case_id, "rust", outcome)
    assert spec.expected_failure_class == failure
    assert (
        spec.target.os,
        spec.target.cpu,
        spec.target.label,
        spec.target.runtime,
    ) == (
        "linux",
        "arm64",
        "linux/arm64",
        "rust 1.80.1",
    )
    assert spec.oracle.command == ["/bin/sh", "{oracle}/oracle.sh"]
    assert spec.allowed_edits == (["Cargo.toml"] if outcome == "repair" else [])
    assert spec.executable_files == []
    assert pinned_image(spec) == (
        "rust:1.80.1-slim-bookworm@sha256:"
        "4ba626250746ad4489534889583f3610f9c975c35533b811df67cc134243c780"
    )
    assert spec.pins.source_tree_sha256 == tree_hash(
        snapshot(directory / "project"), []
    )
    assert spec.pins.oracle_sha256 == {
        "oracle.sh": hashlib.sha256((directory / "oracle.sh").read_bytes()).hexdigest()
    }
    assert spec.pins.dependency_artifacts == []
    if outcome == "repair":
        assert spec.negative_patch
        manifest = json.loads((CASES.parent / "fixes-manifest.json").read_bytes())
        entries = manifest[case_id]
        assert set(entries) == {f"{case_id}.patch", spec.negative_patch}
        assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in entries.values())
        assert len(set(entries.values())) == 2
    else:
        assert spec.negative_patch is None


def test_cargo_fix_pin_is_confined_to_control_and_evidence() -> None:
    assert GIT is not None
    control = tomllib.loads(
        (CASES / COMPATIBLE / "project" / "Cargo.toml").read_text(encoding="utf-8")
    )
    version = control["dependencies"]["tokio"]["version"].removeprefix("=")
    result = subprocess.run(
        [
            GIT,
            "grep",
            "-l",
            "-F",
            "-e",
            version,
            "--",
            ".",
            f":(exclude)benchmarks/cases/{COMPATIBLE}",
            ":(exclude,glob)docs/evidence/cargo_gaps*.json",
            ":(exclude,glob)**/.env*",
            ":(exclude,glob)**/*.patch",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 1, result.stdout or result.stderr


@pytest.fixture
def fake_project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    shutil.copytree(CASES / REPAIR / "project", project)
    tools = tmp_path / "bin"
    tools.mkdir()
    cargo = tools / "cargo"
    cargo.write_text(
        """#!/bin/sh
set -eu
printf '%s\n' "$1" >> "$TEST_CALLS"
case "$CARGO_HOME:$CARGO_TARGET_DIR" in
    */reproproof-cargo.*/cargo:*/reproproof-cargo.*/target) ;;
    *) exit 99 ;;
esac
[ "$CARGO_NET_RETRY" = 1 ]
case "$1" in
    search)
        [ "$2" = tokio ]
        exit "$TEST_SEARCH"
        ;;
    build)
        [ "$2" = --bin ] && [ "$3" = tokio-probe ]
        [ -f src/main.rs ]
        if [ -n "$TEST_DIAGNOSTIC" ]; then
            printf '%s\n' "$TEST_DIAGNOSTIC" >&2
            exit 101
        fi
        mkdir "$CARGO_TARGET_DIR/debug"
        printf '#!/bin/sh\nprintf "%%s" "$TEST_APP_OUTPUT"\n' > "$CARGO_TARGET_DIR/debug/$3"
        chmod +x "$CARGO_TARGET_DIR/debug/$3"
        ;;
    *) exit 98 ;;
esac
""",
        encoding="utf-8",
        newline="\n",
    )
    cargo.chmod(0o755)
    return project, tools


def run_oracle(
    project: Path,
    tools: Path,
    case_id: str = REPAIR,
    *,
    search: int = 0,
    diagnostic: str = "",
    app_output: str = EXPECTED,
) -> subprocess.CompletedProcess[str]:
    assert SH is not None
    return subprocess.run(
        [
            SH,
            "-c",
            (
                'bin=$(cd "$1" && pwd) || exit 97; '
                'export PATH="$bin:${2:+$2:}$PATH" TEST_CALLS="$bin/../calls"; '
                'test "$(command -v cargo)" = "$bin/cargo" || exit 96; '
                'exec sh "$3"'
            ),
            "test-oracle",
            tools.as_posix(),
            "/usr/bin:/bin" if os.name == "nt" else "",
            (CASES / case_id / "oracle.sh").as_posix(),
        ],
        cwd=project,
        env={
            **{
                key: os.environ[key]
                for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR")
                if key in os.environ
            },
            "TEST_SEARCH": str(search),
            "TEST_DIAGNOSTIC": diagnostic,
            "TEST_APP_OUTPUT": app_output,
        },
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


@requires_shell
@pytest.mark.parametrize(
    ("case_id", "search", "diagnostic", "app_output", "code", "output"),
    [
        (COMPATIBLE, 0, "", EXPECTED, 0, EXPECTED),
        (REPAIR, 1, "", "", 75, "INFRASTRUCTURE_ERROR\n"),
        (
            REPAIR,
            0,
            "error: tokio cannot be built because it requires rustc 1.85",
            "",
            1,
            "REPROPROOF_FAILURE_CLASS=RustVersionTooOld\n",
        ),
        (
            REPAIR,
            0,
            "error: no matching package named demo found",
            "",
            1,
            "REPROPROOF_FAILURE_CLASS=ResolutionFailed\n",
        ),
        (REPAIR, 0, "error: failed to download demo", "", 75, "INFRASTRUCTURE_ERROR\n"),
        (
            REPAIR,
            0,
            "error: unresolved import",
            "",
            1,
            "REPROPROOF_FAILURE_CLASS=BuildFailed\n",
        ),
        (REPAIR, 0, "", EXPECTED + "\n", 1, "REPROPROOF_FAILURE_CLASS=AppFailure\n"),
    ],
)
def test_oracle_uses_fake_cargo(
    fake_project: tuple[Path, Path],
    case_id: str,
    search: int,
    diagnostic: str,
    app_output: str,
    code: int,
    output: str,
) -> None:
    project, tools = fake_project
    result = run_oracle(
        project,
        tools,
        case_id,
        search=search,
        diagnostic=diagnostic,
        app_output=app_output,
    )
    assert (result.returncode, result.stdout, result.stderr) == (code, output, "")
    calls = (tools.parent / "calls").read_text(encoding="utf-8").splitlines()
    assert calls == (["search"] if search else ["search", "build"])
    assert not (project / "Cargo.lock").exists()
    assert not (project / "target").exists()


@requires_shell
@pytest.mark.parametrize(
    ("extra_file", "manifest_suffix"),
    [
        ("Cargo.lock", ""),
        ("build.rs", ""),
        (".cargo/config.toml", ""),
        ("rust-toolchain", ""),
        ("rust-toolchain.toml", ""),
        ("README.md", ""),
        (None, '\ndemo = { version = "1", path = "../demo" }\n'),
        (None, '\ndemo = { version = "1", git = "https://example.test/demo" }\n'),
        (None, '\ndemo = { version = "1", registry = "other" }\n'),
        (None, '\ndemo = { version = "1", package = "renamed" }\n'),
        (None, "\n[patch.crates-io]\n"),
        (None, "\n[replace]\n"),
        (None, "\n[build-dependencies]\n"),
        (None, "\n[dev-dependencies]\n"),
        (None, "\n[target.'cfg(unix)'.dependencies]\n"),
        (None, "\n[features]\n"),
        (None, "\n[workspace]\n"),
        (None, "\n[profile.release]\n"),
        (None, "\n[lib]\n"),
        (None, "\n[[bin]]\n"),
    ],
)
def test_oracle_rejects_unsafe_projects(
    fake_project: tuple[Path, Path],
    extra_file: str | None,
    manifest_suffix: str,
) -> None:
    project, tools = fake_project
    if extra_file is not None:
        path = project / extra_file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    if manifest_suffix:
        with (project / "Cargo.toml").open(
            "a", encoding="utf-8", newline="\n"
        ) as manifest:
            manifest.write(manifest_suffix)
    result = run_oracle(project, tools)
    assert (result.returncode, result.stdout, result.stderr) == (
        2,
        "REPROPROOF_FAILURE_CLASS=InvalidManifest\n",
        "",
    )
    assert not (tools.parent / "calls").exists()


@requires_shell
def test_oracle_accepts_registry_dependency_forms(
    fake_project: tuple[Path, Path],
) -> None:
    project, tools = fake_project
    with (project / "Cargo.toml").open("a", encoding="utf-8", newline="\n") as manifest:
        manifest.write(
            '\nplain = "^1.2"\n[dependencies.detailed]\n'
            'features = ["foo", "bar"]\nversion = ">=1, <2"\n'
            "default-features = true\n"
        )
    result = run_oracle(project, tools)
    assert (result.returncode, result.stdout, result.stderr) == (0, EXPECTED, "")
