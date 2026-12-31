"""Tests for upper limits and saved index data. No test uses Docker or the network.

The logs `real-*.log` in fixtures/pip_limits are real output of pip 25.0.1. All other
data here is made up.
"""

import hashlib
import json
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from test_ai_agent import GIVE_UP, turn
from test_ai_command import CASE, Setup, fix
from test_ai_failover import ALL_KEYS, ORDER, World, http, question
from test_repair import IMAGE, MANIFEST, TARGET, FakeDocker, release
from test_search_loop import repair, retry
from typer.testing import CliRunner, Result

from reproproof import cli, jobs
from reproproof.ai_failover import (
    SHORTEST_TIMEOUT,
    AiJob,
    Ending,
    Mode,
    Status,
    providers_for,
)
from reproproof.ai_provider import Reply
from reproproof.classifier import classify
from reproproof.contracts import JobState
from reproproof.environment import CommandResult
from reproproof.execution import LIMITS_PATH, WORKDIR, project_container
from reproproof.fixed_versions import (
    FixedVersions,
    FixedVersionsError,
    SavedIndex,
    limit_in_conflict,
    load_fixed_versions,
)
from reproproof.job_output import FixedVersionsReport, JobReport
from reproproof.jobs import JobInputError, JobRequest, JobService
from reproproof.python_index import IndexErrorResponse, JobIndex, Release
from reproproof.search_loop import SearchLimits, index_unreachable, read_log
from reproproof.search_structures import Termination

LOGS = Path(__file__).parent / "fixtures" / "pip_limits"
LIMITS = b"# " + b"ab" * 32 + b"\npackaging<=26.4\npytest<=9.2.0\n"
CASE_ID = CASE.parent.name
STRATEGIES = ("rule", "ai", "hybrid")


@pytest.fixture(autouse=True)
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_at_terminal", lambda: True)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def index_json(package: str, versions: Sequence[str]) -> bytes:
    files = [
        {
            "filename": f"{package.replace('-', '_')}-{version}-py3-none-any.whl",
            "hashes": {},
            "url": "https://example.invalid/file",
        }
        for version in versions
    ]
    document = {"meta": {"api-version": "1.0"}, "name": package, "files": files}
    return json.dumps(document).encode()


class Folder:
    """The private folder and the hash file of the repository for one case."""

    def __init__(self, tmp_path: Path, package: str = "psutil") -> None:
        self.path = tmp_path / "fixed"
        self.limits = self.path / "limits" / f"{CASE_ID}.txt"
        self.index = self.path / "index" / f"{package}.json"
        for file in (self.limits, self.index):
            file.parent.mkdir(parents=True)
        self.limits.write_bytes(LIMITS)
        self.index.write_bytes(index_json(package, ("5.9.7", "5.9.8", "6.0.0")))
        self.hashes = tmp_path / "fixed-versions.json"
        self.entry: dict[str, Any] = {
            "limits_sha256": digest(LIMITS),
            "index_sha256": {package: digest(self.index.read_bytes())},
        }
        self.save()

    def save(self) -> None:
        self.hashes.write_text(json.dumps({"cases": {CASE_ID: self.entry}}), "utf-8")


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Folder:
    made = Folder(tmp_path)
    monkeypatch.setattr(jobs, "FIXED_HASHES", made.hashes)
    return made


class Watch:
    """Note the limits that each project container can read when it starts."""

    def __init__(self, docker: FakeDocker) -> None:
        self.docker = docker
        self.limits: list[bytes | None] = []
        self.files: list[Path] = []

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        mounts = [argv[at + 1] for at, arg in enumerate(argv) if arg == "--mount"]
        if argv[1] == "run" and mounts:
            found = None
            if len(mounts) == 2:
                assert f"PIP_CONSTRAINT={LIMITS_PATH}" in argv
                assert mounts[1].endswith(f",target={LIMITS_PATH},readonly")
                path = Path(
                    mounts[1].removeprefix("type=bind,source=").split(",target=")[0]
                )
                project = Path(
                    mounts[0].removeprefix("type=bind,source=").split(",target=")[0]
                )
                assert not path.is_relative_to(project)
                # Also in the container, where the project could change it.
                assert not PurePosixPath(LIMITS_PATH).is_relative_to(WORKDIR)
                found = path.read_bytes()
                self.files.append(path)
            else:
                assert not any("PIP_CONSTRAINT" in arg for arg in argv)
            self.limits.append(found)
        if argv[1] == "exec":
            # Nothing may replace the limits for one step.
            assert not any("PIP_CONSTRAINT" in arg for arg in argv)
        return self.docker(argv, timeout=timeout, output_limit=output_limit)


