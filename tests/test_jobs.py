import hashlib
import json
import os
import re
import signal
from collections.abc import Callable, Sequence
from dataclasses import replace
from html import unescape
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest
from test_repair import FAILED, IMAGE, MANIFEST, FakeDocker, FakeIndex

from reproproof.acquisition import AcquiredProject, acquire_local
from reproproof.classifier import classify, redact
from reproproof.contracts import JobState, RepairResult
from reproproof.environment import CommandResult
from reproproof.job_output import (
    ARCHIVE,
    JobReport,
    PackageError,
    publish_report,
    rename_new,
    validate_archive_name,
    write_source_zip,
)
from reproproof.jobs import JobInputError, JobRequest, JobService
from reproproof.python_index import INDEX_TIMEOUT, Release

ROOT = Path(__file__).resolve().parents[1]
DIRECT_URL = "sample-wheel @ https://host.invalid/path/token=1.0.whl"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    root.mkdir()
    (root / MANIFEST).write_bytes(b"sample-widget==2.0\n")
    return root


def source_snapshot(project: Path) -> dict[str, str]:
    return {
        path.relative_to(project).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in project.rglob("*")
        if path.is_file()
    }


def request(project: Path, name: str = "output") -> JobRequest:
    return JobRequest(
        project.parent / name, project=project, target="linux/arm64", image=IMAGE
    )


def read_report(output: Path) -> JobReport:
    return JobReport.model_validate_json((output / "report.json").read_bytes())


def assert_manifest(output: Path) -> None:
    lines = (output / "SHA256SUMS").read_text().splitlines()
    digests = dict(line.split("  ", 1)[::-1] for line in lines)
    assert set(digests) == {file.name for file in output.iterdir()} - {"SHA256SUMS"}
    for name, expected in digests.items():
        assert hashlib.sha256((output / name).read_bytes()).hexdigest() == expected


@pytest.mark.parametrize(
    "outcome", ["repaired", "compatible", "not_repaired", "unavailable", "cancelled"]
)
def test_job_outcomes_publish_expected_files(project: Path, outcome: str) -> None:
    index = FakeIndex()
    baseline = (
        CommandResult(0)
        if outcome == "compatible"
        else CommandResult(None)
        if outcome == "unavailable"
        else FAILED
    )
    docker = FakeDocker(
        "2.1" if outcome == "repaired" else None,
        baseline=baseline,
    )
    service = JobService(executor=docker, index=index)
    settings = request(project)
    source = source_snapshot(project)
    job = service.submit(settings)
    assert service.status(job) == JobState.QUEUED and service.result(job) is None
    if outcome == "cancelled":
        assert service.cancel(job) == JobState.CANCELLED
    report = service.run(job)
    assert service.result(job) == report == read_report(settings.output)
    assert service.status(job) == report.state and report.outcome == outcome
    assert report.image == IMAGE
    if outcome == "compatible":
        assert report.test_oracle_existed is False
    assert (report.result is not None) == (outcome != "cancelled")
    if report.result is not None:
        assert (
            RepairResult.model_validate_json(report.result.model_dump_json())
            == report.result
        )
        assert report.result.job.job_id == job
    assert source_snapshot(project) == source
    expected = {"report.json", "logs.txt", "SHA256SUMS"}
    if outcome == "repaired":
        expected |= {ARCHIVE, "dependency.diff", "report.html", "RUN.txt"}
        # Without a supplied oracle this is a limited repair.
        assert report.result is not None and not report.result.verified
        assert report.repair_validation == "limited"
        assert (
            settings.output / "dependency.diff"
        ).read_bytes() == report.result.execution.diff.encode()
        assert (
            report.archive_sha256
            == hashlib.sha256((settings.output / ARCHIVE).read_bytes()).hexdigest()
        )
        with ZipFile(settings.output / ARCHIVE) as archive:
            assert archive.read(MANIFEST) == b"sample-widget==2.1\n"
    else:
        assert report.archive_sha256 is None
    assert {path.name for path in settings.output.iterdir()} == expected
    assert_manifest(settings.output)
    assert not docker.containers


