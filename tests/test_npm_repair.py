"""npm repairs from the job service to the published files, with a made-up Docker."""

import hashlib
import json
import shutil
import zipfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_npm_run import ANSWER, entry, probe

from reproproof import job_output, jobs, npm_repair
from reproproof.acquisition import acquire_local
from reproproof.environment import CommandResult
from reproproof.job_output import LIMITED_NOTE, JobReport, PackageError
from reproproof.job_report_v1 import read_report
from reproproof.jobs import JobInputError, JobRequest, JobService
from reproproof.node_runtime import INSTALL_CHECK
from reproproof.npm_candidate import (
    NotRepairable,
    change_manifest,
    files_for_npm,
    find_request,
    finish_lockfile,
    new_gaps,
)
from reproproof.npm_registry import (
    NpmPackage,
    NpmRelease,
    RegistryUnavailable,
    RegistryUnclear,
)
from reproproof.npm_repair import repair_npm_project
from reproproof.npm_search import (
    NpmContext,
    Suggestion,
    nearest_first,
    npm_target,
)
from reproproof.repair import MAX_FILE_DIFF, SuppliedValidation, _file_diff
from reproproof.targets import NODE_DIGESTS, resolve_node_target
from scripts import run_npm_repair_live

NAME, OTHER, NATIVE = "sample-widget", "sample-other", "@sample/widget"
ROOT = Path(__file__).parents[1]
MANIFEST = f"""{{
    "name": "made-up",
    "version": "1.0.0",
    "dependencies": {{ "{NAME}": "1.0.0", "{OTHER}": "^1.0.0" }}
}}
"""
BAD = (
    "npm error code EBADPLATFORM\n"
    f"npm error notsup Unsupported platform for {NAME}@1.0.0: wanted\n"
).encode()
NO_VERSION = (
    "npm error code ETARGET\n"
    f"npm error notarget No matching version found for {NAME}@1.0.0.\n"
).encode()
NO_NETWORK = b"npm error code EAI_AGAIN\nnpm error request failed\n"
CONFLICT = b"npm error code ERESOLVE\nnpm error could not resolve\n"
COUNTS = {"networkCount": 0, "unclearCount": 0, "missingCount": 0, "lostCount": 0}
Answer = tuple[int, bytes]
GOOD: Answer = (0, b"")


def make_project(
    folder: Path, *, locked: bool = True, manifest: str = MANIFEST, test: bool = False
) -> Path:
    folder.mkdir(parents=True)
    if test:
        manifest = manifest.replace(
            '"dependencies"', '"scripts": {"test": "node t.js"},\n    "dependencies"'
        )
    (folder / "package.json").write_bytes(manifest.encode())
    (folder / "app.js").write_bytes(b"require('sample-widget')\n")
    if locked:
        data = json.loads(manifest)
        root = {key: data[key] for key in ("name", "version", "dependencies")}
        packages = {
            "": root,
            f"node_modules/{OTHER}": entry(OTHER, "1.1.0"),
            f"node_modules/{NAME}": entry(NAME, "1.0.0", cpu=["x64"]),
        }
        lock = {"name": "made-up", "lockfileVersion": 3, "packages": packages}
        (folder / "package-lock.json").write_bytes(
            (json.dumps(lock, indent=4) + "\n").encode()
        )
    return folder


class NpmDocker:
    """Answers by the version that stands in the package.json of the mounted copy."""

    def __init__(
        self,
        installs: dict[str, Answer | list[Answer]] | None = None,
        *,
        locks: dict[str, Answer] | None = None,
        oracle: dict[str, int | list[int]] | None = None,
        test: int = 0,
        check: dict[str, object] | None = None,
        other_moves: bool = False,
        # What the new version asks for, and which of it npm lists.
        optional: dict[str, str] | None = None,
        listed: tuple[NpmPackage, ...] = (),
        before: Callable[[str], CommandResult | None] = lambda step: None,
    ) -> None:
        self.installs = {"1.0.0": (1, BAD), **(installs or {})}
        self.locks, self.oracles = locks or {}, oracle or {}
        self.test, self.check = test, {**COUNTS, **(check or {})}
        self.other_moves, self.before = other_moves, before
        self.optional, self.listed = optional, listed
        self.removal = 0
        self.folders: dict[str, Path] = {}
        self.events: list[str] = []
        # The bytes of both files at every install.
        self.seen: list[tuple[str, str]] = []
        self.calls: list[tuple[str, ...]] = []

    @staticmethod
    def _next(value: Any) -> Any:
        return value.pop(0) if isinstance(value, list) else value

    def proven(self, argv: Sequence[str], code: int, stderr: bytes) -> CommandResult:
        line = f"\n{argv[7]} yes {code}\n".encode()
        return CommandResult(code, b"", stderr + line)

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        self.calls.append(tuple(argv))
        kind = argv[1]
        if kind == "version":
            return CommandResult(0, b"linux/arm64")
        if kind == "image":
            return CommandResult(0, b"null")
        if kind == "rm":
            self.folders.pop(argv[-1], None)
            if self.removal:
                return CommandResult(self.removal, b"", b"error")
            return CommandResult(0, argv[-1].encode())
        if kind == "run":
            if "--mount" not in argv:
                return CommandResult(0, json.dumps(ANSWER).encode())
            mount = argv[argv.index("--mount") + 1]
            folder = mount.removeprefix("type=bind,source=").removesuffix(
                ",target=/work"
            )
            self.folders[argv[argv.index("--name") + 1]] = Path(folder)
            return CommandResult(0)
        assert kind == "exec", argv
        folder_path = self.folders[argv[2]]
        manifest = (folder_path / "package.json").read_text(encoding="utf-8")
        data = json.loads(manifest)
        version = data["dependencies"][NAME].lstrip("^~")
        lock_path = folder_path / "package-lock.json"
        if INSTALL_CHECK in argv:
            if (stopped := self.before(f"check {version}")) is not None:
                return stopped
            return CommandResult(0, json.dumps(self.check).encode())
        if "--package-lock-only" in argv:
            step = "lock"
        elif "npm" in argv:
            step = {"ci": "install"}.get(
                argv[argv.index("npm") + 1], argv[argv.index("npm") + 1]
            )
        else:
            step = "oracle"
        self.events.append(f"{step} {version}")
        if (stopped := self.before(f"{step} {version}")) is not None:
            return stopped
        if step == "lock":
            code, text = self.locks.get(version, GOOD)
            if code == 0:
                self.write_lock(lock_path, data, version)
            return self.proven(argv, code, text)
        if step == "install":
            lock = lock_path.read_text(encoding="utf-8") if lock_path.exists() else ""
            self.seen.append((manifest, lock))
            return self.proven(argv, *self._next(self.installs.get(version, GOOD)))
        if step == "test":
            return self.proven(argv, self.test, b"")
        return self.proven(argv, self._next(self.oracles.get(version, 0)), b"")

    def write_lock(self, path: Path, data: dict[str, Any], version: str) -> None:
        lock = json.loads(path.read_text(encoding="utf-8"))
        packages = lock["packages"]
        # Like npm: a direct dependency moves as far as its range allows.
        other = data["dependencies"][OTHER]
        moves = other.startswith("^") or self.other_moves
        packages[f"node_modules/{OTHER}"] = entry(OTHER, "1.9.0" if moves else other)
        more = {"optionalDependencies": self.optional} if self.optional else {}
        packages[f"node_modules/{NAME}"] = entry(NAME, version, **more)
        for package in self.listed:
            packages[f"node_modules/{package.name}"] = entry(
                package.name, package.releases[0].version, optional=True
            )
        packages[""]["dependencies"] = data["dependencies"]
        path.write_text(json.dumps(lock, indent=2), encoding="utf-8")


