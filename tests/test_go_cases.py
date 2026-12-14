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
REPAIR = "go-chi-arm64-repair"
COMPATIBLE = "go-chi-arm64-compatible"
GIT = shutil.which("git")
SH = shutil.which("sh")
if SH is None and os.name == "nt" and GIT is not None:
    git_shell = Path(GIT).parents[1] / "usr" / "bin" / "sh.exe"
    if git_shell.is_file():
        SH = str(git_shell)

DIGEST = "sha256:949a23396a9cbb2dedef036fc159d72b58a239ddc0c04fae2df73b8087949938"
EXPECTED = "chi router ready\n"
TOKEN = "test-token"
requires_shell = pytest.mark.skipif(
    SH is None, reason="POSIX sh (including Git Bash) is unavailable"
)


@pytest.mark.parametrize(
    ("case_id", "outcome", "failure"),
    [(REPAIR, "repair", "GoVersionTooOld"), (COMPATIBLE, "compatible", None)],
)
def test_go_case_pins(case_id: str, outcome: str, failure: str | None) -> None:
    directory = CASES / case_id
    spec = CaseSpec.model_validate_json((directory / "case.json").read_bytes())
    assert (spec.id, spec.ecosystem, spec.outcome_class) == (case_id, "go", outcome)
    assert spec.expected_failure_class == failure
    assert (spec.target.cpu, spec.target.label, spec.target.runtime) == (
        "arm64",
        "linux/arm64",
        "go 1.22.12",
    )
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", DIGEST)
    assert pinned_image(spec) == f"golang:1.22.12-bookworm@{DIGEST}"
    assert spec.oracle.command == ["/bin/sh", "{oracle}/oracle.sh"]
    assert spec.allowed_edits == (["go.mod"] if outcome == "repair" else [])
    assert spec.executable_files == []
    project = snapshot(directory / "project")
    assert set(project) == {"go.mod", "main.go"}
    assert spec.pins.source_tree_sha256 == tree_hash(project, [])
    assert spec.pins.oracle_sha256 == {
        "oracle.sh": hashlib.sha256((directory / "oracle.sh").read_bytes()).hexdigest()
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


def test_go_fix_pin_is_confined_to_control_and_evidence() -> None:
    assert GIT is not None
    control = (CASES / COMPATIBLE / "project/go.mod").read_text(encoding="utf-8")
    version = re.search(
        r"^require github\.com/go-chi/chi/v5 (v\S+)$", control, re.MULTILINE
    )
    assert version is not None
    result = subprocess.run(
        [
            GIT,
            "grep",
            "-l",
            "-F",
            "-e",
            version[1],
            "--",
            ".",
            f":(exclude)benchmarks/cases/{COMPATIBLE}",
            ":(exclude,glob)docs/evidence/go_gaps*.json",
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


def test_go_oracles_are_identical() -> None:
    assert (CASES / REPAIR / "oracle.sh").read_bytes() == (
        CASES / COMPATIBLE / "oracle.sh"
    ).read_bytes()


@pytest.fixture
def fake_go(tmp_path: Path) -> Path:
    tools = tmp_path / "bin"
    tools.mkdir()
    go = tools / "go"
    go.write_text(
        """#!/bin/sh
set -eu
printf '%s\n' "$1" >> "$TEST_CALLS"
case "$1" in
    version) printf 'go version go1.22.12 linux/arm64\n' ;;
    build)
        [ "$2" = -o ] && [ "$4" = . ]
        [ "$GOTOOLCHAIN:$GOFLAGS:$CGO_ENABLED" = 'local:-mod=mod -modcacherw:0' ]
        [ "$GOPROXY" = https://proxy.golang.org ] && [ -z "${GOSUMDB+x}" ]
        [ "$PWD" = "${3%/*}/project" ]
        [ "$(cat "${3%/*}/version.log")" = 'go version go1.22.12 linux/arm64' ]
        for cache in "$GOCACHE" "$GOMODCACHE" "$GOPATH"; do
            [ -d "$cache" ] && [ -z "$(ls -A "$cache")" ]
            [ "${cache%/*}" = "${3%/*}" ]
        done
        printf '%s\n' "${3%/*}" > "$TEST_CALLS.work"
        mkdir "$GOMODCACHE/module"
        touch "$GOMODCACHE/module/go.mod" "$GOMODCACHE/module/source.go"
        chmod 0444 "$GOMODCACHE/module/go.mod" "$GOMODCACHE/module/source.go"
        chmod 0555 "$GOMODCACHE/module"
        touch go.sum
        if [ -n "$TEST_DIAGNOSTIC" ]; then
            printf '%s\n' "$TEST_DIAGNOSTIC" >&2
            exit 1
        fi
        printf '#!/bin/sh\nprintf "%%s" "$TEST_APP_OUTPUT"\n' > "$3"
        chmod +x "$3"
        ;;
    *) exit 98 ;;
esac
""",
        encoding="utf-8",
        newline="\n",
    )
    go.chmod(0o755)
    return tools


@requires_shell
@pytest.mark.parametrize(
    ("case_id", "diagnostic", "app_output", "status", "failure", "error"),
    [
        (COMPATIBLE, "", EXPECTED, 0, None, None),
        (REPAIR, "", EXPECTED, 0, None, None),
        (
            REPAIR,
            "go: chi requires go >= 1.24 (running go 1.22.12; GOTOOLCHAIN=local)",
            "",
            1,
            "GoVersionTooOld",
            None,
        ),
        (
            REPAIR,
            "go: chi requires go 1.23 (running go 1.22.12)",
            "",
            1,
            "GoVersionTooOld",
            None,
        ),
        (
            REPAIR,
            "dial tcp: i/o timeout\ngo: chi requires go >= 1.24 (running go 1.22.12)",
            "",
            1,
            "GoVersionTooOld",
            None,
        ),
        (
            REPAIR,
            "Get https://proxy.golang.org/test: dial tcp: i/o timeout",
            "",
            75,
            None,
            "InfrastructureError",
        ),
        (
            REPAIR,
            "Get https://proxy.golang.org/test: 502 Bad Gateway",
            "",
            75,
            None,
            "InfrastructureError",
        ),
        (
            REPAIR,
            "Get https://sum.golang.org/lookup/test: TLS handshake timeout",
            "",
            75,
            None,
            "InfrastructureError",
        ),
        (REPAIR, "missing import", "", 1, "UnclassifiedBuildFailure", None),
        (
            REPAIR,
            "crypto/tls: undefined: certificate",
            "",
            1,
            "UnclassifiedBuildFailure",
            None,
        ),
        (
            REPAIR,
            "Get https://example.test: tls handshake timeout",
            "",
            1,
            "UnclassifiedBuildFailure",
            None,
        ),
        (
            REPAIR,
            "reading https://proxy.golang.org/test: 404 Not Found",
            "",
            1,
            "UnclassifiedBuildFailure",
            None,
        ),
        (
            REPAIR,
            "reading https://proxy.golang.org/test: 410 Gone",
            "",
            1,
            "UnclassifiedBuildFailure",
            None,
        ),
        (COMPATIBLE, "", EXPECTED + "\n", 1, "AppFailure", None),
    ],
)
def test_go_oracle_uses_fake_go(
    fake_go: Path,
    case_id: str,
    diagnostic: str,
    app_output: str,
    status: int,
    failure: str | None,
    error: str | None,
) -> None:
    project = fake_go.parent / "project"
    shutil.copytree(CASES / case_id / "project", project)
    result = run_oracle(fake_go, project, case_id, diagnostic, app_output)
    observed = parse_observation(result.stdout, TOKEN)
    assert (observed.exit_status, observed.failure_class, observed.error_class) == (
        status,
        failure,
        error,
    )
    assert (fake_go.parent / "calls").read_text(encoding="utf-8").splitlines() == [
        "version",
        "build",
    ]
    assert not (project / "go.sum").exists()


def run_oracle(
    fake_go: Path,
    project: Path,
    case_id: str = REPAIR,
    diagnostic: str = "",
    app_output: str = EXPECTED,
    *,
    wrapped: bool = True,
) -> subprocess.CompletedProcess[str]:
    assert SH is not None
    result = subprocess.run(
        [
            SH,
            "-c",
            (
                'bin=$(cd "$1" && pwd) || exit 97; '
                'export PATH="$bin:${2:+$2:}$PATH" TEST_CALLS="$bin/../calls"; '
                'test "$(command -v go)" = "$bin/go" || exit 96; '
                "status=0; "
                'if [ -n "$3" ]; then sh -c "$3" test-wrapper "$4" sh "$5" || status=$?; '
                'else sh "$5" || status=$?; fi; '
                'if [ -f "$TEST_CALLS.work" ] && [ -d "$(cat "$TEST_CALLS.work")" ]; '
                'then printf "Oracle work directory was left behind\\n" >&2; exit 95; fi; '
                'exit "$status"'
            ),
            "test-oracle",
            fake_go.as_posix(),
            "/usr/bin:/bin" if os.name == "nt" else "",
            WRAPPER if wrapped else "",
            TOKEN,
            (CASES / case_id / "oracle.sh").as_posix(),
        ],
        cwd=project,
        env={
            **{
                key: os.environ[key]
                for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR")
                if key in os.environ
            },
            "TEST_DIAGNOSTIC": diagnostic,
            "TEST_APP_OUTPUT": app_output,
            "GOSUMDB": "off",
        },
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if wrapped:
        assert result.returncode == 0, result.stderr
        assert all(line.startswith(TOKEN + " ") for line in result.stdout.splitlines())
    return result


@requires_shell
@pytest.mark.parametrize(
    ("case_id", "diagnostic", "status", "output"),
    [
        (COMPATIBLE, "", 0, EXPECTED),
        (
            REPAIR,
            "go: chi requires go >= 1.24",
            1,
            "REPROPROOF_FAILURE_CLASS=GoVersionTooOld\n",
        ),
    ],
    ids=["success", "build-failure"],
)
def test_go_oracle_cleans_read_only_cache(
    fake_go: Path, case_id: str, diagnostic: str, status: int, output: str
) -> None:
    project = fake_go.parent / "project"
    shutil.copytree(CASES / case_id / "project", project)
    result = run_oracle(fake_go, project, case_id, diagnostic, wrapped=False)
    assert (result.returncode, result.stdout, result.stderr) == (status, output, "")
    assert (fake_go.parent / "calls.work").is_file()


@requires_shell
@pytest.mark.parametrize(
    ("mutation", "line"),
    [
        (
            "append",
            "replace github.com/go-chi/chi/v5 => github.com/example/fork/v5 v5.0.0",
        ),
        ("append", "exclude github.com/go-chi/chi/v5 v5.0.0"),
        ("append", "retract v1.0.0"),
        ("append", "toolchain go1.22.12"),
        ("append", "godebug default=go1.22"),
        ("append", "require github.com/go-chi/chi/v5 v5.0.0"),
        ("append", "require (\n    github.com/go-chi/chi/v5 v5.0.0\n)"),
        ("append", "// comment"),
        ("append", "go 1.22"),
        ("append", "module example.com/reproproof/chicase"),
        ("replace-go", "go\t1.22"),
        ("replace-go", "go 1.22 "),
        ("replace-go", ""),
        ("crlf", ""),
        ("missing", "go.mod"),
        ("missing", "main.go"),
    ],
)
def test_oracle_rejects_unsafe_projects(
    fake_go: Path, mutation: str, line: str
) -> None:
    project = fake_go.parent / "project"
    shutil.copytree(CASES / REPAIR / "project", project)
    manifest = project / "go.mod"
    if mutation == "append":
        manifest.write_bytes(manifest.read_bytes() + line.encode() + b"\n")
    elif mutation == "replace-go":
        manifest.write_bytes(
            manifest.read_bytes().replace(b"go 1.22\n", line.encode() + b"\n")
        )
    elif mutation == "crlf":
        manifest.write_bytes(manifest.read_bytes().replace(b"\n", b"\r\n"))
    else:
        (project / line).unlink()
    result = run_oracle(fake_go, project)
    assert result.stdout.splitlines() == [
        f"{TOKEN} CLASS InvalidManifest",
        f"{TOKEN} EXIT 2",
    ]
    assert not (fake_go.parent / "calls").exists()


@requires_shell
def test_oracle_accepts_go_patch_directive(fake_go: Path) -> None:
    project = fake_go.parent / "project"
    shutil.copytree(CASES / REPAIR / "project", project)
    manifest = project / "go.mod"
    manifest.write_bytes(manifest.read_bytes().replace(b"go 1.22\n", b"go 1.22.12\n"))
    assert run_oracle(fake_go, project).stdout.splitlines() == [f"{TOKEN} EXIT 0"]


@requires_shell
def test_oracle_accepts_alternate_chi_pin(fake_go: Path) -> None:
    project = fake_go.parent / "project"
    shutil.copytree(CASES / REPAIR / "project", project)
    manifest = project / "go.mod"
    contents, replacements = re.subn(
        rb"^(require github\.com/go-chi/chi/v5 )v[0-9]+\.[0-9]+\.[0-9]+$",
        rb"\g<1>v5.9.9",
        manifest.read_bytes(),
        flags=re.MULTILINE,
    )
    assert replacements == 1
    manifest.write_bytes(contents)
    assert run_oracle(fake_go, project).stdout.splitlines() == [f"{TOKEN} EXIT 0"]
    assert (fake_go.parent / "calls").read_text(encoding="utf-8").splitlines() == [
        "version",
        "build",
    ]
