import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from reproproof.cases import CaseSpec
from scripts.verify_case import (
    WRAPPER,
    parse_observation,
    pinned_image,
    snapshot,
    tree_hash,
)

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "benchmarks" / "cases"
REPAIR = "conan-ut-arm64-repair"
COMPATIBLE = "conan-ut-arm64-compatible"
FILES = ["oracle.sh", "gnu17.profile", "requirements-tools.txt"]
IMAGE = "python:3.12.16-slim"
DIGEST = "sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35"
TOKEN = "test-token"
INVALID = (
    "ERROR: There are invalid packages:\n"
    "boost-ext-ut/2.3.1: Invalid: Current cppstd (gnu17) is lower than the required C++ standard (20)."
)
GIT = shutil.which("git")
SH = shutil.which("sh")
if SH is None and os.name == "nt" and GIT is not None:
    git_shell = Path(GIT).parents[1] / "usr" / "bin" / "sh.exe"
    if git_shell.is_file():
        SH = str(git_shell)
requires_shell = pytest.mark.skipif(
    SH is None, reason="POSIX sh (including Git Bash) is unavailable"
)


@pytest.mark.parametrize(
    ("case_id", "outcome", "failure"),
    [(REPAIR, "repair", "ConanInvalidPackage"), (COMPATIBLE, "compatible", None)],
)
def test_conan_case_pins(case_id: str, outcome: str, failure: str | None) -> None:
    case = CASES / case_id
    spec = CaseSpec.model_validate_json((case / "case.json").read_bytes())
    assert (spec.id, spec.ecosystem, spec.outcome_class) == (case_id, "cpp", outcome)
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
        "conan 2.35.0 (gcc 14 profile)",
    )
    assert pinned_image(spec) == f"{IMAGE}@{DIGEST}"
    assert spec.oracle.command == ["/bin/sh", "{oracle}/oracle.sh"]
    assert spec.oracle.files == FILES and spec.oracle.expected_exit_status == 0
    assert spec.allowed_edits == (["conanfile.txt"] if outcome == "repair" else [])
    assert spec.executable_files == []
    project = snapshot(case / "project")
    assert set(project) == {"conanfile.txt"}
    assert spec.pins.source_tree_sha256 == tree_hash(project, [])
    assert spec.pins.oracle_sha256 == {
        name: hashlib.sha256((case / name).read_bytes()).hexdigest() for name in FILES
    }
    assert spec.pins.dependency_artifacts == []
    manifest = json.loads((CASES.parent / "fixes-manifest.json").read_bytes())
    if outcome == "repair":
        assert spec.negative_patch
        entries = manifest[case_id]
        assert set(entries) == {f"{case_id}.patch", spec.negative_patch}
        assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in entries.values())
        assert len(set(entries.values())) == 2
    else:
        assert spec.negative_patch is None and case_id not in manifest


def test_conan_oracle_files_are_identical() -> None:
    for name in FILES:
        assert (CASES / REPAIR / name).read_bytes() == (
            CASES / COMPATIBLE / name
        ).read_bytes()
    requirements = ROOT / "fixtures/toolchains/cpp/requirements-tools.txt"
    assert (
        CASES / REPAIR / requirements.name
    ).read_bytes() == requirements.read_bytes()
    assert (CASES / REPAIR / "gnu17.profile").read_bytes() == (
        b"[settings]\nos=Linux\narch=armv8\ncompiler=gcc\ncompiler.version=14\n"
        b"compiler.libcxx=libstdc++11\ncompiler.cppstd=gnu17\nbuild_type=Release\n"
    )