def test_analyse_is_independent_of_index_and_propagates_budgets(project: Path) -> None:
    docker, index = FakeDocker("2.1"), FakeIndex()
    service = JobService(executor=docker, index=index, clock=lambda: 0)
    options = replace(
        request(project), mode="analyse", step_timeout=9, total_timeout=40
    )
    result = service.run(service.submit(options))
    assert result.outcome == "baseline_failed"
    assert result.result is not None and result.result.job.budget.timeout_seconds == 40
    assert result.attempts[0].classification is not None
    assert result.attempts[0].classification.category == "version"
    assert docker.installs == ["2.0"] and not index.calls
    install = next(timeout for argv, timeout, _ in docker.calls if argv[1] == "exec")
    assert 8 < install <= 9
    assert "analyse-only" in result.reason and not (options.output / ARCHIVE).exists()


@pytest.mark.parametrize(
    "phase",
    ["acquisition", "probe", "install", "test", "index", "confirmation", "publish"],
)
def test_cancellation_in_each_phase(
    project: Path, phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reproproof import job_output, jobs

    if phase == "test":
        (project / "pytest.ini").touch()
    original = source_snapshot(project)
    docker = (
        FakeDocker("2.1", baseline=CommandResult(0))
        if phase == "test"
        else FakeDocker("2.1")
    )
    killed: list[str] = []
    gathered: list[Path] = []
    real_acquire = jobs.acquire_local
    real_publish = job_output.write_source_zip

    class Index(FakeIndex):
        def releases(
            self, package: str, *, timeout: float = INDEX_TIMEOUT
        ) -> tuple[Release, ...]:
            if phase == "index":
                service.cancel(job)
            return super().releases(package, timeout=timeout)

    def capture(*args: object, **kwargs: object) -> None:
        pytest.fail("Unexpected package write")

    def execute(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        assert service.status(job) == JobState.RUNNING
        if argv[1] == "kill":
            killed.append(argv[2])
            if argv[2] not in docker.containers:
                return CommandResult(0)
        result = docker(argv, timeout=timeout, output_limit=output_limit)
        if (
            phase == "probe"
            and argv[1] == "run"
            and "--mount" not in argv
            or phase == "install"
            and argv[1] == "exec"
            or phase == "test"
            and argv[1] == "exec"
            and argv[-1] == "pytest"
            or phase == "confirmation"
            and argv[1] == "exec"
            and docker.installs.count("2.1") == 2
        ):
            service.cancel(job)
        return result

    def acquire(path: Path, *, workspace_parent: Path) -> AcquiredProject:
        copy = real_acquire(path, workspace_parent=workspace_parent)
        gathered.append(copy.workspace)
        if phase == "acquisition":
            service.cancel(job)
        return copy

    def interrupted_publish(
        src: Path,
        dst: Path,
        *,
        checkpoint: Callable[[], None] | None,
        exclusions: dict[str, int],
    ) -> str:
        digest = real_publish(src, dst, exclusions=exclusions)
        service.cancel(job)
        return digest

    monkeypatch.setattr(jobs, "acquire_local", acquire)
    if phase == "publish":
        monkeypatch.setattr(job_output, "write_source_zip", interrupted_publish)
    else:
        monkeypatch.setattr(job_output, "write_source_zip", capture)

    service = JobService(executor=execute, index=Index())
    options = request(project)
    job = service.submit(options)
    report = service.run(job)
    assert report.outcome == "cancelled" and service.status(job) == JobState.CANCELLED
    assert report.result is not None and not report.result.verified
    assert not any(path.exists() for path in gathered)
    assert not docker.containers
    if phase in ("probe", "install", "test", "confirmation"):
        assert killed
    assert {path.name for path in options.output.iterdir()} == {
        "report.json",
        "logs.txt",
        "SHA256SUMS",
    }
    assert source_snapshot(project) == original


def test_keyboard_interrupt_kills_named_attempt(project: Path) -> None:
    docker = FakeDocker()
    killed = []

    def execute(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] == "exec":
            raise KeyboardInterrupt
        if argv[1] == "kill":
            killed.append(argv[2])
        return docker(argv, timeout=timeout, output_limit=output_limit)

    service = JobService(executor=execute, index=FakeIndex())
    assert service.run(service.submit(request(project))).outcome == "cancelled"
    assert len(killed) == 1 and not docker.containers


def test_only_one_job_and_exception_cleans_workspaces(project: Path) -> None:
    docker = FakeDocker()

    def execute(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        with pytest.raises(JobInputError, match="already"):
            service.submit(request(project, "other"))
        if argv[1] == "exec":
            docker(argv, timeout=timeout, output_limit=output_limit)
            raise RuntimeError("injected executor failure")
        return docker(argv, timeout=timeout, output_limit=output_limit)

    service = JobService(executor=execute, index=FakeIndex())
    options = request(project)
    job = service.submit(options)
    with pytest.raises(JobInputError, match="already"):
        service.submit(request(project, "other"))
    with pytest.raises(RuntimeError, match="injected"):
        service.run(job)
    assert service.status(job) == JobState.FAILURE and service.result(job) is None
    assert not options.output.exists() and not docker.containers
    assert docker.workspaces and not any(path.exists() for path in docker.workspaces)


def test_zip_is_deterministic_and_excludes_runner_and_cache_data(project: Path) -> None:
    (project / "sub").mkdir()
    (project / "sub" / "child.py").write_text("print(1)\n")
    for name in (
        ".git",
        "__pycache__",
        ".venv",
        "node_modules",
        ".reproproof-oracle-local",
    ):
        (project / name).mkdir()
        (project / name / "ignored").touch()
    (project / "ignored.pyc").touch()
    first, second = project.parent / "one.zip", project.parent / "two.zip"
    exclusions: dict[str, int] = {}
    assert write_source_zip(project, first, exclusions=exclusions) == write_source_zip(
        project, second
    )
    assert exclusions["staged oracle directories"] == 1
    assert first.read_bytes() == second.read_bytes()
    with ZipFile(first) as archive:
        assert archive.namelist() == [MANIFEST, "sub/child.py"]
        assert all(
            not name.startswith("/") and ".." not in name.split("/")
            for name in archive.namelist()
        )
        assert all(
            item.date_time == (1980, 1, 1, 0, 0, 0) for item in archive.infolist()
        )
        assert all(item.external_attr >> 16 == 0o100644 for item in archive.infolist())


@pytest.mark.parametrize(
    "condition", ["oversize", "credential", "symlink", "unsafe-path"]
)
def test_zip_refuses_unsafe_contents_and_removes_temporary_output(
    project: Path, condition: str
) -> None:
    limit = 1024
    if condition == "oversize":
        limit = 5
    elif condition == "credential":
        (project / "secret.txt").write_text("B" + "earer " + "synthetic-value")
    elif condition == "symlink":
        try:
            (project / "linked").symlink_to(project / MANIFEST)
        except OSError:
            pytest.skip("File links are unavailable on this host")
    else:
        if os.name == "nt":
            pytest.skip("Windows already rejects colon in file names")
        (project / "C:unsafe").touch()
    output = project.parent / ARCHIVE
    with pytest.raises(PackageError):
        write_source_zip(project, output, limit=limit)
    assert not output.exists() and not list(project.parent.glob(".zip-*"))


def test_html_escapes_all_report_values_and_schema_is_pinned(project: Path) -> None:
    service = JobService(executor=FakeDocker("2.1"), index=FakeIndex())
    report = service.run(service.submit(request(project)))
    hostile = '<script id="injected">boom</script>\x1b[0m\u202e\x01'
    report = report.model_copy(
        update={
            "reason": hostile,
            "attempts": (replace(report.attempts[0], logs=hostile),),
        }
    )
    folder = project.parent / "escaped"
    publish_report(
        folder,
        report,
        repaired=project,
        commit=lambda staged, out, _: rename_new(staged, out),
    )
    html = (folder / "report.html").read_text(encoding="utf-8")
    assert "<script" not in html and "&lt;script" in html and "&quot;" in html
    assert "http:" not in html and "https:" not in html
    assert all(char not in html for char in ("\x1b", "\x01", "\u202e"))
    assert "\x01" not in read_report(folder).attempts[0].logs
    schema = json.loads((ROOT / "docs/reports/v2.schema.json").read_bytes())
    assert schema == JobReport.model_json_schema()


def test_atomic_publish_refuses_a_destination_that_appears_at_commit(
    project: Path,
) -> None:
    service = JobService(
        executor=FakeDocker(baseline=CommandResult(0)), index=FakeIndex()
    )
    value = service.run(service.submit(request(project)))
    destination = project.parent / "raced"

    def race(staged: Path, output: Path, _: JobReport) -> None:
        output.mkdir()
        rename_new(staged, output)

    with pytest.raises(OSError):
        publish_report(destination, value, commit=race)
    assert destination.is_dir() and not list(destination.iterdir())
    assert not list(project.parent.glob(".reproproof-output-*"))


def test_credential_in_repaired_tree_yields_report_only(project: Path) -> None:
    payload = "B" + "earer " + "synthetic-value"
    (project / "local-notes.txt").write_text(payload)
    before = source_snapshot(project)
    service = JobService(executor=FakeDocker("2.1"), index=FakeIndex())
    options = request(project)
    result = service.run(service.submit(options))
    assert result.outcome == "unavailable"
    assert result.result is not None and not result.result.verified
    assert not (options.output / ARCHIVE).exists()
    assert payload not in (options.output / "report.json").read_text()
    assert source_snapshot(project) == before
    assert_manifest(options.output)


def test_standalone_pip_config_refused_only_when_packaging(project: Path) -> None:
    secret = "synthetic-config-password"
    (project / "pip.conf").write_text(
        f"[global]\nindex-url = https://user:{secret}@host.invalid/\n", encoding="utf-8"
    )
    docker, index = FakeDocker("2.1"), FakeIndex()
    service = JobService(executor=docker, index=index)
    options = request(project)
    report = service.run(service.submit(options))
    assert docker.installs == ["2.0", "2.1", "2.1"] and index.calls
    assert report.outcome == "unavailable"
    assert report.reason == "Credential-shaped source file: pip.conf"
    assert secret not in report.model_dump_json()
    assert not (options.output / ARCHIVE).exists()


def test_api_key_assignment_is_outside_assignment_matching() -> None:
    assignment = 'api_key = "synthetic-example"'
    assert redact(assignment) == assignment


@pytest.mark.parametrize(
    ("daemon_cpu", "execution"), [("aarch64", "native"), ("x86_64", "emulated")]
)
def test_archive_preserves_user_named_files_and_reports_safety_exclusions(
    project: Path,
    daemon_cpu: str,
    execution: str,
) -> None:
    for name in (
        "pkg/oracle.py",
        "docs/case.json",
        "pkg/benchmarks/bench.py",
        "fixes-manifest.json",
        "oracle.sh",
    ):
        file = project / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(name.encode())
    expected = {
        file.relative_to(project).as_posix(): file.read_bytes()
        for file in project.rglob("*")
        if file.is_file()
    }
    expected[MANIFEST] = b"sample-widget==2.1\n"
    for name in (".hg", ".venv"):
        (project / name).mkdir()
        (project / name / "excluded").touch()
    service = JobService(
        executor=FakeDocker("2.1", host_arch=daemon_cpu), index=FakeIndex()
    )
    options = request(project)
    report = service.run(service.submit(options))
    with ZipFile(options.output / ARCHIVE) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == expected
    assert report.exclusions == {
        "version control": 1,
        "caches and installed dependencies": 1,
    }
    instructions = (options.output / "RUN.txt").read_text()
    assert "Source paths were excluded" in instructions
    assert all(category in instructions for category in report.exclusions)
    assert f"Tested platform: linux/arm64 ({execution})." in instructions


def test_user_oracle_prefixed_directory_is_acquired_but_counted_only_in_zip(
    project: Path,
) -> None:
    relative = Path("pkg/.reproproof-oracle-user/source.py")
    path = project / relative
    path.parent.mkdir(parents=True)
    path.touch()
    source = acquire_local(project, workspace_parent=project.parent)
    try:
        assert (source.workspace / relative).is_file() and not source.skipped
    finally:
        source.cleanup()

    service = JobService(executor=FakeDocker("2.1"), index=FakeIndex())
    options = request(project)
    report = service.run(service.submit(options))
    with ZipFile(options.output / ARCHIVE) as archive:
        assert relative.as_posix() not in archive.namelist()
    assert report.exclusions == {"staged oracle directories": 1}
    assert "staged oracle directories (1)" in (options.output / "RUN.txt").read_text()


@pytest.mark.parametrize(
    "package",
    [
        "sample-token",
        "sample-password",
        "sample-secret",
        "sample-passwd",
        "my.token",
        "token",
        "password",
        "secret",
        "passwd",
    ],
)
def test_dependency_pins_and_ranges_are_preserved_in_source_zip(
    project: Path, package: str
) -> None:
    requirements = "\n".join(
        f"{package}{specifier}"
        for specifier in ("==1.0", ">=1.0", "<=2.0", "~=1.0", "!=1.9")
    )
    (project / MANIFEST).write_bytes(requirements.encode())
    assert redact(requirements) == requirements
    output = project.parent / ARCHIVE
    write_source_zip(project, output)
    with ZipFile(output) as archive:
        assert archive.read(MANIFEST) == requirements.encode()


@pytest.mark.parametrize(
    "requirements", ["sample-token==1.0\nsample-password>=1.0", DIRECT_URL]
)
def test_repair_keeps_dependencies_with_assignment_keywords(
    project: Path, requirements: str
) -> None:
    text = f"sample-widget==2.0\n{requirements}\n".encode()
    (project / MANIFEST).write_bytes(text)
    service = JobService(executor=FakeDocker("2.1"), index=FakeIndex())
    options = request(project)
    report = service.run(service.submit(options))
    assert report.outcome == "repaired"
    with ZipFile(options.output / ARCHIVE) as archive:
        assert archive.read(MANIFEST) == text.replace(b"2.0", b"2.1", 1)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le", "utf-16-be"])
def test_raw_engine_log_redacts_multiline_key_before_selecting_excerpt(
    project: Path,
    encoding: str,
) -> None:
    marker = "synthetic-private-material"
    diagnostic = (
        f"-----BEGIN PRIVATE KEY-----\nfirst-body-line\nsecond-body-line\n{marker}\n"
        "-----END PRIVATE KEY-----\n"
    )
    if encoding == "utf-8":
        failing = replace(FAILED, stderr=diagnostic.encode() + FAILED.stderr)
        docker = FakeDocker("2.1", baseline=failing)
    else:
        docker = FakeDocker(
            baseline=CommandResult(
                1, stdout=b"Build started\n", stderr=diagnostic.encode(encoding)
            )
        )
    options = request(project)
    service = JobService(executor=docker, index=FakeIndex())
    report = service.run(service.submit(options))
    assert "[redacted]" in report.attempts[0].logs
    assert marker not in report.attempts[0].logs
    expected = ["report.json", "logs.txt"]
    if encoding == "utf-8":
        assert report.outcome == "repaired"
        expected.append("report.html")
    for filename in expected:
        text = (options.output / filename).read_text(encoding="utf-8")
        assert marker not in text and "[redacted]" in text


def test_zip_sorts_complete_paths_by_utf8_bytes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "a").mkdir(parents=True)
    names = ["C.txt", "b.txt", "a-b.txt", "a/x.txt"]
    for name in names:
        (source / name).touch()
    output = tmp_path / ARCHIVE
    write_source_zip(source, output)
    with ZipFile(output) as archive:
        assert archive.namelist() == names[:1] + ["a-b.txt", "a/x.txt", "b.txt"]


@pytest.mark.parametrize(
    ("sizes", "visited"), [([2, 2, 2, 2, 2], ["0.txt", "1.txt"]), ([6, 1], [])]
)
def test_running_zip_limit_stops_before_reading_excess_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sizes: list[int],
    visited: list[str],
) -> None:
    from reproproof import job_output

    source = tmp_path / "source"
    source.mkdir()
    for index, size in enumerate(sizes):
        (source / f"{index}.txt").write_bytes(b"x" * size)
    files: list[str] = []
    read = job_output.read_regular_file

    def observe(path: Path, limit: int) -> bytes:
        files.append(path.name)
        return read(path, limit)

    monkeypatch.setattr(job_output, "read_regular_file", observe)
    output = tmp_path / ARCHIVE
    with pytest.raises(PackageError, match="size limit"):
        write_source_zip(source, output, limit=5)
    assert files == visited
    assert not output.exists() and not list(tmp_path.glob(".zip-*"))


def test_final_zip_size_includes_archive_overhead(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "small.txt").write_bytes(b"x")
    output = tmp_path / ARCHIVE
    with pytest.raises(PackageError, match="size limit"):
        write_source_zip(source, output, limit=5)
    assert not output.exists() and not list(tmp_path.glob(".zip-*"))


@pytest.mark.parametrize(
    "name", ["plain\u202etxt", "file.", "file ", "CON.txt", "LPT0", "C:file"]
)
def test_archive_name_validator_is_platform_independent(name: str) -> None:
    with pytest.raises(PackageError, match="unsafe"):
        validate_archive_name(name)


def test_zip_validates_trailing_dot_before_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    iterdir = Path.iterdir
    monkeypatch.setattr(
        Path, "iterdir", lambda p: iter([p / "invalid."]) if p == source else iterdir(p)
    )
    with pytest.raises(PackageError, match="unsafe"):
        write_source_zip(source, tmp_path / ARCHIVE)


def test_zip_rejects_unicode_equivalent_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    first = source / "caf\u00e9.txt"
    second = source / "cafe\u0301.txt"
    first.touch()
    iterdir, lstat = Path.iterdir, Path.lstat
    monkeypatch.setattr(
        Path, "iterdir", lambda p: iter([first, second]) if p == source else iterdir(p)
    )
    monkeypatch.setattr(
        Path, "lstat", lambda p: lstat(first) if p == second else lstat(p)
    )
    with pytest.raises(PackageError, match="duplicate portable names"):
        write_source_zip(source, tmp_path / ARCHIVE)


CREDENTIAL_TEXT = (
    [
        f"{scheme}://user:synthetic-password@host.invalid/path"
        for scheme in ("http", "https", "ssh", "git+https")
    ]
    + [f"{key} = synthetic-value" for key in ("password", "passwd", "secret", "token")]
    + [
        "token=synthetic-value",
        '"token": "synthetic-value"',
        "secret: synthetic-value",
        "Authorization: Basic c3ludGhldGljLXZhbHVl",
        "Authorization: Bearer synthetic-value",
        "-----BEGIN PRIVATE KEY-----\nsynthetic-material\n-----END PRIVATE KEY-----",
    ]
)


@pytest.mark.parametrize("text", CREDENTIAL_TEXT)
def test_zip_and_shared_redaction_detect_each_credential_shape(
    project: Path, text: str
) -> None:
    from reproproof.job_output import clean_text

    (project / "input.txt").write_text(text)
    with pytest.raises(PackageError, match=r"input\.txt") as failure:
        write_source_zip(project, project.parent / ARCHIVE)
    assert text not in str(failure.value)
    assert "synthetic" not in clean_text(text) and "[redacted]" in clean_text(text)


@pytest.mark.parametrize(
    "name",
    [
        "id_rsa",
        "id_ed25519",
        ".netrc",
        ".pypirc",
        ".npmrc",
        "credentials.json",
        "example.pem",
        "example.key",
        ".aws/credentials",
    ],
)
def test_sensitive_filename_refuses_packaging_without_reading_file(
    project: Path,
    name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reproproof import job_output

    file = project / name
    file.parent.mkdir(exist_ok=True)
    file.touch()
    read = job_output.read_regular_file

    def forbid_secret_read(path: Path, limit: int) -> bytes:
        assert path != file
        return read(path, limit)

    monkeypatch.setattr(job_output, "read_regular_file", forbid_secret_read)
    with pytest.raises(PackageError, match=re.escape(name)):
        write_source_zip(project, project.parent / ARCHIVE)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_zip_refuses_utf16_credential(project: Path, encoding: str) -> None:
    (project / "encoded.txt").write_bytes(
        ("Authorization: Basic " + "c3ludGhldGljLXZhbHVl").encode(encoding)
    )
    with pytest.raises(PackageError, match=r"encoded\.txt"):
        write_source_zip(project, project.parent / ARCHIVE)


def test_report_logs_and_html_redact_extended_credentials(project: Path) -> None:
    service = JobService(executor=FakeDocker("2.1"), index=FakeIndex())
    report = service.run(service.submit(request(project)))
    payload = "\n".join(CREDENTIAL_TEXT)
    report = report.model_copy(
        update={
            "reason": payload,
            "attempts": (replace(report.attempts[0], logs=payload),),
        }
    )
    output = project.parent / "redacted"
    publish_report(
        output,
        report,
        repaired=project,
        commit=lambda staged, out, _: rename_new(staged, out),
    )
    for name in ("report.json", "logs.txt", "report.html"):
        text = (output / name).read_text()
        assert (
            "synthetic" not in text
            and "c3ludGhldGlj" not in text
            and "[redacted]" in text
        )


ASSIGNMENT_FIXTURES = Path(__file__).parent / "fixtures/classifier"
ASSIGNMENT_LABELS = [
    (label["file"], label["assignment_value"])
    for label in json.loads((ASSIGNMENT_FIXTURES / "labels.json").read_bytes())
    if "assignment_value" in label
]


@pytest.mark.parametrize(
    ("fixture", "secret"), ASSIGNMENT_LABELS, ids=[row[0] for row in ASSIGNMENT_LABELS]
)
def test_assignment_redaction_across_report_surfaces_and_zip(
    project: Path, fixture: str, secret: str
) -> None:
    raw = (ASSIGNMENT_FIXTURES / fixture).read_bytes()
    log = raw.decode()
    pin = "sample-token==1.0"
    excerpt = classify(raw, "python").excerpt
    assert secret not in excerpt and "[redacted]" in excerpt and pin in excerpt
    _assert_published_log(project, log, pin, secret)
    (project / "diagnostic.txt").write_bytes(raw)
    with pytest.raises(PackageError, match=r"diagnostic\.txt") as error:
        write_source_zip(project, project.parent / ARCHIVE)
    assert secret not in str(error.value)


@pytest.mark.parametrize(
    "pin",
    [
        "sample-token==1.0",
        "sample-password==3.1",
        "sample-secret==2.0",
        "sample-passwd==1.1",
        "my.token>=1.0",
        "name-token~=2.0",
        "name-token!=1.0",
        "name-token<=3",
        "name-token===1.0",
        "token == x",
        DIRECT_URL,
    ],
)
def test_pin_survives_classifier_report_surfaces_and_zip(
    project: Path, pin: str
) -> None:
    log = f"ERROR: Read timed out. {pin}"
    excerpt = classify(log, "python").excerpt
    assert pin in excerpt and "[redacted]" not in excerpt
    _assert_published_log(project, log, pin)
    (project / MANIFEST).write_text(pin, encoding="utf-8")
    output = project.parent / ARCHIVE
    write_source_zip(project, output)
    with ZipFile(output) as archive:
        assert archive.read(MANIFEST).decode() == pin


def _assert_published_log(
    project: Path, log: str, pin: str, secret: str | None = None
) -> None:
    service = JobService(executor=FakeDocker("2.1"), index=FakeIndex())
    report = service.run(service.submit(request(project)))
    report = report.model_copy(
        update={
            "reason": log,
            "attempts": (replace(report.attempts[0], logs=log),),
        }
    )
    output = project.parent / "rendered"
    publish_report(
        output,
        report,
        repaired=project,
        commit=lambda staged, out, _: rename_new(staged, out),
    )
    for name in ("report.json", "logs.txt", "report.html"):
        text = unescape((output / name).read_text(encoding="utf-8"))
        assert pin in text
        if secret is None:
            assert "[redacted]" not in text
        else:
            assert secret not in text and "[redacted]" in text


def _matches_condition(value: Any, condition: dict[str, Any]) -> bool:
    if "const" in condition and value != condition["const"]:
        return False
    if "enum" in condition and value not in condition["enum"]:
        return False
    types: dict[str, type] = {"object": dict, "string": str, "null": type(None)}
    if "type" in condition and not isinstance(value, types[condition["type"]]):
        return False
    if not isinstance(value, dict):
        return True
    return all(key in value for key in condition.get("required", [])) and all(
        key not in value or _matches_condition(value[key], rule)
        for key, rule in condition.get("properties", {}).items()
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "limited-verified",
        "full-unverified",
        "no-repair-validation",
        "wrong-state",
        "compatible-archive",
        "unavailable-success",
        "install-only-oracle",
        "compatible-verified",
        "not-repaired-verified",
        "baseline-failed-verified",
        "unavailable-verified",
        "cancelled-verified",
        "internal-error-verified",
        "supplied-oracle-missing",
        "declared-tests-false",
        "declared-tests-null",
        "not-run-true",
        "missing-archive",
    ],
)
def test_report_model_and_schema_reject_contradictory_output(
    project: Path, mutation: str
) -> None:
    from pydantic import ValidationError

    service = JobService(executor=FakeDocker("2.1"), index=FakeIndex())
    document = service.run(service.submit(request(project))).model_dump(mode="json")
    if mutation == "limited-verified":
        document["result"]["verified"] = True
    elif mutation == "full-unverified":
        document |= {
            "validation": "supplied-oracle",
            "test_oracle_existed": True,
            "repair_validation": "full",
        }
    elif mutation == "no-repair-validation":
        document["repair_validation"] = None
    elif mutation == "wrong-state":
        document["state"] = "failure"
    elif mutation == "compatible-archive":
        document["outcome"] = "compatible"
    elif mutation == "unavailable-success":
        document["outcome"] = "unavailable"
        document["archive_sha256"] = None
    elif mutation == "install-only-oracle":
        document["test_oracle_existed"] = True
    elif mutation.endswith("-verified"):
        outcome = mutation.removesuffix("-verified").replace("-", "_")
        document["outcome"] = outcome
        document["archive_sha256"] = None
        # Only the flag may be wrong here.
        document["repair_validation"] = None
        document["result"]["verified"] = True
        document["state"] = {
            "compatible": "success",
            "not_repaired": "failure",
            "baseline_failed": "failure",
            "unavailable": "unavailable",
            "cancelled": "cancelled",
            "internal_error": "failure",
        }[outcome]
    elif mutation == "supplied-oracle-missing":
        document["validation"] = "supplied-oracle"
        document["test_oracle_existed"] = False
    elif mutation in ("declared-tests-false", "declared-tests-null", "not-run-true"):
        validation, _, flag = mutation.rpartition("-")
        document["validation"] = validation
        document["test_oracle_existed"] = json.loads(flag)
    else:
        del document["archive_sha256"]
    with pytest.raises(ValidationError):
        JobReport.model_validate_json(json.dumps(document))
    rules = json.loads((ROOT / "docs/reports/v2.schema.json").read_bytes())["allOf"]
    assert any(
        _matches_condition(document, rule["if"])
        and not _matches_condition(document, rule["then"])
        for rule in rules
    )


def test_sigint_handler_is_active_and_restored(project: Path) -> None:
    original = signal.getsignal(signal.SIGINT)
    docker = FakeDocker()

    def execute(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        handler = signal.getsignal(signal.SIGINT)
        assert handler != original and callable(handler)
        if argv[1] == "exec":
            if os.name == "nt":
                handler(signal.SIGINT, None)
            else:
                signal.raise_signal(signal.SIGINT)
        return docker(argv, timeout=timeout, output_limit=output_limit)

    service = JobService(executor=execute, index=FakeIndex())
    assert service.run(service.submit(request(project))).state == JobState.CANCELLED
    assert signal.getsignal(signal.SIGINT) == original


def test_cancel_racing_atomic_commit_is_not_published_as_success(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = JobService(executor=FakeDocker("2.1"), index=FakeIndex())
    options = request(project)
    job_id = service.submit(options)
    commit = service._commit

    def race(*args: Any) -> None:
        service.cancel(job_id)
        commit(*args)

    monkeypatch.setattr(service, "_commit", race)
    assert service.run(job_id).outcome == "cancelled"
    assert not (options.output / ARCHIVE).exists()


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_second_interrupt_settles_cancelled_job(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    interrupt: type[BaseException],
) -> None:
    def first(*args: object, **kwargs: object) -> CommandResult:
        raise KeyboardInterrupt

    def second(*args: object, **kwargs: object) -> None:
        raise interrupt

    monkeypatch.setattr("reproproof.jobs.publish_report", second)
    service = JobService(executor=first, index=FakeIndex())
    job_id = service.submit(request(project))
    with pytest.raises(interrupt):
        service.run(job_id)
    assert service.status(job_id) == JobState.CANCELLED
    assert service.submit(request(project, "second")) != job_id


def test_expired_packaging_deadline_publishes_report_only(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reproproof import job_output

    tick = 0.0
    archive = job_output.write_source_zip

    def expire(*args: Any, **kwargs: Any) -> str:
        nonlocal tick
        tick = 600.0
        return archive(*args, **kwargs)

    monkeypatch.setattr(job_output, "write_source_zip", expire)
    service = JobService(
        executor=FakeDocker("2.1"), index=FakeIndex(), clock=lambda: tick
    )
    options = request(project)
    report = service.run(service.submit(options))
    assert report.outcome == "unavailable"
    assert "deadline expired" in report.reason
    assert not (options.output / ARCHIVE).exists()