class Registry:
    def __init__(self, *packages: NpmPackage, error: Exception | None = None) -> None:
        self.packages = {item.name: item for item in packages}
        self.error = error
        self.calls: list[str] = []

    def package(self, name: str, *, timeout: float) -> NpmPackage | None:
        self.calls.append(name)
        if self.error is not None:
            raise self.error
        return self.packages.get(name)


def widget(*versions: str | NpmRelease, latest: str | None = None) -> NpmPackage:
    first = NpmRelease("1.0.0", cpu=("x64",))
    return NpmPackage(
        NAME,
        (first, *(NpmRelease(v) if isinstance(v, str) else v for v in versions)),
        latest,
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    return make_project(tmp_path / "project")


def run(
    source: Path, docker: NpmDocker, registry: Registry, **more: Any
) -> tuple[JobReport, Path]:
    output = source.parent / "out"
    options: dict[str, Any] = {"target": "linux/arm64", **more}
    clock = {"clock": options.pop("clock")} if "clock" in options else {}
    service = JobService(executor=docker, registry=registry, **clock)
    report = service.run(service.submit(JobRequest(output, source, **options)))
    assert not docker.folders, "every container is removed"
    assert read_report((output / "report.json").read_bytes()) == report
    return report, output


def with_oracle(
    source: Path, docker: NpmDocker, registry: Registry, **more: Any
) -> Any:
    target, image = resolve_node_target("linux/arm64")
    oracle = SuppliedValidation((("node", "{oracle}/o.js"),), 0, (("o.js", b"1"),))
    edits = tuple(
        name
        for name in ("package.json", "package-lock.json")
        if (source / name).exists()
    )
    return repair_npm_project(
        source,
        target,
        image,
        edits,
        source.parent / "repair",
        executor=docker,
        registry=registry,
        **{"supplied_validation": oracle, "asleep": lambda: 0.0, **more},
    )


def test_a_verified_repair(project: Path) -> None:
    before = {path.name: path.read_bytes() for path in project.iterdir()}
    docker = NpmDocker()
    found = with_oracle(project, docker, Registry(widget("1.0.1", "2.0.0")))
    assert found.outcome == "repaired" and found.result.verified, found.reason
    assert docker.events == [
        *("install 1.0.0", "lock 1.0.1"),
        *("install 1.0.1", "oracle 1.0.1", "install 1.0.1", "oracle 1.0.1"),
    ]
    # Both clean runs got exactly the published bytes.
    assert docker.seen[1] == docker.seen[2]
    published = project.parent / "repair" / "project"
    files = tuple(
        (published / name).read_bytes().decode()
        for name in ("package.json", "package-lock.json")
    )
    assert files == docker.seen[1]
    assert files[0] == MANIFEST.replace(f'"{NAME}": "1.0.0"', f'"{NAME}": "1.0.1"')
    lock = json.loads(files[1])
    assert lock["packages"][""]["dependencies"] == {NAME: "1.0.1", OTHER: "^1.0.0"}
    assert lock["packages"][f"node_modules/{OTHER}"]["version"] == "1.1.0"
    diff = found.result.execution.diff
    assert "+++ b/package.json" in diff and "+++ b/package-lock.json" in diff
    assert found.method == "search" and found.npm_search["status"] == "verified"
    assert found.npm["change"] == {"package": NAME, "before": "1.0.0", "after": "1.0.1"}
    assert {path.name: path.read_bytes() for path in project.iterdir()} == before


@pytest.mark.parametrize("test", [True, False])
def test_without_an_oracle_a_repair_is_limited(tmp_path: Path, test: bool) -> None:
    source = make_project(tmp_path / "project", test=test)
    report, output = run(source, NpmDocker(), Registry(widget("1.0.1")))
    assert (report.outcome, report.repair_validation) == ("repaired", "limited")
    assert report.result is not None and not report.result.verified
    assert report.reason.startswith(LIMITED_NOTE)
    assert report.search is not None and report.search.status == "limited_validation"
    assert report.npm is not None
    assert report.npm.test == ("passed" if test else "not declared")
    assert report.npm.changed_files == ("package.json", "package-lock.json")
    text = (output / "RUN.txt").read_text()
    assert LIMITED_NOTE in text and "Verified" not in text
    assert "npm ci --ignore-scripts" in text and "pip" not in text
    with zipfile.ZipFile(output / "repaired-source.zip") as archive:
        name = next(n for n in archive.namelist() if n.endswith("package.json"))
        assert b'"sample-widget": "1.0.1"' in archive.read(name)


def test_the_first_rejection_of_the_oracle_ends_the_search(project: Path) -> None:
    docker = NpmDocker(oracle={"1.0.1": 1})
    found = with_oracle(project, docker, Registry(widget("1.0.1", "1.0.2")))
    assert found.outcome == "not_repaired" and not found.result.verified
    assert found.npm_search["status"] == "rejected_by_oracle"
    assert docker.events[-1] == "oracle 1.0.1"
    assert not (project.parent / "repair").exists()
    assert found.npm["unavailable"] is None


def test_a_rejection_in_the_second_run_publishes_nothing(project: Path) -> None:
    docker = NpmDocker(oracle={"1.0.1": [0, 1]})
    found = with_oracle(project, docker, Registry(widget("1.0.1", "1.0.2")))
    assert found.outcome == "not_repaired" and not found.result.verified
    assert found.npm_search["status"] == "rejected_by_oracle"
    assert found.npm_search["passed_once"] is None
    assert not (project.parent / "repair").exists()


def test_an_unstable_candidate_is_dropped(project: Path) -> None:
    docker = NpmDocker({"1.0.1": [GOOD, (1, CONFLICT)]})
    found = with_oracle(project, docker, Registry(widget("1.0.1", "1.0.2")))
    assert found.outcome == "repaired"
    assert found.npm["change"]["after"] == "1.0.2"
    assert found.npm_search["unstable"] == [[f"{NAME}@1.0.1"]]


def test_a_refused_lockfile_is_a_failed_try(project: Path) -> None:
    docker = NpmDocker(locks={"1.0.1": (1, CONFLICT)})
    found = with_oracle(project, docker, Registry(widget("1.0.1", "1.0.2")))
    assert found.outcome == "repaired" and found.npm["change"]["after"] == "1.0.2"
    runs = [(run["label"], run["status"]) for run in found.npm_search["runs"]]
    assert runs == [
        ("search-1", "failed"),
        ("search-2", "passed"),
        ("search-2-check", "passed"),
    ]
    # npm left the old lockfile behind. It was never installed.
    assert "install 1.0.1" not in docker.events


def test_a_moved_direct_dependency_is_a_failed_try(project: Path) -> None:
    docker = NpmDocker(other_moves=True)
    found = with_oracle(project, docker, Registry(widget("1.0.1")))
    assert found.outcome == "not_repaired"
    assert f"direct dependency {OTHER}" in found.attempts[-1].logs
    assert docker.events == ["install 1.0.0", "lock 1.0.1"]


def lost_docker(step: str) -> Callable[[str], CommandResult | None]:
    lost = CommandResult(1, b"", b"error during connect: no pipe")
    return lambda found: lost if found == step else None


@pytest.mark.parametrize("step", ["lock 1.0.1", "install 1.0.1"])
@pytest.mark.parametrize("cause", ["network", "docker"])
def test_an_outage_in_a_try_ends_the_job(project: Path, step: str, cause: str) -> None:
    if cause == "docker":
        docker = NpmDocker(before=lost_docker(step))
    elif step.startswith("lock"):
        docker = NpmDocker(locks={"1.0.1": (1, NO_NETWORK)})
    else:
        docker = NpmDocker({"1.0.1": (1, NO_NETWORK)})
    found = with_oracle(project, docker, Registry(widget("1.0.1", "1.0.2")))
    assert found.outcome == "unavailable"
    assert found.npm["unavailable"] == {"kind": "outage", "cause": cause}
    assert docker.events[-1] == step


@pytest.mark.parametrize(
    ("docker", "kind", "cause"),
    [
        (NpmDocker({"1.0.0": (1, NO_NETWORK)}), "outage", "network"),
        (NpmDocker(before=lost_docker("install 1.0.0")), "outage", "docker"),
        (NpmDocker({"1.0.0": (137, b"Killed")}), "result", "too-large"),
        (NpmDocker({"1.0.0": (1, b"npm error code ENOSPC\n")}), "result", "too-large"),
        (
            NpmDocker({"1.0.0": GOOD}, check={"missing": ["x"], "missingCount": 1}),
            "result",
            "no-lockfile",
        ),
        (
            NpmDocker({"1.0.0": GOOD}, check={"network": ["x"], "networkCount": 1}),
            "outage",
            "network",
        ),
        (
            NpmDocker(before=lambda _: CommandResult(None, interruption="timeout")),
            "result",
            "time",
        ),
    ],
)
def test_the_report_says_why_there_is_no_result(
    project: Path, docker: NpmDocker, kind: str, cause: str
) -> None:
    report, output = run(project, docker, Registry(widget("1.0.1")))
    assert report.outcome == "unavailable" and report.npm is not None
    assert report.npm.unavailable is not None
    assert (report.npm.unavailable.kind, report.npm.unavailable.cause) == (kind, cause)
    assert not (output / "repaired-source.zip").exists()


def test_sleep_is_an_outage_but_used_up_time_is_not(project: Path) -> None:
    for slept, kind in ((0.0, "result"), (30.0, "outage")):
        clocks: Iterator[float] = iter([0.0, *[slept] * 9])
        docker = NpmDocker(before=lambda _: CommandResult(None, interruption="timeout"))
        found = with_oracle(
            project, docker, Registry(), asleep=lambda c=clocks: next(c)
        )
        assert found.npm["unavailable"]["kind"] == kind


def test_sleep_during_a_try_is_an_outage(project: Path) -> None:
    slept = [0.0]

    def sleep(step: str) -> CommandResult | None:
        if step != "install 1.0.1":
            return None
        slept[0] = 30.0
        return CommandResult(None, interruption="timeout")

    docker = NpmDocker(before=sleep)
    registry = Registry(widget("1.0.1", "1.0.2"))
    found = with_oracle(project, docker, registry, asleep=lambda: slept[0])
    assert found.npm["unavailable"] == {"kind": "outage", "cause": "sleep"}
    assert docker.events[-1] == "install 1.0.1"


def test_sleep_between_two_tries_is_an_outage(project: Path) -> None:
    now = [0.0]

    def sleep(step: str) -> CommandResult | None:
        if step == "install 1.0.1":
            # The install ends in time, but then the job has no time for another try.
            now[0] = 560.0
        return None

    docker = NpmDocker({"1.0.1": (1, CONFLICT)}, before=sleep)
    registry = Registry(widget("1.0.1", "1.0.2"))
    for slept, outcome in ((560.0, "unavailable"), (0.0, "not_repaired")):
        now[0] = 0.0
        found = with_oracle(
            project,
            docker,
            registry,
            clock=lambda: now[0],
            asleep=lambda slept=slept: min(slept, now[0]),
        )
        assert found.npm_search["status"] == "timeout"
        assert found.outcome == outcome
    assert found.npm["unavailable"] is None


def test_a_new_lockfile_with_a_key_shape_is_a_failed_try(project: Path) -> None:
    class Named(NpmDocker):
        def write_lock(self, path: Path, data: dict[str, Any], version: str) -> None:
            super().write_lock(path, data, version)
            lock = json.loads(path.read_text(encoding="utf-8"))
            packages = lock["packages"]
            packages["node_modules/csrf-token"] = entry("csrf-token", "1.0.0")
            needs = {"dependencies": {"csrf-token": "1.0.0"}}
            packages[f"node_modules/{NAME}"].update(needs)
            path.write_text(json.dumps(lock), encoding="utf-8")

    docker = Named()
    found = with_oracle(project, docker, Registry(widget("1.0.1")))
    assert found.outcome == "not_repaired"
    assert "looks like a key" in found.attempts[-1].logs
    assert docker.events == ["install 1.0.0", "lock 1.0.1"]


def test_the_target_in_the_words_of_npm() -> None:
    target, _ = resolve_node_target("linux/ppc64le")
    _, profile = probe("linux/ppc64le", machine="ppc64le", arch="ppc64")
    found = npm_target(target, profile)
    assert (found.os, found.cpu, found.libc) == ("linux", "ppc64", "glibc")
    assert found.node is not None and found.node.numbers == (26, 15, 0)


def test_a_try_without_a_result_is_not_a_failed_version(project: Path) -> None:
    killed = (137, b"Killed")
    docker = NpmDocker({"1.0.1": killed, "1.0.2": killed})
    found = with_oracle(project, docker, Registry(widget("1.0.1", "1.0.2")))
    assert found.outcome == "unavailable"
    assert found.npm["unavailable"] == {"kind": "result", "cause": "too-large"}
    docker = NpmDocker({"1.0.1": killed})
    found = with_oracle(project, docker, Registry(widget("1.0.1", "1.0.2")))
    assert found.outcome == "repaired" and found.npm["change"]["after"] == "1.0.2"


def test_a_lost_registry_is_an_outage_and_a_missing_package_is_not(
    project: Path,
) -> None:
    lost = Registry(error=RegistryUnavailable("no answer"))
    found = with_oracle(project, NpmDocker(), lost)
    assert found.outcome == "unavailable"
    assert found.npm["unavailable"] == {"kind": "outage", "cause": "network"}
    found = with_oracle(project, NpmDocker(), Registry())
    assert found.outcome == "not_repaired" and "no such package" in found.reason


def test_a_registry_that_is_lost_during_the_search(project: Path) -> None:
    release = NpmRelease("1.0.1", optional=((f"{NATIVE}-linux", "1.0.1"),))

    class Half(Registry):
        def package(self, name: str, *, timeout: float) -> NpmPackage | None:
            if name != NAME:
                raise RegistryUnavailable("no answer")
            return super().package(name, timeout=timeout)

    docker = NpmDocker()
    found = with_oracle(project, docker, Half(widget(release)))
    assert found.npm["unavailable"] == {"kind": "outage", "cause": "network"}
    assert docker.events == ["install 1.0.0"]


def native(cpu: str, *, system: str = "linux", libc: str = "glibc") -> NpmPackage:
    release = NpmRelease("1.0.1", os=(system,), cpu=(cpu,), libc=(libc,))
    return NpmPackage(f"{NATIVE}-{system}-{cpu}-{libc}", (release,))


def parts(*packages: NpmPackage) -> NpmRelease:
    return NpmRelease("1.0.1", optional=tuple((p.name, "^1.0.0") for p in packages))


@pytest.mark.parametrize(
    ("packages", "tried"),
    [
        ((native("x64"),), False),
        ((native("x64"), native("arm64")), True),
        # Made for this CPU, but for another C library.
        ((native("x64"), native("arm64", libc="musl")), False),
        # Nothing for this system at all: the package works without a native part.
        ((native("x64", system="darwin"),), True),
        ((), True),
    ],
)
def test_versions_without_a_native_part_are_skipped(
    project: Path, packages: tuple[NpmPackage, ...], tried: bool
) -> None:
    registry = Registry(widget(parts(*packages)), *packages)
    found = with_oracle(project, NpmDocker(), registry)
    assert (found.outcome == "repaired") is tried
    reasons = {item["version"]: item["reason"] for item in found.npm["skipped"]}
    assert ("1.0.1" in reasons) is not tried
    if not tried:
        assert "none for arm64" in reasons["1.0.1"]


PART = NpmPackage("sample-part", (NpmRelease("1.0.1"),))


def test_an_optional_package_that_npm_lost_is_an_outage(project: Path) -> None:
    """npm ends with 0 and writes a lockfile without it, and its log may be silent."""
    docker = NpmDocker(optional={PART.name: "^1.0.0"})
    found = with_oracle(project, docker, Registry(widget("1.0.1", "1.0.2"), PART))
    assert found.outcome == "unavailable"
    assert found.npm["unavailable"] == {"kind": "outage", "cause": "network"}
    assert f"npm left {PART.name} out" in found.attempts[-1].logs
    assert docker.events == ["install 1.0.0", "lock 1.0.1"]


@pytest.mark.parametrize("version", ["1.0.1", "0.9.0"])
def test_a_listed_optional_package_must_fit(project: Path, version: str) -> None:
    listed = NpmPackage(PART.name, (NpmRelease(version),))
    docker = NpmDocker(optional={PART.name: "^1.0.0"}, listed=(listed,))
    found = with_oracle(project, docker, Registry(widget("1.0.1"), PART))
    assert found.outcome == ("repaired" if version == "1.0.1" else "unavailable")


def test_an_optional_package_that_does_not_exist_is_no_outage(project: Path) -> None:
    other = NpmPackage(PART.name, (NpmRelease("3.0.0"),))
    for registry in (Registry(widget("1.0.1")), Registry(widget("1.0.1"), other)):
        docker = NpmDocker(optional={PART.name: "^1.0.0"})
        found = with_oracle(project, docker, registry)
        assert found.outcome == "repaired"
        shutil.rmtree(project.parent / "repair")


def test_a_lost_package_that_was_asked_for_by_a_tag_is_an_outage(project: Path) -> None:
    part = replace(PART, tags=frozenset({"latest", "next"}))
    docker = NpmDocker(optional={PART.name: "next"})
    found = with_oracle(project, docker, Registry(widget("1.0.1"), part))
    assert found.npm["unavailable"] == {"kind": "outage", "cause": "network"}


def test_a_registry_that_is_lost_after_npm_ran_keeps_the_try(project: Path) -> None:
    class Half(Registry):
        def package(self, name: str, *, timeout: float) -> NpmPackage | None:
            if name == PART.name:
                raise RegistryUnavailable("no answer")
            return super().package(name, timeout=timeout)

    docker = NpmDocker(optional={PART.name: "^1.0.0"})
    found = with_oracle(project, docker, Half(widget("1.0.1")))
    assert found.npm["unavailable"] == {"kind": "outage", "cause": "network"}
    assert [item.label for item in found.attempts] == ["baseline", "search-1"]
    runs = [(run["label"], run["status"]) for run in found.npm_search["runs"]]
    assert runs == [("search-1", "unavailable")]


def test_a_missing_optional_package_that_cannot_be_compared(project: Path) -> None:
    docker = NpmDocker(optional={PART.name: "latest"})
    found = with_oracle(project, docker, Registry(widget("1.0.1"), PART))
    assert found.outcome == "not_repaired"
    assert "unknown reason" in found.attempts[-1].logs


def test_old_gaps_and_inner_places_are_no_new_gaps() -> None:
    asks = {"optionalDependencies": {"b": "^1.0.0"}}

    def lock(**packages: object) -> str:
        names = {key.replace("__", "/node_modules/"): v for key, v in packages.items()}
        return json.dumps(
            {"packages": {"": {}, **{f"node_modules/{k}": v for k, v in names.items()}}}
        )

    alone = lock(a={"version": "1.0.0", **asks})
    inner = lock(a={"version": "1.0.0", **asks}, a__b={"version": "1.0.0"})
    above = lock(
        x={"version": "1.0.0"},
        x__a={"version": "1.0.0", **asks},
        b={"version": "1.1.0"},
    )
    assert new_gaps(alone, alone, NAME) == set()
    assert new_gaps(inner, lock(), NAME) == new_gaps(above, lock(), NAME) == set()
    assert new_gaps(alone, inner, NAME) == {("b", "^1.0.0")}
    # npm loads the chosen package again, so its old gap explains nothing.
    assert new_gaps(alone, alone, "a") == {("b", "^1.0.0")}
    early = {"version": "2.0.0-beta.1"}
    for text, found in (("*", set()), ("", set()), ("^2.0.0", {("b", "^2.0.0")})):
        a = {"version": "1.0.0", "optionalDependencies": {"b": text}}
        assert new_gaps(lock(a=a, b=early), lock(), NAME) == found


def test_a_name_that_cannot_be_asked_about_keeps_the_version(project: Path) -> None:
    class Odd(Registry):
        def package(self, name: str, *, timeout: float) -> NpmPackage | None:
            if name == "_odd":
                raise RegistryUnclear("not asked")
            return super().package(name, timeout=timeout)

    release = NpmRelease("1.0.1", optional=(("_odd", "1.0.0"),))
    found = with_oracle(project, NpmDocker(), Odd(widget(release)))
    assert found.outcome == "repaired"


def test_an_unconfirmed_removal_is_in_the_log(project: Path) -> None:
    docker = NpmDocker()

    def fail(step: str) -> CommandResult | None:
        docker.removal = 1 if step == "lock 1.0.1" else 0
        return None

    docker.before = fail
    found = with_oracle(project, docker, Registry(widget("1.0.1")))
    assert "cleanup was not confirmed" in found.attempts[1].logs


def test_a_container_that_may_remain_is_named_in_the_reason(project: Path) -> None:
    docker = NpmDocker()

    def fail(step: str) -> CommandResult | None:
        # The last container of the job.
        docker.removal = docker.events.count("oracle 1.0.1") == 2
        return None

    docker.before = fail
    found = with_oracle(project, docker, Registry(widget("1.0.1")))
    assert found.outcome == "repaired" and found.result.verified
    assert "did not confirm that every container was removed" in found.reason
    docker, project = NpmDocker(), make_project(project.parent / "second" / "p")
    found = with_oracle(project, docker, Registry(widget("1.0.1")))
    assert "did not confirm" not in found.reason


def test_a_refused_lockfile_says_that_no_test_was_declared(project: Path) -> None:
    docker = NpmDocker(locks={"1.0.1": (1, CONFLICT)})
    found = with_oracle(project, docker, Registry(widget("1.0.1")))
    assert found.npm["test"] == "not declared"


def test_half_a_character_is_refused_with_a_message(project: Path) -> None:
    path = project / "package.json"
    text = MANIFEST.replace('"made-up"', '"made-up", "description": "\\ud83d"')
    path.write_text(text, encoding="utf-8")
    found = with_oracle(project, NpmDocker(), Registry(widget("1.0.1")))
    assert (
        found.outcome == "not_repaired"
        and "half a character" in found.attempts[-1].logs
    )


def test_a_locked_version_that_cannot_be_read(project: Path) -> None:
    path = project / "package-lock.json"
    lock = json.loads(path.read_bytes())
    lock["packages"][f"node_modules/{NAME}"] = entry(NAME, "1.0." + "1" * 17)
    path.write_text(json.dumps(lock), encoding="utf-8")
    found = with_oracle(project, NpmDocker(), Registry(widget("1.0.1")))
    assert found.outcome == "not_repaired" and "cannot be read" in found.reason


def test_at_most_two_second_checks(project: Path) -> None:
    flaky: dict[str, Any] = {f"1.0.{n}": [GOOD, (1, CONFLICT)] for n in (1, 2, 3)}
    docker = NpmDocker(flaky)
    found = with_oracle(project, docker, Registry(widget(*flaky)))
    assert found.outcome == "not_repaired"
    assert found.npm_search["status"] == "passed_once"
    assert docker.events.count("install 1.0.3") == 1


def test_a_second_check_without_a_result_is_not_unstable(project: Path) -> None:
    docker = NpmDocker({"1.0.1": [GOOD, (137, b"Killed")]})
    found = with_oracle(project, docker, Registry(widget("1.0.1", "1.0.2")))
    assert found.outcome == "not_repaired"
    assert found.npm_search["status"] == "passed_once"
    assert docker.events[-1] == "install 1.0.1"


@pytest.mark.parametrize(
    ("result", "kind", "cause"),
    [
        (CommandResult(75, b"INFRASTRUCTURE_ERROR\n"), "outage", "network"),
        (CommandResult(None, interruption="timeout"), "result", "time"),
    ],
)
def test_an_oracle_without_a_result(
    project: Path, result: CommandResult, kind: str, cause: str
) -> None:
    def stop(step: str) -> CommandResult | None:
        if not step.startswith("oracle"):
            return None
        token = docker.calls[-1][7]
        line = f"\n{token} yes {result.exit_code}\n".encode()
        return replace(result, stderr=line) if result.exit_code else result

    docker = NpmDocker({"1.0.0": GOOD}, before=stop)
    found = with_oracle(project, docker, Registry())
    assert found.npm["unavailable"] == {"kind": kind, "cause": cause}


@pytest.mark.parametrize(
    ("result", "cause"),
    [
        (CommandResult(None, interruption="timeout"), "time"),
        (CommandResult(None, interruption="interrupted"), "docker"),
    ],
)
def test_an_install_check_without_a_result(
    project: Path, result: CommandResult, cause: str
) -> None:
    docker = NpmDocker(
        {"1.0.0": GOOD}, before=lambda step: result if step == "check 1.0.0" else None
    )
    found = with_oracle(project, docker, Registry())
    assert found.npm["unavailable"]["cause"] == cause


def test_a_probe_without_docker_is_an_outage(project: Path) -> None:
    class Lost(NpmDocker):
        def __call__(self, argv: Sequence[str], **more: Any) -> CommandResult:
            return CommandResult(1, b"", b"error during connect: no pipe")

    found = with_oracle(project, Lost(), Registry())
    assert found.npm["unavailable"] == {"kind": "outage", "cause": "docker"}


@pytest.mark.parametrize(
    ("command", "answer", "kind", "cause"),
    [
        ("image", CommandResult(0, b'{"/data": {}}'), "result", "other"),
        ("image", CommandResult(1, b"", b"No such image: x"), "result", "other"),
        ("image", CommandResult(1, b"", b"error during connect"), "outage", "docker"),
        ("run", CommandResult(0, b"{}"), "result", "other"),
        ("run", CommandResult(1, b"", b"error during connect: x"), "outage", "docker"),
        ("run", CommandResult(125, b"", b"made-up"), "outage", "docker"),
        ("run", CommandResult(125, b"", b"No such image: x"), "result", "other"),
        ("run", CommandResult(125, b"", b"Unable to find image x"), "result", "other"),
        (
            "run",
            CommandResult(
                125,
                b"",
                b"docker: image with reference x was found but does not provide the "
                b"specified platform (linux/arm64)",
            ),
            *("result", "other"),
        ),
        (
            "run",
            CommandResult(
                125,
                b"",
                b"docker: image with reference x was found but its platform "
                b"(linux/amd64) does not match the specified platform (linux/arm64)",
            ),
            *("result", "other"),
        ),
        ("run", CommandResult(None, interruption="timeout"), "outage", "docker"),
        ("run", CommandResult(1, b"", b"exec format error"), "result", "other"),
        # The probe itself was fine.
        ("version", CommandResult(1, b"", b"error during connect"), "outage", "docker"),
    ],
)
def test_only_a_docker_that_does_not_answer_the_probe_is_an_outage(
    project: Path, command: str, answer: CommandResult, kind: str, cause: str
) -> None:
    class Probe(NpmDocker):
        def __call__(self, argv: Sequence[str], **more: Any) -> CommandResult:
            return answer if argv[1] == command else super().__call__(argv, **more)

    found = with_oracle(project, Probe(), Registry())
    assert found.npm["unavailable"] == {"kind": kind, "cause": cause}


LOST = CommandResult(1, b"", b"error during connect: x")
LATE = CommandResult(None, interruption="timeout")


@pytest.mark.parametrize("command", ["image", "run"])
@pytest.mark.parametrize(
    ("answer", "kind", "cause"),
    [(LOST, "outage", "docker"), (LATE, "result", "time")],
)
def test_a_docker_lost_in_the_last_second_of_the_probe_is_an_outage(
    project: Path, command: str, answer: CommandResult, kind: str, cause: str
) -> None:
    now = [0.0]

    class Probe(NpmDocker):
        def __call__(self, argv: Sequence[str], **more: Any) -> CommandResult:
            if argv[1] != command:
                return super().__call__(argv, **more)
            now[0] = 10_000.0
            return answer

    report, _ = run(project, Probe(), Registry(), clock=lambda: now[0])
    assert report.npm is not None and report.npm.unavailable is not None
    found = report.npm.unavailable
    assert (found.kind, found.cause) == (kind, cause)


def outage_of(found: Any) -> object:
    """Used-up time is a result, with or without an entry of its own."""
    entry = found.npm["unavailable"]
    return entry if entry and entry["kind"] == "outage" else None


@pytest.mark.parametrize("step", ["lock", "install", "check", "test", "oracle"])
@pytest.mark.parametrize(
    ("answer", "outage"),
    [(LOST, {"kind": "outage", "cause": "docker"}), (LATE, None)],
)
def test_a_docker_lost_in_the_last_second_of_a_try_is_an_outage(
    tmp_path: Path, step: str, answer: CommandResult, outage: object
) -> None:
    now = [0.0]

    def stop(event: str) -> CommandResult | None:
        if event != f"{step} 1.0.1":
            return None
        now[0] = 10_000.0
        return answer

    found = with_oracle(
        *(
            make_project(tmp_path / "p", test=True),
            NpmDocker(before=stop),
            Registry(widget("1.0.1")),
        ),
        clock=lambda: now[0],
    )
    assert now[0] and outage_of(found) == outage


@pytest.mark.parametrize("name", [NAME, PART.name])
@pytest.mark.parametrize(
    ("late", "outage"),
    [(False, {"kind": "outage", "cause": "network"}), (True, None)],
)
def test_a_registry_lost_in_the_last_second_is_an_outage(
    project: Path, name: str, late: bool, outage: object
) -> None:
    now = [0.0]

    class Half(Registry):
        def package(self, asked: str, *, timeout: float) -> NpmPackage | None:
            if asked != name:
                return super().package(asked, timeout=timeout)
            now[0] = 10_000.0
            raise RegistryUnavailable("no answer", temporary=True, late=late)

    found = with_oracle(
        project,
        NpmDocker(optional={PART.name: "^1.0.0"}),
        Half(widget("1.0.1")),
        clock=lambda: now[0],
    )
    assert now[0] and outage_of(found) == outage


@pytest.mark.parametrize("late", [True, False])
def test_a_registry_lost_in_the_last_second_of_the_search(
    project: Path, late: bool
) -> None:
    now = [0.0]

    class Half(Registry):
        def package(self, asked: str, *, timeout: float) -> NpmPackage | None:
            if asked == NAME:
                return super().package(asked, timeout=timeout)
            now[0] = 10_000.0
            raise RegistryUnavailable("no answer", temporary=True, late=late)

    release = NpmRelease("1.0.1", optional=((NATIVE, "1.0.1"),))
    registry = Half(NpmPackage(NAME, (NpmRelease("1.0.0"), release)))
    found = with_oracle(project, NpmDocker(), registry, clock=lambda: now[0])
    kind, cause = ("result", "time") if late else ("outage", "network")
    assert found.npm["unavailable"] == {"kind": kind, "cause": cause}


@pytest.mark.parametrize("name", [NAME, PART.name, NATIVE])
def test_a_slow_registry_with_time_left_is_an_outage(project: Path, name: str) -> None:
    class Slow(Registry):
        def package(self, asked: str, *, timeout: float) -> NpmPackage | None:
            if asked != name:
                return super().package(asked, timeout=timeout)
            raise RegistryUnavailable("no answer", temporary=True, late=True)

    native_part = ((NATIVE, "1.0.1"),) if name == NATIVE else ()
    release = NpmRelease("1.0.1", optional=native_part)
    found = with_oracle(
        project,
        NpmDocker(optional={PART.name: "^1.0.0"}),
        Slow(NpmPackage(NAME, (NpmRelease("1.0.0"), release))),
        clock=lambda: 0.0,
    )
    assert found.npm["unavailable"] == {"kind": "outage", "cause": "network"}


def test_another_runtime_than_the_target_is_refused(project: Path) -> None:
    docker = NpmDocker()
    target, image = resolve_node_target("linux/ppc64le")
    found = repair_npm_project(
        *(project, target, image, ("package.json",), project.parent / "repair"),
        executor=docker,
        registry=Registry(),
    )
    assert found.outcome == "unavailable" and not docker.events
    assert found.npm is not None
    assert found.npm["unavailable"] == {"kind": "result", "cause": "other"}


@pytest.mark.parametrize(
    ("used", "slept", "kind", "cause"),
    [
        (0.0, 0.0, "result", "other"),
        (700.0, 0.0, "result", "time"),
        (700.0, 700.0, "outage", "sleep"),
    ],
)
def test_a_job_that_cannot_publish_says_why(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    used: float,
    slept: float,
    kind: str,
    cause: str,
) -> None:
    now = [0.0, 0.0]

    def broken(*args: object, **more: object) -> None:
        now[:] = [used, slept]
        raise PackageError("made-up")

    monkeypatch.setattr(jobs, "repair_npm_project", broken)
    monkeypatch.setattr(jobs, "asleep_seconds", lambda: now[1])
    report, _ = run(project, NpmDocker(), Registry(), clock=lambda: now[0])
    assert report.outcome == "unavailable" and report.npm is not None
    assert report.npm.unavailable is not None
    assert (report.npm.unavailable.kind, report.npm.unavailable.cause) == (kind, cause)


def test_a_manifest_with_a_key_never_reaches_a_container(project: Path) -> None:
    path = project / "package.json"
    docker = NpmDocker()
    key = "ghp_" + "a1B2" * 9
    path.write_text(MANIFEST.replace('"made-up"', f'"made-up", "x": "{key}"'))
    with pytest.raises(JobInputError, match="An API key is in the file"):
        run(project, docker, Registry(widget("1.0.1")))
    # Not a key of a provider, so only the second check knows it.
    address = "https://someone:made-up-word@host.invalid/"
    path.write_text(MANIFEST.replace('"made-up"', f'"made-up", "x": "{address}"'))
    shutil.rmtree(project.parent / "out", ignore_errors=True)
    report, output = run(project, docker, Registry(widget("1.0.1")))
    assert report.outcome == "unavailable" and "Credential-shaped" in report.reason
    assert not docker.events
    assert b"made-up-word" not in (output / "report.json").read_bytes()


def test_line_endings_and_indent_of_the_lockfile_stay() -> None:
    old, written = lock_files()
    old = json.dumps(json.loads(old), indent="\t").replace("\n", "\r\n")
    done = finish(old, written)
    assert done.count("\n") == done.count("\r\n") > 5 and '\r\n\t"' in done


def test_an_unknown_native_part_keeps_the_version(project: Path) -> None:
    release = parts(native("x64"), native("arm64"))
    found = with_oracle(project, NpmDocker(), Registry(widget(release), native("x64")))
    assert found.outcome == "repaired"


def test_skipped_versions_are_listed_with_their_reason(project: Path) -> None:
    registry = Registry(
        widget(
            "1.0.1-beta.1",
            NpmRelease("1.0.2", os=("darwin",)),
            NpmRelease("1.0.3", cpu=("x64",)),
            NpmRelease("1.0.4", libc=("musl",)),
            NpmRelease("1.0.5", node="<20"),
        )
    )
    docker = NpmDocker()
    report, _ = run(project, docker, registry)
    assert report.outcome == "not_repaired" and report.npm is not None
    assert {item.version: item.reason for item in report.npm.skipped} == {
        "1.0.0": "the version that failed",
        "1.0.1-beta.1": "a pre-release",
        "1.0.2": "not made for linux",
        "1.0.3": "not made for the CPU arm64",
        "1.0.4": "not made for glibc",
        "1.0.5": "needs another version of Node",
    }
    assert report.npm.skipped_count == 6
    assert report.search is not None and report.search.status == "no_repair"
    assert docker.events == ["install 1.0.0"]


def test_at_most_eight_tries(project: Path) -> None:
    versions = [f"1.0.{number}" for number in range(1, 12)]
    docker = NpmDocker({version: (1, CONFLICT) for version in versions})
    found = with_oracle(project, docker, Registry(widget(*versions)))
    assert found.outcome == "not_repaired"
    assert found.npm_search["status"] == "resource_limit"
    assert [e for e in docker.events if e.startswith("install")] == [
        f"install 1.0.{number}" for number in range(9)
    ]


def test_all_containers_share_the_time_of_the_job(project: Path) -> None:
    now = [0.0]

    def slow(step: str) -> CommandResult | None:
        now[0] += 50
        return None

    versions = [f"1.0.{number}" for number in range(1, 12)]
    docker = NpmDocker({v: (1, CONFLICT) for v in versions}, before=slow)
    found = with_oracle(
        project, docker, Registry(widget(*versions)), clock=lambda: now[0]
    )
    assert found.outcome == "not_repaired"
    assert found.npm_search["status"] == "timeout"
    # 600 seconds, and the last step needs room for 60.
    assert len(docker.events) == 11 and now[0] <= 600
    # A try that has no time left is not started, so it is no run without a result.
    assert [run["status"] for run in found.npm_search["runs"]] == ["failed"] * 5


def test_another_strategy_uses_the_same_search(project: Path) -> None:
    asked: list[frozenset[str]] = []

    def both(context: NpmContext) -> Iterator[Suggestion]:
        asked.append(context.known)
        if len(asked) == 1:
            yield Suggestion("9.9.9", "ai")
            yield Suggestion("2.0.0", "ai")
        else:
            yield from nearest_first(context)

    docker = NpmDocker({"2.0.0": (1, CONFLICT)})
    registry = Registry(widget("1.0.1", "2.0.0"))
    found = with_oracle(project, docker, registry, strategy=both)
    assert found.outcome == "repaired" and found.npm["change"]["after"] == "1.0.1"
    assert docker.events[:3] == ["install 1.0.0", "lock 2.0.0", "install 2.0.0"]
    assert asked == [frozenset(), frozenset({"9.9.9", "2.0.0"})]
    assert found.npm["skipped"][0] == {
        "version": "9.9.9",
        "reason": "not in the registry",
    }


def test_without_a_lockfile_only_package_json_changes(tmp_path: Path) -> None:
    manifest = MANIFEST.replace('"1.0.0", "sample', '"^1.0.0", "sample')
    source = make_project(tmp_path / "project", locked=False, manifest=manifest)
    registry = Registry(
        widget(NpmRelease("1.5.0", cpu=("x64",)), "2.0.0", "2.3.0", latest="2.3.0")
    )
    docker = NpmDocker({"1.0.0": (1, NO_VERSION)})
    report, _ = run(source, docker, registry)
    assert report.outcome == "repaired" and report.npm is not None
    assert report.npm.changed_files == ("package.json",)
    assert report.npm.change is not None and report.npm.change.after == "^2.3.0"
    reasons = {item.version: item.reason for item in report.npm.skipped}
    assert "another version for this range" in reasons["2.0.0"]
    assert not any(event.startswith("lock") for event in docker.events)


@pytest.mark.parametrize(
    ("change", "text"),
    [
        (('"1.0.0", "sample', '">=1.0.0", "sample'), "written in another way"),
        ((f'"{NAME}": "1.0.0", ', ""), "not a direct dependency"),
    ],
)
def test_what_cannot_be_changed(
    tmp_path: Path, change: tuple[str, str], text: str
) -> None:
    with pytest.raises(NotRepairable, match=text):
        find_request(MANIFEST.replace(*change), NAME)


def test_a_name_in_two_lists_is_refused() -> None:
    data = json.loads(MANIFEST)
    data["devDependencies"] = {NAME: "1.0.0"}
    with pytest.raises(NotRepairable, match="more than one list"):
        find_request(json.dumps(data), NAME)


def test_only_the_version_text_changes() -> None:
    text = (
        '\ufeff{\r\n\t"config": {"sample-widget": "~1.0.0"},\r\n'
        '\t"dependencies": {"sample-widget" : "~1.0.0"}}'
    )
    changed = change_manifest(text, find_request(text, NAME), "~1.0.1")
    assert changed == text[:-9] + '~1.0.1"}}'


def lock_files() -> tuple[str, bytes]:
    root = {"dependencies": {NAME: "1.0.0", OTHER: "^1.0.0"}}
    packages = {
        "": root,
        f"node_modules/{NAME}": entry(NAME, "1.0.0"),
        f"node_modules/{OTHER}": entry(OTHER, "1.1.0"),
    }
    old = json.dumps({"lockfileVersion": 3, "packages": packages}, indent=2)
    written = files_for_npm(MANIFEST, old, find_request(MANIFEST, NAME), "1.0.1")
    lock = json.loads(written["package-lock.json"])
    lock["packages"][""]["dependencies"][NAME] = "1.0.1"
    lock["packages"][f"node_modules/{NAME}"] = entry(NAME, "1.0.1")
    return old, json.dumps(lock).encode()


def test_another_need_for_a_direct_dependency_is_no_change() -> None:
    old, written = lock_files()
    lock = json.loads(written)
    lock["packages"][f"node_modules/{OTHER}"]["dev"] = True
    assert '"dev": true' in finish(old, json.dumps(lock).encode())


def deep_lock(places: dict[str, tuple[str, dict[str, str]]]) -> str:
    """A lockfile with the two direct dependencies and what they need."""
    packages: dict[str, object] = {
        "": {"dependencies": {NAME: "1.0.0", OTHER: "^1.0.0"}}
    }
    for path, (version, needs) in places.items():
        name = path.rpartition("/")[2]
        packages[f"node_modules/{path}"] = entry(name, version, dependencies=needs)
    return json.dumps({"lockfileVersion": 3, "packages": packages})


ANY = {"deep": "*"}
OLD = {NAME: ("1.0.0", {}), OTHER: ("1.1.0", ANY), "deep": ("1.0.0", {})}
NEW = {**OLD, NAME: ("1.0.1", {})}
NEEDS = {**OLD, NAME: ("1.0.1", ANY)}
ASIDE = f"{OTHER}/node_modules/deep"


@pytest.mark.parametrize(
    ("places", "allowed"),
    [
        (NEW, True),
        ({**NEW, "deep": ("2.0.0", {})}, False),
        ({**NEW, "extra": ("1.0.0", {})}, False),
        # The chosen package needs it now, and the other one shares it.
        ({**NEEDS, "deep": ("2.0.0", {})}, True),
        ({**NEEDS, "deep": ("2.0.0", {"deeper": "*"}), "deeper": ("1.0.0", {})}, True),
        # npm moved the old version aside.
        ({**NEEDS, "deep": ("2.0.0", {}), ASIDE: ("1.0.0", {})}, True),
        ({**NEEDS, "deep": ("2.0.0", {}), ASIDE: ("3.0.0", {})}, False),
        # Both need the same new archive, each at a place of its own.
        (
            {**NEEDS, f"{NAME}/node_modules/deep": ("2.0.0", {}), ASIDE: ("2.0.0", {})},
            True,
        ),
    ],
)
def test_only_what_the_chosen_package_needs_may_change(
    places: dict[str, tuple[str, dict[str, str]]], allowed: bool
) -> None:
    if allowed:
        finish(deep_lock(OLD), deep_lock(places).encode())
    else:
        with pytest.raises(NotRepairable, match="does not need"):
            finish(deep_lock(OLD), deep_lock(places).encode())


def test_an_unrelated_package_keeps_its_own_version() -> None:
    """Both versions were there before, but this package now gets the other one."""
    old = {**OLD, ASIDE: ("2.0.0", {}), "user": ("1.0.0", ANY), OTHER: ("1.1.0", ANY)}
    text = deep_lock({**old, NAME: ("1.0.0", {"user": "*"})})
    new = {key: value for key, value in old.items() if key != ASIDE}
    with pytest.raises(NotRepairable, match="also change deep"):
        finish(text, deep_lock({**new, NAME: ("1.0.1", {})}).encode())


def test_two_copies_of_a_package_keep_their_own_versions() -> None:
    """Both archives were there before, but the two copies swap them."""
    twin = {"twin": "*"}
    old = {
        NAME: ("1.0.0", {}),
        OTHER: ("1.1.0", {**twin, "user": "*"}),
        "twin": ("1.0.0", ANY),
        "deep": ("1.0.0", {}),
        "user": ("1.0.0", twin),
        "user/node_modules/twin": ("1.0.0", ANY),
        "user/node_modules/deep": ("2.0.0", {}),
    }
    new: dict[str, tuple[str, dict[str, str]]] = {**old, NAME: ("1.0.1", {})}
    finish(deep_lock(old), deep_lock(new).encode())
    swapped = {**new, "deep": old["user/node_modules/deep"]}
    swapped["user/node_modules/deep"] = old["deep"]
    with pytest.raises(NotRepairable, match="also change deep"):
        finish(deep_lock(old), deep_lock(swapped).encode())


def test_a_copy_that_moved_is_compared_with_the_copy_that_is_gone() -> None:
    twin = {"twin": "*"}
    old = {
        NAME: ("1.0.0", {}),
        OTHER: ("1.1.0", {**twin, "user": "*"}),
        "twin": ("1.0.0", ANY),
        "deep": ("1.0.0", {}),
        "user": ("1.0.0", twin),
        "user/node_modules/twin": ("1.0.0", ANY),
        "user/node_modules/deep": ("2.0.0", {}),
    }
    new: dict[str, tuple[str, dict[str, str]]] = {
        **{key: value for key, value in old.items() if "user/" not in key},
        NAME: ("1.0.1", {}),
        f"{OTHER}/node_modules/twin": ("1.0.0", ANY),
    }
    # The copy at the top did not move, so its version is none of the allowed ones.
    with pytest.raises(NotRepairable, match="also change deep"):
        finish(deep_lock(old), deep_lock(new).encode())
    new[f"{OTHER}/node_modules/deep"] = ("2.0.0", {})
    finish(deep_lock(old), deep_lock(new).encode())


def test_another_copy_of_a_needed_package_may_use_what_was_there() -> None:
    needs = {"deeper": "*"}
    old = {**OLD, "deeper": ("0.9.0", {})}
    new = {
        **old,
        NAME: ("1.0.1", ANY),
        f"{NAME}/node_modules/deep": ("2.0.0", needs),
        f"{NAME}/node_modules/deeper": ("1.0.0", {}),
        ASIDE: ("2.0.0", needs),
    }
    finish(deep_lock(old), deep_lock(new).encode())


def finish(old: str, written: bytes) -> str:
    request = find_request(MANIFEST, NAME)
    manifest = change_manifest(MANIFEST, request, "1.0.1")
    return finish_lockfile(written, old, manifest, request, "1.0.1")


def test_the_others_are_fixed_only_while_npm_writes() -> None:
    old, written = lock_files()
    assert json.loads(written)["packages"][""]["dependencies"][OTHER] == "1.1.0"
    done = json.loads(finish(old, written))
    assert done["packages"][""]["dependencies"] == {NAME: "1.0.1", OTHER: "^1.0.0"}


@pytest.mark.parametrize(
    ("place", "value", "text"),
    [
        ((f"node_modules/{NAME}",), entry(NAME, "1.0.2"), "chosen version"),
        ((f"node_modules/{OTHER}",), entry(OTHER, "1.1.1"), OTHER),
        (
            (f"node_modules/{OTHER}", "integrity"),
            "sha512-" + "B" * 86 + "==",
            OTHER,
        ),
        (
            (f"node_modules/{NAME}", "resolved"),
            "https://host.invalid/a.tgz",
            "not supported",
        ),
        (("node_modules/extra",), {"version": "1.0.0"}, "not supported"),
        (("", "dependencies"), {NAME: "1.0.1"}, "does not match"),
        (("", "devDependencies"), {"extra": "1.0.0"}, "does not match"),
    ],
)
def test_a_wrong_new_lockfile_is_refused(
    place: tuple[str, ...], value: object, text: str
) -> None:
    old, written = lock_files()
    lock = json.loads(written)
    inner = lock["packages"]
    for key in place[:-1]:
        inner = inner[key]
    inner[place[-1]] = value
    with pytest.raises(NotRepairable, match=text):
        finish(old, json.dumps(lock).encode())


@pytest.mark.parametrize(
    ("more", "text"),
    [
        ({"strategy": "ai"}, "--strategy rule"),
        ({"strategy": "hybrid"}, "--strategy rule"),
        ({"install_policy": "allow-source"}, "Install scripts never run"),
        ({"profile": Path("x.json")}, "--profile is not supported for npm"),
        ({"target": "linux/amd64"}, "supply --image"),
        ({"ecosystem": "python"}, "Python manifest"),
    ],
)
def test_what_npm_jobs_refuse(project: Path, more: dict[str, Any], text: str) -> None:
    options = {"target": "linux/arm64", **more}
    with pytest.raises(JobInputError, match=text):
        JobService().submit(JobRequest(project.parent / "out", project, **options))


def test_a_project_with_both_manifests_stays_python(project: Path) -> None:
    (project / "requirements.txt").write_text("sample-widget==1.0\n")
    assert not jobs.is_npm(project, None) and jobs.is_npm(project, "node")
    service = JobService()
    options = {"target": "linux/arm64"}
    first = service._resolve(JobRequest(project.parent / "a", project, **options))  # type: ignore[arg-type]
    assert not first.npm and first.allowed == ("requirements.txt",)
    second = service._resolve(
        JobRequest(project.parent / "a", project, ecosystem="node", **options)  # type: ignore[arg-type]
    )
    assert second.npm and second.allowed == ("package.json", "package-lock.json")


def test_every_npm_case_can_be_chosen(tmp_path: Path) -> None:
    for path in sorted(jobs.CASE_ROOT.glob("npm-*/case.json")):
        job = JobService()._resolve(JobRequest(tmp_path / "out", case=path))
        assert job.npm and job.target.runtime == "node 26" and job.oracle is not None
        assert job.image.partition("@")[2] in NODE_DIGESTS.values()
        with pytest.raises(JobInputError, match="not supported for npm"):
            JobService()._resolve(
                JobRequest(tmp_path / "out", case=path, fixed_versions=Path("x.json"))
            )


def test_analyse_changes_nothing(project: Path) -> None:
    registry = Registry(widget("1.0.1"))
    report, _ = run(project, NpmDocker(), registry, mode="analyse")
    assert report.outcome == "baseline_failed" and not registry.calls


def test_a_compatible_project(project: Path) -> None:
    report, _ = run(project, NpmDocker({"1.0.0": GOOD}), Registry())
    assert report.outcome == "compatible" and report.npm is not None
    assert report.npm.change is None and report.repair_method is None


def test_the_files_must_be_allowed(project: Path) -> None:
    docker, registry = NpmDocker(), Registry(widget("1.0.1"))
    report, _ = run(project, docker, registry, allowed_edits=("package.json",))
    assert report.outcome == "not_repaired" and "allowed edits" in report.reason
    assert not registry.calls


def test_a_very_long_diff_is_shown_by_its_hashes(tmp_path: Path) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    old.write_bytes(b"a\n")
    new.write_bytes(b"b\n" * MAX_FILE_DIFF)
    diff = _file_diff("package-lock.json", old, new)
    assert hashlib.sha256(new.read_bytes()).hexdigest() in diff and len(diff) < 400
    # Only for lockfiles: for Python everything stays as it was.
    assert len(_file_diff("requirements.txt", old, new)) > 2 * MAX_FILE_DIFF
    new.write_bytes(b"b\n")
    assert "-a\n+b\n" in _file_diff("package-lock.json", old, new)


def test_a_kind_that_does_not_match_its_cause_is_refused() -> None:
    for kind, cause in (("outage", "time"), ("result", "network")):
        with pytest.raises(ValueError, match="kind does not match"):
            job_output.NpmUnavailable(kind=kind, cause=cause)  # type: ignore[arg-type]


def test_every_cause_has_its_words() -> None:
    assert set(npm_repair.CAUSES) >= npm_repair.OUTAGES


def test_the_live_script_counts_only_verified_npm_repairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = tmp_path / "npm-made-up"
    case.mkdir()
    make_project(case / "project")
    source = ROOT / "benchmarks" / "cases" / "npm-swc-arm64-repair" / "case.json"
    data = json.loads(source.read_bytes())
    data["id"] = case.name
    data["pins"]["oracle_sha256"] = {
        name: hashlib.sha256(b"1").hexdigest() for name in data["oracle"]["files"]
    }
    copy = acquire_local(case / "project")
    data["pins"]["source_tree_sha256"] = copy.source_tree_sha256
    copy.cleanup()
    (case / "case.json").write_text(json.dumps(data), encoding="utf-8")
    for name in data["oracle"]["files"]:
        (case / name).write_bytes(b"1")
    monkeypatch.setattr(run_npm_repair_live, "CASES", tmp_path)
    monkeypatch.setattr(jobs, "CASE_ROOT", tmp_path)
    for number, (code, outcome) in enumerate(((0, "repaired"), (1, "not_repaired"))):
        docker = NpmDocker(oracle={"1.0.1": code})
        service = JobService(executor=docker, registry=Registry(widget("1.0.1")))
        record = tmp_path / f"{number}.json"
        assert (
            run_npm_repair_live.main(
                ["--case", case.name, "--output", str(record)],
                service=lambda service=service: service,  # type: ignore[misc]
                left=list,
            )
            == 0
        )
        row = json.loads(record.read_bytes())["cases"][0]
        assert row["outcome"] == outcome
        assert row["counts_as_repaired"] is (code == 0)


def test_a_repair_with_more_than_the_limits_does_not_count(project: Path) -> None:
    kept = run_npm_repair_live.kept_limits
    registry = Registry(widget("1.0.1"))
    report, output = run(project, NpmDocker(), registry, total_timeout=900)
    assert report.search is not None and not kept(report.search)
    shutil.rmtree(output)
    report, _ = run(project, NpmDocker(), registry)
    search = report.search
    assert search is not None and kept(search)
    assert not kept(search.model_copy(update={"elapsed_seconds": 601.0}))
    assert not kept(search.model_copy(update={"used": {"normal": 9}}))
    assert not kept(search.model_copy(update={"used": {"second check": 3}}))


def test_a_limited_repair_does_not_count(project: Path) -> None:
    report, _ = run(project, NpmDocker(), Registry(widget("1.0.1")))
    assert report.outcome == "repaired"
    assert not run_npm_repair_live.counts_as_repaired(report)
