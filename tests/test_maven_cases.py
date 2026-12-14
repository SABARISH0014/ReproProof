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
REPAIR = "maven-logback-arm64-repair"
COMPATIBLE = "maven-logback-arm64-compatible"
MAIN = "src/main/java/example/Main.java"
GIT = shutil.which("git")
SH = shutil.which("sh")
if SH is None and os.name == "nt" and GIT is not None:
    git_shell = Path(GIT).parents[1] / "usr" / "bin" / "sh.exe"
    if git_shell.is_file():
        SH = str(git_shell)

DIGEST = "sha256:fb202aee3d84117bc9b1db9047f3f37c4a88a9c7da119de7f7b551de4f3b146c"
EXPECTED = "logback ready\n"
TOKEN = "test-token"
VERSION_ERROR = "bad class file: class file has wrong version 55.0, should be 52.0"
MAVEN_DNS_ERROR = (
    "[ERROR] Plugin org.apache.maven.plugins:maven-resources-plugin:3.3.1 or one of its dependencies could not be resolved:\n"
    "[ERROR]         The following artifacts could not be resolved: "
    "org.apache.maven.plugins:maven-resources-plugin:pom:3.3.1 (absent): "
    "Could not transfer artifact org.apache.maven.plugins:maven-resources-plugin:pom:3.3.1 "
    "from/to central (https://repo.maven.apache.org/maven2): "
    "repo.maven.apache.org: Temporary failure in name resolution"
)
requires_shell = pytest.mark.skipif(
    SH is None, reason="POSIX sh (including Git Bash) is unavailable"
)


@pytest.mark.parametrize(
    ("case_id", "outcome", "failure"),
    [(REPAIR, "repair", "JavaVersionTooOld"), (COMPATIBLE, "compatible", None)],
)
def test_maven_case_pins(case_id: str, outcome: str, failure: str | None) -> None:
    directory = CASES / case_id
    spec = CaseSpec.model_validate_json((directory / "case.json").read_bytes())
    assert (spec.id, spec.ecosystem, spec.outcome_class) == (case_id, "maven", outcome)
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
        "java 8 (maven 3.9.16)",
    )
    assert pinned_image(spec) == f"maven:3.9.16-eclipse-temurin-8-noble@{DIGEST}"
    assert spec.oracle.command == ["/bin/sh", "{oracle}/oracle.sh"]
    assert spec.allowed_edits == (["pom.xml"] if outcome == "repair" else [])
    assert spec.executable_files == []
    project = snapshot(directory / "project")
    assert set(project) == {"pom.xml", MAIN}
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


def test_maven_project_and_oracle_copies() -> None:
    repair, control = CASES / REPAIR, CASES / COMPATIBLE
    for path in ("oracle.sh", f"project/{MAIN}"):
        assert (repair / path).read_bytes() == (control / path).read_bytes()
    pattern = rb"<logback\.version>[0-9]+\.[0-9]+\.[0-9]+</logback\.version>"
    repair_pom, control_pom = [
        (case / "project/pom.xml").read_bytes() for case in (repair, control)
    ]
    assert repair_pom != control_pom
    assert re.sub(pattern, b"PIN", repair_pom) == re.sub(pattern, b"PIN", control_pom)