def watched(setup: Setup) -> Watch:
    watch = Watch(setup.docker)
    setup.service = JobService(executor=watch, index=setup.index, start_ai=setup.start)
    return watch


def start(setup: Setup, strategy: str, *options: str) -> Result:
    """Run the command. The rules accept no key file."""
    keys = () if strategy == "rule" else ("--key-file", str(setup.key_file))
    command = ["repair", "--case", str(CASE), "--strategy", strategy, *keys]
    command += ["--output-dir", str(setup.output), *options]
    return CliRunner().invoke(cli.app, command, input="y\n", obj=setup.service)


# Limits and index data in a job


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_every_strategy_gets_the_same_limits_and_index_data(
    tmp_path: Path, folder: Folder, strategy: str
) -> None:
    setup = Setup(tmp_path, {"gemini": [turn(fix("6.0.0"))]})
    watch = watched(setup)
    done = start(setup, strategy, "--fixed-versions", str(folder.path))
    assert done.exit_code == 0, done.output
    report = setup.report
    assert report.result is not None and report.result.verified
    # The first install, the tries, the second check, and the oracle in two of them.
    assert setup.docker.installs[0] == "5.9.7"
    assert setup.docker.installs[-2:] == ["6.0.0", "6.0.0"]
    assert len(setup.docker.oracle_runs) == 2
    assert watch.limits == [LIMITS] * len(setup.docker.installs)
    assert not any(path.exists() for path in watch.files)
    assert setup.index.calls == []
    assert report.fixed_versions is not None
    assert report.fixed_versions.model_dump(mode="json") == {
        "limits_sha256": digest(LIMITS),
        "index_sha256": {"psutil": digest(folder.index.read_bytes())},
        "missing_index_data": [],
        "limit_conflicts": 0,
        "limit_conflict_runs": [],
    }
    # The report has hashes, and the AI gets nothing about the limits.
    for text in (setup.files, setup.sent, done.output):
        assert "pytest<=9.2.0" not in text and "ab" * 32 not in text


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_without_the_folder_nothing_changes(tmp_path: Path, strategy: str) -> None:
    setup = Setup(tmp_path, {"gemini": [turn(fix("6.0.0"))]})
    watch = watched(setup)
    assert start(setup, strategy).exit_code == 0
    assert set(watch.limits) == {None}
    assert setup.index.calls and setup.report.fixed_versions is None


def test_the_container_arguments_differ_only_by_the_limits(tmp_path: Path) -> None:
    from reproproof.acquisition import acquire_local

    project = tmp_path / "source"
    project.mkdir()
    (project / MANIFEST).write_bytes(b"sample-widget==2.0\n")
    parent = tmp_path / "copies"
    parent.mkdir()
    copy = acquire_local(project, workspace_parent=parent)
    calls = []
    for limits in (None, LIMITS):
        docker = FakeDocker()
        with project_container(
            docker, IMAGE, TARGET, copy, timeout=30, lifetime=60, limits=limits
        ):
            pass
        (call,) = [list(argv) for argv, *_ in docker.calls if argv[1] == "run"]
        call[call.index("--name") + 1] = "name"
        calls.append(call)
    plain, limited = calls
    at = limited.index("--mount", limited.index("--mount") + 1)
    assert limited[at + 2 : at + 4] == ["--env", f"PIP_CONSTRAINT={LIMITS_PATH}"]
    assert limited[:at] + limited[at + 4 :] == plain


# Changed or missing files


def change(path: Path) -> None:
    path.write_bytes(path.read_bytes() + b"\n")