def test_conan_fix_pin_does_not_leak() -> None:
    assert GIT is not None
    control = (CASES / COMPATIBLE / "project/conanfile.txt").read_text(encoding="utf-8")
    fixed = control.splitlines()[1]
    result = subprocess.run(
        [
            GIT,
            "grep",
            "--untracked",
            "-lF",
            "-e",
            fixed,
            "--",
            ".",
            f":(exclude)benchmarks/cases/{COMPATIBLE}",
            ":(exclude,glob)docs/evidence/conan_gaps*.json",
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


def test_conan_case_files_do_not_reference_private_windows_directories() -> None:
    assert GIT is not None
    result = subprocess.run(
        [
            GIT,
            "grep",
            "--untracked",
            "-liE",
            r"[a-z]:[/\\]+reproproof-[a-z0-9_-]+",
            "--",
            "benchmarks",
            "scripts",
            "tests",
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
def fake_tools(tmp_path: Path) -> Path:
    tools = tmp_path / "bin"
    tools.mkdir()
    scripts = {
        "python": """#!/bin/sh
set -eu
printf 'venv\n' >> "$TEST_CALLS"
[ "$#" = 3 ] && [ "$1" = -m ] && [ "$2" = venv ]
[ "$3" = "$PWD/tools" ] && [ "$CONAN_HOME" = "$PWD/conan" ]
printf '%s\n' "$PWD" > "$TEST_CALLS.work"
[ ! -e extra.txt ]
[ -z "${CONAN_USER_HOME+x}${CONAN_LOGIN_USERNAME+x}${CONAN_PASSWORD+x}" ]
[ -z "${PIP_INDEX_URL+x}${PIP_EXTRA_INDEX_URL+x}${PIP_CONSTRAINT+x}" ]
[ -z "${PYTHONPATH+x}${PYTHONHOME+x}${PYTHONSTARTUP+x}${PYTHONUSERBASE+x}" ]
[ "$PIP_CONFIG_FILE:$PIP_NO_CACHE_DIR:$PIP_DISABLE_PIP_VERSION_CHECK" = /dev/null:1:1 ]
[ "$PYTHONDONTWRITEBYTECODE" = 1 ]
printf 'venv setup output\n'
[ "$TEST_SETUP_FAILURE" != venv ] || exit 1
mkdir -p "$3/bin"
cp "$(dirname "$0")/venv-python" "$3/bin/python"
cp "$(dirname "$0")/venv-conan" "$3/bin/conan"
""",
        "venv-python": """#!/bin/sh
set -eu
printf 'pip\n' >> "$TEST_CALLS"
[ "$#" = 8 ] && [ "$1" = -m ] && [ "$2" = pip ] && [ "$3" = install ] && [ "$4" = -q ]
[ "$5" = --require-hashes ] && [ "$6" = --only-binary=:all: ] && [ "$7" = -r ]
[ "$8" = "$TEST_ORACLE/requirements-tools.txt" ] && [ -f "$8" ]
printf 'pip setup output\n'
[ "$TEST_SETUP_FAILURE" != pip ]
""",
        "venv-conan": """#!/bin/sh
set -eu
printf 'install\n' >> "$TEST_CALLS"
[ "$#" = 6 ] && [ "$1" = install ] && [ "$2" = . ] && [ "$3" = --build=never ]
[ "$4" = "--output-folder=$PWD/out" ]
[ "$5" = "-pr:h=$TEST_ORACLE/gnu17.profile" ] && [ "$6" = "-pr:b=$TEST_ORACLE/gnu17.profile" ]
[ -f "$TEST_ORACLE/gnu17.profile" ] && [ -f conanfile.txt ] && [ ! -e "$CONAN_HOME" ]
mkdir -p "$CONAN_HOME/recipe" "$PWD/out"
touch "$CONAN_HOME/recipe/conanfile.py"
chmod 0444 "$CONAN_HOME/recipe/conanfile.py"
chmod 0555 "$CONAN_HOME/recipe"
if [ -n "$TEST_DIAGNOSTIC" ]; then
    printf '%s\n' "$TEST_DIAGNOSTIC" >&2
    exit 1
fi
printf 'Install finished successfully\n'
if [ "$TEST_OUTPUT" != missing-toolchain ]; then
    touch "$PWD/out/conan_toolchain.cmake"
fi
case "$TEST_OUTPUT" in
    camel) touch "$PWD/out/utConfig.cmake" ;;
    missing-config) : ;;
    directory-config) mkdir "$PWD/out/ut-config.cmake" ;;
    *) touch "$PWD/out/ut-config.cmake" ;;
esac
""",
    }
    for name, script in scripts.items():
        path = tools / name
        path.write_text(script, encoding="utf-8", newline="\n")
        path.chmod(0o755)
    return tools


def run_oracle(
    tools: Path,
    project: Path,
    case_id: str = REPAIR,
    *,
    diagnostic: str = "",
    setup_failure: str = "",
    generated: str = "",
    wrapped: bool = True,
) -> subprocess.CompletedProcess[str]:
    assert SH is not None
    result = subprocess.run(
        [
            SH,
            "-c",
            (
                'bin=$(cd "$1" && pwd) || exit 97; '
                'TEST_ORACLE=$(cd "$5" && pwd) || exit 97; '
                'export PATH="$bin:${2:+$2:}$PATH" TEST_CALLS="$bin/../calls" TEST_ORACLE; '
                'test "$(command -v python)" = "$bin/python" || exit 96; '
                "status=0; "
                'if [ -n "$3" ]; then sh -c "$3" test-wrapper "$4" sh "$TEST_ORACLE/oracle.sh" || status=$?; '
                'else sh "$TEST_ORACLE/oracle.sh" || status=$?; fi; '
                'if [ -f "$TEST_CALLS.work" ] && [ -d "$(cat "$TEST_CALLS.work")" ]; '
                'then printf "Oracle work directory was left behind\\n" >&2; exit 95; fi; '
                'exit "$status"'
            ),
            "test-oracle",
            tools.as_posix(),
            "/usr/bin:/bin" if os.name == "nt" else "",
            WRAPPER if wrapped else "",
            TOKEN,
            (CASES / case_id).as_posix(),
        ],
        cwd=project,
        env={
            **{
                key: os.environ[key]
                for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR")
                if key in os.environ
            },
            **dict.fromkeys(
                (
                    "CONAN_HOME",
                    "CONAN_USER_HOME",
                    "CONAN_LOGIN_USERNAME",
                    "CONAN_PASSWORD",
                    "PIP_INDEX_URL",
                    "PIP_EXTRA_INDEX_URL",
                    "PIP_CONSTRAINT",
                    "PIP_CONFIG_FILE",
                    "PIP_NO_CACHE_DIR",
                    "PIP_DISABLE_PIP_VERSION_CHECK",
                    "PYTHONPATH",
                    "PYTHONHOME",
                    "PYTHONSTARTUP",
                    "PYTHONUSERBASE",
                ),
                "override",
            ),
            "TEST_SETUP_FAILURE": setup_failure,
            "TEST_DIAGNOSTIC": diagnostic,
            "TEST_OUTPUT": generated,
        },
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    if wrapped:
        assert result.returncode == 0, result.stderr
        assert all(line.startswith(TOKEN + " ") for line in result.stdout.splitlines())
    return result


@requires_shell
@pytest.mark.parametrize("case_id", [REPAIR, COMPATIBLE, "alternate"])
def test_conan_oracle_accepts_manifest_and_cleans_read_only_cache(
    fake_tools: Path, case_id: str
) -> None:
    project = fake_tools.parent / "project"
    baseline = COMPATIBLE if case_id == COMPATIBLE else REPAIR
    shutil.copytree(CASES / baseline / "project", project)
    if case_id == "alternate":
        manifest = project / "conanfile.txt"
        data, count = re.subn(
            rb"boost-ext-ut/[0-9.]+", b"boost-ext-ut/9.9.9", manifest.read_bytes()
        )
        assert count == 1
        manifest.write_bytes(data)
    (project / "extra.txt").touch()
    result = run_oracle(
        fake_tools,
        project,
        baseline,
        wrapped=case_id != COMPATIBLE,
        generated="camel" if case_id == "alternate" else "",
    )
    if case_id == COMPATIBLE:
        assert (result.returncode, result.stdout, result.stderr) == (
            0,
            "conan resolved\n",
            "",
        )
    else:
        assert result.stdout.splitlines() == [f"{TOKEN} EXIT 0"]
    assert (fake_tools.parent / "calls").read_text(encoding="utf-8").splitlines() == [
        "venv",
        "pip",
        "install",
    ]
    assert not (project / "out").exists()


@requires_shell
@pytest.mark.parametrize(
    ("diagnostic", "status", "failure"),
    [
        (INVALID, 1, "ConanInvalidPackage"),
        (
            (
                "ERROR: There are invalid packages:\n"
                "boost-ext-ut/2.3.1: Invalid: The required C++ standard is not met."
            ),
            1,
            "ConanInvalidPackage",
        ),
        (
            (
                "ERROR: There are invalid packages:\n"
                "boost-ext-ut/2.3.1: Invalid: The configured cppstd is unsupported."
            ),
            1,
            "ConanInvalidPackage",
        ),
        (
            (
                "compiler.cppstd=gnu17\nERROR: There are invalid packages:\n"
                "boost-ext-ut/2.3.1: Invalid: compiler.version 14 is not supported"
            ),
            1,
            "UnclassifiedBuildFailure",
        ),
        (f"Connection refused\nMissing binary\n{INVALID}", 1, "ConanInvalidPackage"),
        ("Missing binary", 1, "ConanMissingBinary"),
        ("Connection refused\nMissing binary", 1, "ConanMissingBinary"),
        ("Temporary failure in name resolution", 75, None),
        ("Name or service not known", 75, None),
        ("Network is unreachable", 75, None),
        ("No route to host", 75, None),
        ("Max retries exceeded", 75, None),
        ("Connection refused", 75, None),
        ("Connection reset", 75, None),
        ("Connection aborted", 75, None),
        ("timed out", 75, None),
        ("Unable to connect to remote", 75, None),
        ("ConnectionError", 75, None),
        ("ReadTimeout", 75, None),
        ("SSL", 75, None),
        ("certificate verify failed", 75, None),
        ("Response status code: 503", 75, None),
        ("HTTP 429", 75, None),
        ("503 Server Error", 75, None),
        ("ERROR: 429 Client Error", 75, None),
        (
            "404 Unable to find boost-ext-ut/2.3.1 in remotes",
            1,
            "UnclassifiedBuildFailure",
        ),
        ("Response status code: 403", 1, "UnclassifiedBuildFailure"),
        ("HTTP 408: Request timed out", 1, "UnclassifiedBuildFailure"),
        ("408 Request timed out", 1, "UnclassifiedBuildFailure"),
    ],
)
def test_conan_oracle_classifies_install_failure(
    fake_tools: Path,
    diagnostic: str,
    status: int,
    failure: str | None,
) -> None:
    project = fake_tools.parent / "project"
    shutil.copytree(CASES / REPAIR / "project", project)
    result = run_oracle(fake_tools, project, diagnostic=diagnostic)
    observed = parse_observation(result.stdout, TOKEN)
    assert (observed.exit_status, observed.failure_class, observed.error_class) == (
        status,
        failure,
        "InfrastructureError" if status == 75 else None,
    )
    assert (fake_tools.parent / "calls").read_text(encoding="utf-8").splitlines() == [
        "venv",
        "pip",
        "install",
    ]


@requires_shell
@pytest.mark.parametrize("step", ["venv", "pip"])
def test_conan_oracle_treats_setup_failures_as_infrastructure(
    fake_tools: Path, step: str
) -> None:
    project = fake_tools.parent / "project"
    shutil.copytree(CASES / REPAIR / "project", project)
    result = run_oracle(fake_tools, project, setup_failure=step)
    assert result.stdout.splitlines() == [
        f"{TOKEN} INFRASTRUCTURE_ERROR",
        f"{TOKEN} EXIT 75",
    ]
    calls = (fake_tools.parent / "calls").read_text(encoding="utf-8").splitlines()
    assert calls == (["venv"] if step == "venv" else ["venv", "pip"])


@requires_shell
@pytest.mark.parametrize(
    "generated", ["missing-config", "missing-toolchain", "directory-config"]
)
def test_conan_oracle_requires_generated_files(
    fake_tools: Path, generated: str
) -> None:
    project = fake_tools.parent / "project"
    shutil.copytree(CASES / COMPATIBLE / "project", project)
    result = run_oracle(fake_tools, project, COMPATIBLE, generated=generated)
    assert result.stdout.splitlines() == [
        f"{TOKEN} CLASS AppFailure",
        f"{TOKEN} EXIT 1",
    ]


@requires_shell
@pytest.mark.parametrize(
    ("before", "after"),
    [
        *[
            (b"CMakeToolchain\n", b"CMakeToolchain\n\n[" + section + b"]\n")
            for section in (
                b"options",
                b"conf",
                b"settings",
                b"tool_requires",
                b"test_requires",
                b"layout",
                b"replace_requires",
                b"imports",
            )
        ],
        (b"boost-ext-ut/2.3.1\n", b"boost-ext-ut/2.3.1\nother/1.0.0\n"),
        (b"[requires]", b"# a comment\n[requires]"),
        (b"\n", b"\r\n"),
        (b"CMakeDeps\n", b"\tCMakeDeps\n"),
        (b"CMakeDeps\n", b"CMakeDeps \n"),
        (b"CMakeDeps\nCMakeToolchain", b"CMakeToolchain\nCMakeDeps"),
        (b"/2.3.1", b"/[>=1 <2]"),
        (b"/2.3.1", b"/2.3.1@user/channel"),
        (b"/2.3.1", b"/2.3.1@"),
        (b"/2.3.1", b"/2.3.1#abcdef"),
        (b"/2.3.1", b"/2.3.1-rc1"),
        (b"CMakeToolchain\n", b"CMakeToolchain"),
        (b"CMakeDeps", b"CMake\x00Deps"),
        (b"[requires]\n", b"[requires]\n[requires]\n"),
        (b"boost-ext-ut/2.3.1\n", b"boost-ext-ut/2.3.1\nboost-ext-ut/2.3.1\n"),
        (
            b"[requires]\nboost-ext-ut/2.3.1\n\n[generators]\nCMakeDeps\nCMakeToolchain\n",
            b"[generators]\nCMakeDeps\nCMakeToolchain\n\n[requires]\nboost-ext-ut/2.3.1\n",
        ),
        (b"[requires]", b"\xef\xbb\xbf[requires]"),
    ],
)
def test_conan_oracle_rejects_invalid_manifests(
    fake_tools: Path, before: bytes, after: bytes
) -> None:
    project = fake_tools.parent / "project"
    shutil.copytree(CASES / REPAIR / "project", project)
    manifest = project / "conanfile.txt"
    data = manifest.read_bytes()
    assert before in data
    manifest.write_bytes(data.replace(before, after))
    assert_invalid_manifest(fake_tools, project)


@requires_shell
def test_conan_oracle_rejects_missing_manifest(fake_tools: Path) -> None:
    project = fake_tools.parent / "project"
    project.mkdir()
    assert_invalid_manifest(fake_tools, project)


def assert_invalid_manifest(fake_tools: Path, project: Path) -> None:
    result = run_oracle(fake_tools, project)
    assert result.stdout.splitlines() == [
        f"{TOKEN} CLASS InvalidManifest",
        f"{TOKEN} EXIT 2",
    ]
    assert not (fake_tools.parent / "calls").exists()