def test_maven_fix_pin_is_confined_to_control_and_existing_evidence() -> None:
    assert GIT is not None
    control = (CASES / COMPATIBLE / "project/pom.xml").read_text(encoding="utf-8")
    version = re.search(r"<logback\.version>([0-9.]+)</logback\.version>", control)
    assert version is not None
    result = subprocess.run(
        [
            GIT,
            "grep",
            "--untracked",
            "-l",
            "-F",
            "-e",
            version[1],
            "--",
            ".",
            f":(exclude)benchmarks/cases/{COMPATIBLE}",
            ":(exclude)docs/evidence/maven_gaps_java_8_wide.json",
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


def test_case_files_do_not_reference_private_windows_directories() -> None:
    assert GIT is not None
    result = subprocess.run(
        [
            GIT,
            "grep",
            "--untracked",
            "-li",
            "-E",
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
def fake_maven(tmp_path: Path) -> Path:
    tools = tmp_path / "bin"
    tools.mkdir()
    mvn = tools / "mvn"
    mvn.write_text(
        """#!/bin/sh
set -eu
[ "$MAVEN_OPTS" = -Xmx768m ] && [ "$MAVEN_SKIP_RC" = true ]
[ -z "${MAVEN_ARGS+x}${MAVEN_CONFIG+x}${MAVEN_PROJECTBASEDIR+x}" ]
[ -z "${MAVEN_EXT_CLASS_PATH+x}${MAVEN_BASEDIR+x}" ]
[ -z "${JAVA_TOOL_OPTIONS+x}${_JAVA_OPTIONS+x}${CLASSPATH+x}${JDK_JAVA_OPTIONS+x}" ]
work=${PWD%/project}
[ -f pom.xml ] && [ -f src/main/java/example/Main.java ]
[ ! -e .mvn ] && [ ! -e extra.txt ]
printf '%s\n' "$work" > "$TEST_CALLS.work"
if [ "$1" = -version ]; then
    printf 'version\n' >> "$TEST_CALLS"
    printf 'Apache Maven fake\n'
    exit 0
fi
printf 'build\n' >> "$TEST_CALLS"
[ "$(cat "$work/version.log")" = 'Apache Maven fake' ]
[ "$#" = 10 ]
[ "$1" = -B ] && [ "$2" = -ntp ]
[ "$3" = -s ] && [ "$4" = "$work/settings.xml" ]
[ "$5" = -gs ] && [ "$6" = "$work/settings.xml" ]
[ "$(cat "$4")" = '<settings/>' ]
[ "$7" = "-Dmaven.repo.local=$work/repository" ]
[ "$8" = compile ] && [ "$9" = dependency:build-classpath ]
[ "${10}" = "-Dmdep.outputFile=$work/cp.txt" ]
repository=${7#*=}
[ -d "$repository" ] && [ -z "$(ls -A "$repository")" ]
mkdir "$repository/dependency"
touch "$repository/dependency/library.jar"
chmod 0444 "$repository/dependency/library.jar"
chmod 0555 "$repository/dependency"
if [ -n "$TEST_DIAGNOSTIC" ]; then
    printf '%s\n' "$TEST_DIAGNOSTIC" >&2
    exit 1
fi
if [ "$TEST_UNREADABLE_CLASSPATH" = 1 ]; then
    mkdir "$work/cp.txt"
else
    printf '%s\n' "$repository/dependency/library.jar" > "$work/cp.txt"
fi
""",
        encoding="utf-8",
        newline="\n",
    )
    java = tools / "java"
    java.write_text(
        """#!/bin/sh
set -eu
printf 'java\n' >> "$TEST_CALLS"
[ "$#" = 3 ] && [ "$1" = -cp ] && [ "$3" = example.Main ]
[ "$2" = "target/classes:${PWD%/project}/repository/dependency/library.jar" ]
printf '%s' "$TEST_APP_OUTPUT"
exit "$TEST_APP_STATUS"
""",
        encoding="utf-8",
        newline="\n",
    )
    mvn.chmod(0o755)
    java.chmod(0o755)
    return tools


def run_oracle(
    fake_maven: Path,
    project: Path,
    case_id: str = REPAIR,
    *,
    diagnostic: str = "",
    app_output: str = EXPECTED,
    app_status: int = 0,
    unreadable_classpath: bool = False,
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
                'test "$(command -v mvn)" = "$bin/mvn" || exit 96; '
                'test "$(command -v java)" = "$bin/java" || exit 96; '
                "status=0; "
                'if [ -n "$3" ]; then sh -c "$3" test-wrapper "$4" sh "$5" || status=$?; '
                'else sh "$5" || status=$?; fi; '
                'if [ -f "$TEST_CALLS.work" ] && [ -d "$(cat "$TEST_CALLS.work")" ]; '
                'then printf "Oracle work directory was left behind\\n" >&2; exit 95; fi; '
                'exit "$status"'
            ),
            "test-oracle",
            fake_maven.as_posix(),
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
            "MAVEN_ARGS": "test-override",
            "MAVEN_CONFIG": "test-override",
            "MAVEN_PROJECTBASEDIR": "test-override",
            "MAVEN_EXT_CLASS_PATH": "test-override",
            "MAVEN_BASEDIR": "test-override",
            "JAVA_TOOL_OPTIONS": "-Dtest.override=true",
            "_JAVA_OPTIONS": "-Dtest.override=true",
            "CLASSPATH": "test-override",
            "JDK_JAVA_OPTIONS": "-Dtest.override=true",
            "TEST_DIAGNOSTIC": diagnostic,
            "TEST_APP_OUTPUT": app_output,
            "TEST_APP_STATUS": str(app_status),
            "TEST_UNREADABLE_CLASSPATH": "1" if unreadable_classpath else "0",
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
def test_maven_oracle_accepts_pom_and_cleans_read_only_repository(
    fake_maven: Path, case_id: str
) -> None:
    project = fake_maven.parent / "project"
    baseline = COMPATIBLE if case_id == COMPATIBLE else REPAIR
    shutil.copytree(CASES / baseline / "project", project)
    if case_id == "alternate":
        pom = project / "pom.xml"
        data, count = re.subn(
            rb"<logback\.version>[0-9.]+</logback\.version>",
            b"<logback.version>9.9.9</logback.version>",
            pom.read_bytes(),
        )
        assert count == 1
        pom.write_bytes(data)
    (project / ".mvn").mkdir()
    (project / ".mvn/maven.config").write_text("--another-option", encoding="utf-8")
    (project / "extra.txt").touch()
    result = run_oracle(fake_maven, project, baseline, wrapped=case_id != COMPATIBLE)
    if case_id == COMPATIBLE:
        assert (result.returncode, result.stdout, result.stderr) == (0, EXPECTED, "")
    else:
        assert result.stdout.splitlines() == [f"{TOKEN} EXIT 0"]
    assert (fake_maven.parent / "calls").read_text(encoding="utf-8").splitlines() == [
        "version",
        "build",
        "java",
    ]
    assert not (project / "target").exists()


@requires_shell
@pytest.mark.parametrize(
    ("diagnostic", "status", "failure"),
    [
        (MAVEN_DNS_ERROR, 75, None),
        (VERSION_ERROR, 1, "JavaVersionTooOld"),
        (
            "java.lang.UnsupportedClassVersionError: unsupported",
            1,
            "UnclassifiedBuildFailure",
        ),
        (f"{MAVEN_DNS_ERROR}\n{VERSION_ERROR}", 1, "JavaVersionTooOld"),
        ("Could not transfer artifact demo: name resolution failed", 75, None),
        ("Could not transfer artifact demo: Name or service not known", 75, None),
        ("Could not transfer artifact demo: No route to host", 75, None),
        ("Could not transfer artifact demo: Connection refused", 75, None),
        ("Could not transfer artifact demo: Connection reset", 75, None),
        ("Could not transfer artifact demo: timed out", 75, None),
        ("Could not transfer artifact demo: Unknown host", 75, None),
        ("Could not transfer artifact demo: Network is unreachable", 75, None),
        ("Could not transfer artifact demo: PKIX path building failed", 75, None),
        ("Could not transfer artifact demo: TLS handshake failed", 75, None),
        ("Could not transfer artifact demo: SSLException", 75, None),
        ("Could not transfer artifact demo: status code: 503", 75, None),
        ("Could not transfer artifact demo: status code: 429", 75, None),
        ("java.net.UnknownHostException: example.test", 75, None),
        ("java.net.ConnectException: failed", 75, None),
        ("java.net.SocketTimeoutException: failed", 75, None),
        ("Could not find artifact demo (404)", 1, "UnclassifiedBuildFailure"),
        (
            "Could not transfer artifact demo: status code: 403",
            1,
            "UnclassifiedBuildFailure",
        ),
        (
            "Could not transfer artifact demo: status code: 404",
            1,
            "UnclassifiedBuildFailure",
        ),
        (
            "Could not transfer artifact demo: status code: 408, reason phrase: Request timed out",
            1,
            "UnclassifiedBuildFailure",
        ),
        ("compilation failed", 1, "UnclassifiedBuildFailure"),
    ],
)
def test_maven_oracle_classifies_build_errors(
    fake_maven: Path, diagnostic: str, status: int, failure: str | None
) -> None:
    project = fake_maven.parent / "project"
    shutil.copytree(CASES / REPAIR / "project", project)
    result = run_oracle(fake_maven, project, diagnostic=diagnostic)
    observed = parse_observation(result.stdout, TOKEN)
    assert (observed.exit_status, observed.failure_class, observed.error_class) == (
        status,
        failure,
        "InfrastructureError" if status == 75 else None,
    )
    assert (fake_maven.parent / "calls").read_text(encoding="utf-8").splitlines() == [
        "version",
        "build",
    ]


@requires_shell
def test_maven_oracle_treats_unreadable_classpath_as_infrastructure(
    fake_maven: Path,
) -> None:
    project = fake_maven.parent / "project"
    shutil.copytree(CASES / COMPATIBLE / "project", project)
    result = run_oracle(fake_maven, project, COMPATIBLE, unreadable_classpath=True)
    assert result.stdout.splitlines() == [
        f"{TOKEN} INFRASTRUCTURE_ERROR",
        f"{TOKEN} EXIT 75",
    ]
    assert (fake_maven.parent / "calls").read_text(encoding="utf-8").splitlines() == [
        "version",
        "build",
    ]


@requires_shell
@pytest.mark.parametrize(
    ("output", "app_status"), [(EXPECTED + "\n", 0), (EXPECTED, 1)]
)
def test_maven_oracle_classifies_app_failure(
    fake_maven: Path, output: str, app_status: int
) -> None:
    project = fake_maven.parent / "project"
    shutil.copytree(CASES / COMPATIBLE / "project", project)
    result = run_oracle(
        fake_maven, project, COMPATIBLE, app_output=output, app_status=app_status
    )
    assert result.stdout.splitlines() == [
        f"{TOKEN} CLASS AppFailure",
        f"{TOKEN} EXIT 1",
    ]


@requires_shell
@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"</project>", b"<!-- comment -->\n</project>"),
        (b"</dependencies>", b"<dependency/>\n  </dependencies>"),
        (b"</dependency>", b"<exclusions/>\n    </dependency>"),
        (
            b"</dependency>",
            b"<systemPath>/tmp/local.jar</systemPath>\n    </dependency>",
        ),
        (b"</dependency>", b"<scope>system</scope>\n    </dependency>"),
        (b"</project>", b"<repositories/>\n</project>"),
        (b"</project>", b"<pluginRepositories/>\n</project>"),
        (b"</properties>", b"<extra>true</extra>\n  </properties>"),
        (b"<version>3.3.1</version>", b"<version>3.3.0</version>"),
        (b"</plugin>", b"<configuration/>\n      </plugin>"),
        (
            b"</properties>",
            b"<logback.version>9.9.9</logback.version>\n  </properties>",
        ),
        (b"<logback.version>1.6.8", b"<logback.version>[1,2)"),
        (b"<logback.version>1.6.8", b"<logback.version>LATEST"),
        (b"<logback.version>1.6.8", b"<logback.version>RELEASE"),
        (b"<logback.version>1.6.8", b"<logback.version>1.6.8-SNAPSHOT"),
        (b"<logback.version>1.6.8", b"<logback.version>1.6.8-rc1"),
        (b"    <logback.version>", b"\t<logback.version>"),
        (b"\n", b"\r\n"),
        (b"  </properties>", b"  </properties>\r"),
        (b"<build>", b"<build>\x00"),
        (b"</project>", b"<profiles/>\n</project>"),
        (
            b"<project ",
            b'<!DOCTYPE project [<!ENTITY label "logbackcase">]>\n<project ',
        ),
        (
            b"<artifactId>logbackcase</artifactId>",
            b"<artifactId><![CDATA[logbackcase]]></artifactId>",
        ),
        (b"  <packaging>jar</packaging>\n", b"  <packaging>jar</packaging> \n"),
        (
            b"  <version>1.0</version>\n  <packaging>jar</packaging>",
            b"  <packaging>jar</packaging>\n  <version>1.0</version>",
        ),
        (b"<logback.version>1.6.8", b"<logback.version>${env.X}"),
        (b"</dependency>", b"<scope>provided</scope>\n    </dependency>"),
        (b"</project>\n", b"</project>"),
    ],
)
def test_maven_oracle_rejects_changed_poms(
    fake_maven: Path, before: bytes, after: bytes
) -> None:
    project = fake_maven.parent / "project"
    shutil.copytree(CASES / REPAIR / "project", project)
    pom = project / "pom.xml"
    data = pom.read_bytes()
    assert before in data
    pom.write_bytes(data.replace(before, after))
    assert_invalid_manifest(fake_maven, project)


@requires_shell
@pytest.mark.parametrize("missing", ["pom.xml", MAIN])
def test_maven_oracle_rejects_missing_files(fake_maven: Path, missing: str) -> None:
    project = fake_maven.parent / "project"
    shutil.copytree(CASES / REPAIR / "project", project)
    (project / missing).unlink()
    assert_invalid_manifest(fake_maven, project)


def assert_invalid_manifest(fake_maven: Path, project: Path) -> None:
    result = run_oracle(fake_maven, project)
    assert result.stdout.splitlines() == [
        f"{TOKEN} CLASS InvalidManifest",
        f"{TOKEN} EXIT 2",
    ]
    assert not (fake_maven.parent / "calls").exists()