def other_index(folder: Folder) -> None:
    """Valid data with the right hash, but of another package."""
    data = index_json("another-package", ("1.0",))
    folder.index.write_bytes(data)
    folder.entry["index_sha256"]["psutil"] = digest(data)
    folder.save()


def no_index_named(folder: Folder) -> None:
    folder.entry["index_sha256"] = {}
    folder.save()


def unsafe_name(folder: Folder) -> None:
    folder.entry["index_sha256"] = {"../psutil": digest(folder.index.read_bytes())}
    folder.save()


DEFECTS = {
    "limits missing": lambda f: f.limits.unlink(),
    "limits changed": lambda f: change(f.limits),
    "index missing": lambda f: f.index.unlink(),
    "index changed": lambda f: change(f.index),
    "index of another package": other_index,
    "no index named": no_index_named,
    "unsafe name": unsafe_name,
    "hashes missing": lambda f: f.hashes.unlink(),
    "hashes unreadable": lambda f: f.hashes.write_bytes(b"{"),
    "hashes of another kind": lambda f: f.hashes.write_bytes(b"[]"),
    "case not named": lambda f: f.hashes.write_bytes(b'{"cases": {}}'),
    "limits not named": lambda f: (f.entry.pop("limits_sha256"), f.save()),
}


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("defect", DEFECTS)
def test_a_changed_or_missing_file_stops_the_job_before_a_container(
    tmp_path: Path, folder: Folder, defect: str, strategy: str
) -> None:
    DEFECTS[defect](folder)
    setup = Setup(tmp_path, {"gemini": [turn(fix("6.0.0"))]})
    done = start(setup, strategy, "--fixed-versions", str(folder.path))
    assert done.exit_code == 2 and done.output.startswith("The "), done.output
    assert setup.docker.calls == [] and setup.index.calls == []
    assert setup.world.order == [] and not (setup.output / "report.json").exists()


def test_the_files_are_read_only_once(
    tmp_path: Path, folder: Folder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change after the check cannot reach a container or a search any more."""
    real = jobs.load_fixed_versions

    def load(*arguments: Any) -> FixedVersions:
        found = real(*arguments)
        folder.limits.write_bytes(b"psutil<=1\n")
        folder.index.unlink()
        return found

    monkeypatch.setattr(jobs, "load_fixed_versions", load)
    setup = Setup(tmp_path, {})
    watch = watched(setup)
    done = start(setup, "rule", "--fixed-versions", str(folder.path))
    assert done.exit_code == 0, done.output
    assert set(watch.limits) == {LIMITS}


def test_only_a_case_can_use_the_folder(tmp_path: Path, folder: Folder) -> None:
    project = tmp_path / "source"
    project.mkdir()
    (project / MANIFEST).write_bytes(b"sample-widget==2.0\n")
    docker = FakeDocker("2.1")
    request = JobRequest(
        tmp_path / "output",
        project=project,
        target="linux/arm64",
        image=IMAGE,
        fixed_versions=folder.path,
    )
    with pytest.raises(JobInputError, match="only for --case"):
        JobService(executor=docker).submit(request)
    assert docker.calls == []


def test_analyse_checks_the_files_too(tmp_path: Path, folder: Folder) -> None:
    request = JobRequest(
        tmp_path / "output", case=CASE, mode="analyse", fixed_versions=folder.path
    )
    docker = FakeDocker()
    JobService(executor=docker).submit(request)
    change(folder.limits)
    with pytest.raises(JobInputError, match="expected hash"):
        JobService(executor=docker).submit(request)
    assert docker.calls == []


@pytest.mark.parametrize("name", ["../psutil", "/psutil", "Psutil", ""])
def test_an_odd_name_is_refused_before_a_file_is_read(
    folder: Folder, name: str
) -> None:
    folder.entry["index_sha256"] = {name: "a" * 64}
    folder.save()
    with pytest.raises(FixedVersionsError, match="are not usable"):
        load_fixed_versions(folder.path, CASE_ID, folder.hashes)


def test_the_reason_names_no_path_and_no_content(folder: Folder) -> None:
    change(folder.limits)
    with pytest.raises(FixedVersionsError) as error:
        load_fixed_versions(folder.path, CASE_ID, folder.hashes)
    assert str(error.value) == "The upper limits do not have the expected hash"
    assert "packaging" not in repr(load_error := error.value), load_error


# Missing index data


def fixed(**releases: Sequence[str]) -> FixedVersions:
    """Limits, and saved data of only the given packages."""
    index = SavedIndex(
        {
            name.replace("_", "-"): tuple(release(version) for version in versions)
            for name, versions in releases.items()
        }
    )
    return FixedVersions(LIMITS, digest(LIMITS), index, {"sample-widget": "a" * 64})


def test_a_missing_package_is_noted_once_and_never_asked_elsewhere() -> None:
    index = SavedIndex({"sample-widget": (release("2.1"),)})
    shared = JobIndex(index)
    for _ in range(3):
        with pytest.raises(IndexErrorResponse) as error:
            shared.ask("other-kit", lambda: 60)
        assert not error.value.temporary
    with pytest.raises(IndexErrorResponse):
        index.releases("Other_Kit")
    assert index.missing == ["other-kit"]
    assert index.releases("Sample.Widget") == (release("2.1"),)


OTHER_FAILS = CommandResult(
    1,
    stderr=(
        b"ERROR: Could not find a version that satisfies the requirement "
        b"other-kit==1.0 (from versions: 1.1)\n"
        b"ERROR: No matching distribution found for other-kit==1.0"
    ),
)
TWO_LINES = b"sample-widget==2.0\nother-kit==1.0\n"


class NoLiveIndex:
    def releases(self, package: str, *, timeout: float = 15) -> tuple[Release, ...]:
        pytest.fail("The live index was asked")


def partly_missing(
    tmp_path: Path, passing: str | None, **options: Any
) -> tuple[Any, FixedVersions, FakeDocker]:
    """The first try fails because of a package without saved data."""
    inputs = fixed(sample_widget=("2.1", "2.2", "2.3", "2.4"))
    oracle = options.pop("oracle", [CommandResult(0)] * 2)
    docker = FakeDocker(
        passing, candidate_results={"2.1": OTHER_FAILS}, oracle_results=oracle
    )
    report, _ = repair(
        tmp_path, docker, TWO_LINES, fixed=inputs, index=NoLiveIndex(), **options
    )
    assert inputs.record()["missing_index_data"] == ["other-kit"]
    return report, inputs, docker


def test_a_repair_counts_although_index_data_is_missing(tmp_path: Path) -> None:
    report, _, docker = partly_missing(tmp_path, "2.3")
    assert report.outcome == "repaired" and report.result.verified
    assert report.search.result.status is Termination.VERIFIED
    # The waiting candidates went on.
    assert docker.installs == ["2.0", "2.1", "2.2", "2.3", "2.3"]


def test_a_rejection_by_the_oracle_keeps_its_status(tmp_path: Path) -> None:
    report, _, _ = partly_missing(tmp_path, "2.2", oracle=[CommandResult(1)] * 2)
    assert report.outcome == "not_repaired"
    assert report.search.result.status is Termination.REJECTED_BY_ORACLE


def test_nothing_repaired_is_unavailable(tmp_path: Path) -> None:
    report, _, _ = partly_missing(tmp_path, None)
    assert report.outcome == "unavailable"
    assert "The package index failed for a follow-up edit" in report.reason


def test_a_reached_limit_is_unavailable_and_still_named(tmp_path: Path) -> None:
    limits = SearchLimits(runs=2)
    report, _, docker = partly_missing(tmp_path, None, search=limits)
    assert docker.installs == ["2.0", "2.1", "2.2"]
    assert report.outcome == "unavailable"
    assert "Candidates were left out by a limit. The package index also failed" in (
        report.reason
    )
    assert "Runs used: 2 of 2 normal" in report.reason


class NoMissing:
    def releases(self, package: str, *, timeout: float = 15) -> tuple[Release, ...]:
        return tuple(release(version) for version in ("2.1", "2.2", "2.3", "2.4"))


def test_one_clean_run_is_no_repair_when_index_data_is_missing(tmp_path: Path) -> None:
    """2.2 and 2.3 fail their second checks, so none is left for 2.4."""
    inputs = fixed(sample_widget=("2.1", "2.2", "2.3", "2.4"))

    class Unstable(FakeDocker):
        def __call__(self, argv: Sequence[str], **options: Any) -> CommandResult:
            result = super().__call__(argv, **options)
            if argv[1] == "exec" and "pip" in argv:
                pin = self.installs[-1]
                if pin in ("2.2", "2.3", "2.4") and self.installs.count(pin) == 1:
                    self.installed.add(argv[2])
                    return CommandResult(0)
            return result

    for data, outcome in ((inputs, "unavailable"), (None, "not_repaired")):
        docker = Unstable(
            None,
            candidate_results={"2.1": OTHER_FAILS} if data else {},
            oracle_results=[CommandResult(0)] * 3,
        )
        report, _ = repair(
            tmp_path / outcome, docker, TWO_LINES, fixed=data, index=NoMissing()
        )
        assert report.outcome == outcome and "passed once" in report.reason.lower()
        assert report.search is not None and report.search.passed_once is not None
    assert inputs.index.missing == ["other-kit"]


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_job_without_any_index_data_is_unavailable_for_every_strategy(
    tmp_path: Path, folder: Folder, strategy: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jobs, "load_fixed_versions", lambda *_: fixed())
    setup = Setup(tmp_path, {"gemini": [turn(fix("6.0.0")), GIVE_UP]})
    done = start(setup, strategy, "--fixed-versions", str(folder.path))
    assert done.exit_code != 0
    report = setup.report
    assert report.outcome == "unavailable" and setup.index.calls == []
    assert report.fixed_versions is not None
    assert report.fixed_versions.missing_index_data == ("psutil",)


def test_the_single_pass_method_never_asks_the_live_index(tmp_path: Path) -> None:
    inputs = fixed()
    docker = FakeDocker("2.1")
    report, _ = repair(tmp_path, docker, fixed=inputs, index=NoLiveIndex(), search=None)
    assert report.outcome == "unavailable" and docker.installs == ["2.0"]
    assert inputs.index.missing == ["sample-widget"]


@pytest.mark.parametrize("during", [True, False])
def test_a_cancelled_job_stays_cancelled_and_shows_the_missing_data(
    tmp_path: Path, folder: Folder, monkeypatch: pytest.MonkeyPatch, during: bool
) -> None:
    """Cancelled during the search, or directly after its last step."""

    class Stopping(SavedIndex):
        def releases(self, package: str, *, timeout: float = 15) -> tuple[Release, ...]:
            service.cancel(job)
            if during:
                self.missing.append(package)
                return (release("6.0.0"),)
            return super().releases(package, timeout=timeout)

    inputs = replace(fixed(), index=Stopping({}))
    monkeypatch.setattr(jobs, "load_fixed_versions", lambda *_: inputs)
    docker = Setup(tmp_path, {}).docker
    service = JobService(executor=docker, index=NoLiveIndex())
    output = tmp_path / "output"
    job = service.submit(JobRequest(output, case=CASE, fixed_versions=folder.path))
    report = service.run(job)
    assert report.outcome == "cancelled" and service.status(job) == JobState.CANCELLED
    saved = JobReport.model_validate_json((output / "report.json").read_bytes())
    assert saved.fixed_versions is not None
    assert saved.fixed_versions.missing_index_data == ("psutil",)


# Conflicts with a limit

# Recorded install: whether the rule applies, and what is blamed without and with it.
RECORDED: dict[str, tuple[bool, tuple[str, ...], tuple[str, ...]]] = {
    "build-tool-with-limit": (False, (), ()),
    "limit-blocks-dependency": (True, (), ()),
    "limit-blocks-two-lines": (True, (), ()),
    "limit-on-project-line": (True, ("tabulate",), ()),
    "limit-two-steps-below": (True, ("httpx",), ()),
    "missing-dependency-no-limits": (False, ("docopt",), ("docopt",)),
    "missing-dependency-with-limit": (True, (), ()),
    "missing-pin-with-limits": (False, ("requests",), ("requests",)),
    "real-conflict-no-limits": (False, (), ()),
    "real-conflict-other-limit": (False, (), ()),
    "real-conflict-with-limit": (True, (), ()),
    "working-with-limits": (False, (), ()),
}


def recorded(name: str) -> tuple[bytes, bytes]:
    output, errors = (
        (LOGS / f"real-{name}.{stream}.log").read_bytes()
        for stream in ("stdout", "stderr")
    )
    return output, errors


def blamed(output: bytes, errors: bytes, limited: bool) -> tuple[str, ...]:
    log = output + b"\n" + errors
    evidence = read_log(classify(log, "python"), log, limited=limited)
    if limited:
        assert evidence.failure.precision == "unknown"
        assert not evidence.failure.fully_named
    return tuple(item.package for item in evidence.failure.requirements)


def test_every_recorded_install_is_used() -> None:
    names = {path.name.split(".")[0].removeprefix("real-") for path in LOGS.iterdir()}
    assert names == set(RECORDED)


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
@pytest.mark.parametrize("name", RECORDED)
def test_the_rule_on_every_recorded_install(name: str, ending: bytes) -> None:
    applies, before, after = RECORDED[name]
    output, errors = (
        part.replace(b"\r\n", b"\n").replace(b"\n", ending) for part in recorded(name)
    )
    assert limit_in_conflict(output, errors) is applies
    assert blamed(output, errors, False) == before
    assert blamed(output, errors, applies) == after


@pytest.mark.parametrize("missing", ["all", "start", "end"])
def test_a_conflict_without_all_causes_names_no_package(missing: str) -> None:
    """Shortened copies of a real conflict that no limit had a part in."""
    output, errors = recorded("real-conflict-other-limit")
    assert not limit_in_conflict(output, errors)
    start = output.index(b"The conflict is caused by:")
    end = output.index(b"To fix this you could try to:")
    output = {
        "all": output[:start],
        "start": output[start + 40 :],
        "end": output[:end],
    }[missing]
    assert limit_in_conflict(output, errors)


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("name", ["limit-on-project-line", "limit-two-steps-below"])
def test_a_conflict_with_a_limit_never_blames_a_line_of_the_project(
    tmp_path: Path, name: str, active: bool
) -> None:
    output, errors = recorded(name)
    package = RECORDED[name][1][0]
    conflict = CommandResult(1, output, errors)
    docker = FakeDocker(
        "2.3",
        candidate_results={"2.1": conflict},
        oracle_results=[CommandResult(0)] * 2,
    )
    manifest = f"sample-widget==2.0\n{package}==0.27.0\n".encode()
    versions = ("2.1", "2.2", "2.3", "2.4")
    inputs = fixed(sample_widget=versions, **{package: ("0.28.0",)})
    asked = NoMissing()
    report, _ = repair(
        tmp_path,
        docker,
        manifest,
        **({"fixed": inputs} if active else {"index": asked}),
    )
    assert report.search is not None and report.search.runs[0].log is not None
    first = report.search.runs[0].log.failure
    names = [item.package for item in first.requirements]
    assert report.outcome == "repaired"
    if not active:
        # Only pip's own text decides, so normal use is as before.
        assert names == [package]
        return
    assert names == []
    # The try failed, and the waiting candidates went on. No line was changed.
    assert docker.installs == ["2.0", "2.1", "2.2", "2.3", "2.3"]
    assert inputs.limit_conflicts == [report.search.runs[0].label]
    assert report.search.runs[0].label in {item.label for item in report.attempts}


def test_the_report_counts_the_runs_with_a_limit_in_a_conflict(
    tmp_path: Path, folder: Folder
) -> None:
    output, errors = recorded("limit-on-project-line")
    setup = Setup(tmp_path, {}, baseline=CommandResult(1, output, errors))
    start(setup, "rule", "--fixed-versions", str(folder.path))
    report = setup.report
    assert report.outcome == "not_repaired" and setup.docker.installs == ["5.9.7"]
    assert report.fixed_versions is not None
    assert report.fixed_versions.limit_conflicts == 1
    assert report.fixed_versions.limit_conflict_runs == (report.attempts[0].label,)


def outage(name: str, cut: bool = False) -> CommandResult:
    """A real conflict after pip gave up on `name` (the retry lines are made up)."""
    output, errors = recorded("missing-dependency-with-limit")
    if cut:
        output = output[: output.index(b"The conflict is caused by:")]
    return CommandResult(1, output, retry(1, name) + retry(0, name) + errors)


@pytest.mark.parametrize("cut", [False, True])
def test_a_lost_index_is_unavailable_also_for_a_package_with_a_limit(
    tmp_path: Path, cut: bool
) -> None:
    """pip reports it as a conflict with the limit, not as a missing version."""
    inputs = fixed(sample_widget=("2.1", "2.2"))
    lost = outage("docopt", cut)
    report, _ = repair(
        tmp_path / "first", FakeDocker("2.1", baseline=lost), fixed=inputs
    )
    assert report.outcome == "unavailable"
    assert "The package index was unreachable" in report.reason
    assert inputs.limit_conflicts == []
    # The only good version was not really tested, so it is no failed try.
    docker = FakeDocker(None, candidate_results={"2.1": lost, "2.2": lost})
    report, _ = repair(tmp_path / "try", docker, fixed=inputs)
    assert report.outcome == "unavailable" and inputs.limit_conflicts == []


def test_the_direct_single_pass_method_notices_a_lost_index(tmp_path: Path) -> None:
    docker = FakeDocker("2.1", baseline=outage("docopt"))
    report, _ = repair(tmp_path / "with", docker, fixed=fixed(), search=None)
    assert report.outcome == "unavailable"
    # Without the option this method reads no log, as before.
    none = b"ERROR: Could not find a version that satisfies the requirement docopt "
    none += b"(from versions: none)\nERROR: No matching distribution found for docopt"
    lost = CommandResult(1, stderr=retry(0, "docopt") + none)
    docker = FakeDocker("2.1", baseline=lost)
    report, _ = repair(tmp_path / "without", docker, search=None)
    assert report.attempts[0].state == JobState.FAILURE


def test_a_retry_of_another_package_leaves_the_conflict_as_it_is() -> None:
    result = outage("num2words")
    assert not index_unreachable(result.stderr, result.stdout, limited=True)
    lost = outage("docopt")
    assert index_unreachable(lost.stderr, lost.stdout, limited=True)
    # pip writes a certificate error to standard output.
    output, errors = recorded("missing-dependency-with-limit")
    certificate = (
        b"Could not fetch URL https://a.invalid/simple/docopt/: There was a problem "
        b"confirming the ssl certificate: made up - skipping\n"
    )
    assert index_unreachable(errors, certificate + output, limited=True)
    # Without limits only pip's own message about missing versions counts, as before.
    assert not index_unreachable(lost.stderr, lost.stdout)


@pytest.mark.parametrize("line", [b"ERROR: Cannot install", b"ERROR: Resolution"])
def test_one_of_the_two_lines_about_a_conflict_is_enough(line: bytes) -> None:
    output, errors = recorded("limit-on-project-line")
    left = b"\n".join(part for part in errors.splitlines() if line not in part)
    assert left != errors and limit_in_conflict(output, left)


def test_no_case_can_leave_out_the_limits() -> None:
    """pip ignores its environment with `--isolated`, and an oracle could change it."""
    for root in (jobs.CASE_ROOT, jobs.CASE_ROOT.parent / "harder-cases"):
        for path in root.glob("py-*/**/*"):
            if path.is_file():
                data = path.read_bytes()
                assert b"--isolated" not in data and b"PIP_" not in data, path


# The report


def test_older_reports_of_version_2_stay_readable(
    tmp_path: Path, folder: Folder
) -> None:
    setup = Setup(tmp_path, {"gemini": [turn(fix("6.0.0"))]})
    assert setup.run("--fixed-versions", str(folder.path)).exit_code == 0
    document = json.loads((setup.output / "report.json").read_bytes())
    assert document["report_version"] == "2"
    del document["fixed_versions"]
    del document["ai"]["pause_seconds"], document["ai"]["request_seconds"]
    old = JobReport.model_validate_json(json.dumps(document))
    assert old.fixed_versions is None and old.ai is not None
    assert old.ai.pause_seconds is None and old.ai.request_seconds is None


def test_the_number_of_limit_conflicts_must_match_the_runs() -> None:
    record = fixed().record()
    FixedVersionsReport.model_validate(record)
    with pytest.raises(ValueError, match="does not match the runs"):
        FixedVersionsReport.model_validate(record | {"limit_conflicts": 1})


# Waiting for a provider


def test_a_cancellation_does_not_hide_a_demand_for_payment() -> None:
    """The clock raises in the same moment, but the next job must know the demand."""
    world = World(gemini=[http("gemini", 402)])
    cancelled = []
    world.meanwhile = lambda: cancelled.append(True)

    def now() -> float:
        if cancelled:
            raise jobs.JobCancelled
        return world.time

    providers = providers_for(ALL_KEYS, ORDER, world.sender)
    job = AiJob(providers, world.breaker, mode=Mode.SWITCHING, seconds=600, now=now)
    ending = None
    # Outside of `suppress`, a cancellation would end the whole test run.
    with suppress(jobs.JobCancelled):
        ending = job.ask(question())
    assert cancelled and world.breaker.payment() == "gemini"
    assert ending == Ending(Status.STOPPED, "payment_required")


def test_our_own_checks_before_a_request_are_no_request_time() -> None:
    world = World()

    def slow(answer: Any) -> Callable[[], float]:
        def guard() -> Any:
            world.time += 3
            return answer

        return guard

    job = world.job()
    job.ask(replace(question(), guard=slow(None)))
    assert world.order == [] and job.record()["request_seconds"] == 0.0
    # Held back by the job itself, because our checks used up its time.
    job = world.job(seconds=SHORTEST_TIMEOUT + 2)
    assert job.ask(replace(question(), guard=slow(60))) == Ending(Status.BUDGET, "time")
    assert world.order == [] and job.record()["request_seconds"] == 0.0
    world.takes = 2.0
    job = world.job()
    assert isinstance(job.ask(replace(question(), guard=slow(60))), Reply)
    assert job.record()["request_seconds"] == 2.0


def test_pauses_and_requests_are_measured_separately() -> None:
    world = World(gemini=[http("gemini", 429, "3"), http("gemini", 429, "3")])
    world.takes = 2.0
    job = world.job("gemini", "groq")
    started = world.time
    job.ask(question())
    record = job.record()
    # Two requests to the first service and one to the second.
    assert (record["pause_seconds"], record["request_seconds"]) == (3.0, 6.0)
    # Both are part of the time of the job.
    assert world.time - started == 9.0


def test_the_real_length_of_a_pause_counts_not_the_planned_one() -> None:
    world = World(gemini=[http("gemini", 429, "3")])

    def slow(seconds: float) -> None:
        world.time += seconds + 4

    job = world.job(sleep=slow)
    job.ask(question())
    assert job.record()["pause_seconds"] == 7.0


def test_a_stopped_wait_and_a_stopped_request_are_counted() -> None:
    world = World(gemini=[http("gemini", 429, "9")])

    def stop(seconds: float) -> None:
        world.time += 5
        raise KeyboardInterrupt

    job = world.job(sleep=stop)
    with pytest.raises(KeyboardInterrupt):
        job.ask(question())
    assert job.record()["pause_seconds"] == 5.0
    world = World(gemini=[KeyboardInterrupt()])
    world.takes = 4.0
    job = world.job()
    with pytest.raises(KeyboardInterrupt):
        job.ask(question())
    assert job.record()["request_seconds"] == 4.0


def test_the_report_of_an_ai_job_has_both_times(tmp_path: Path) -> None:
    setup = Setup(tmp_path, {"gemini": [turn(fix("6.0.0"))]})
    assert setup.run().exit_code == 0
    report = setup.report
    assert report.ai is not None
    assert report.ai.pause_seconds == 0.0
    assert report.ai.request_seconds is not None and report.ai.request_seconds >= 0
