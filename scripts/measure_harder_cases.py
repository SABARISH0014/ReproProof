"""Measure the harder Python cases with a plain script, before they are frozen.

For every case it installs the original pin and up to 8 nearest versions, each in
fresh containers, and runs the visible test and the hidden oracle. It uses no
search code. All results go to a folder outside the repository, and the screen
shows only the progress, because sessions that work on the searches must not see
the results. An interrupted run continues where it stopped.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import IO, Any, Never
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import Tag, compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from reproproof.acquisition import acquire_local
from reproproof.contracts import TargetSpec
from reproproof.environment import CommandExecutor, CommandResult
from reproproof.execution import (
    WORKDIR,
    ProjectContainer,
    project_container,
    step_subprocess_executor,
)
from reproproof.python_index import MAX_INDEX_BYTES, MEDIA_TYPE, parse_simple_index
from reproproof.source_tree import snapshot, tree_hash
from reproproof.targets import resolve_python_target

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "benchmarks" / "harder-cases"
PLATFORM = "linux/arm64"
PYTHON = "3.12.16"
GLIBC_MINOR = 41
NEAREST = 8
STEP_SECONDS = 120.0
START_SECONDS = 60.0
JOB_SECONDS = 600.0
SESSION_SECONDS = 2 * 60 * 60.0
# A run that could not be measured is repeated later, this many times.
REPEATS = 3
REPEAT_PAUSE = 5 * 60.0
WANTED = {"A": 2, "B": 5, "C": 3}
ORACLE_DIR = ".measure-oracle"
NO_VERSION = "ERROR: No matching distribution found for "
# pip reports an unreachable index as a missing version, so look for its retries.
NETWORK = re.compile(
    r"Retrying \(Retry\(|Could not fetch URL (?!\S+ 404 )|Temporary failure in name resolution|"
    r"Failed to establish a new connection|ReadTimeoutError|ConnectionResetError|"
    r"HTTP error [45]\d\d|5\d\d Server Error|IncompleteRead|ProtocolError"
)
MEMORY = re.compile(
    r"No space left on device|MemoryError|Cannot allocate memory|Unable to allocate"
)
# The kernel counts processes that it stopped because the container was full.
PROBE = """\
import json, shutil
try:
    with open("/sys/fs/cgroup/memory.events") as stream:
        killed = int(dict(line.split() for line in stream)["oom_kill"])
except (OSError, KeyError, ValueError):
    killed = None
print(json.dumps({"oom_kill": killed, "tmp_used": shutil.disk_usage("/tmp").used}))
"""
INSTALL = ("python", "-m", "pip", "install", "-r", "requirements.txt")
# pip shows an error page of the index only with -vv. Without it, the version just
# seems to be missing.
INSTALL_CHECK = (*INSTALL, "--dry-run", "-vv")
PIP_LIST = ("python", "-m", "pip", "list", "--format", "json")

Fetch = Callable[[str], bytes]


class MeasuringStopped(RuntimeError):
    """Something outside the case went wrong. Nothing was recorded for this run."""


class NeedsUser(MeasuringStopped):
    """Starting the script again does not help. The user must decide."""


class NotMeasured(RuntimeError):
    """This run says nothing about the version, so it must be repeated later."""

    def __init__(self, reason: str, *outputs: str) -> None:
        super().__init__(reason)
        self.outputs = [text[-20_000:] for text in outputs]


@dataclass(frozen=True)
class Case:
    id: str
    package: str
    pin: str
    group: str
    reserve: bool
    source_tree_sha256: str
    oracle_sha256: dict[str, str]


def load_cases(plan: Path, folder: Path = CASES) -> list[Case]:
    """Join the public cases with the private plan, which has the order and groups."""
    public = {
        entry["id"]: entry
        for entry in json.loads((folder / "candidates.json").read_bytes())["cases"]
    }
    planned = json.loads(plan.read_bytes())["cases"]
    if sorted(public) != sorted(entry["id"] for entry in planned):
        raise MeasuringStopped("The plan does not name the same cases")
    return [Case(**{**public[entry["id"]], **entry}) for entry in planned]


def check_files(case: Case, folder: Path = CASES) -> None:
    """The projects and tests must be the ones that were written before measuring."""
    directory = folder / case.id
    if tree_hash(snapshot(directory / "project"), []) != case.source_tree_sha256:
        raise MeasuringStopped(f"{case.id}: the project files have changed")
    for name, expected in case.oracle_sha256.items():
        if hashlib.sha256((directory / name).read_bytes()).hexdigest() != expected:
            raise MeasuringStopped(f"{case.id}: {name} has changed")


def outside_repository(path: Path) -> Path:
    """Follow every link in the path, also the ones below the results folder."""
    resolved = path.resolve()
    if resolved.is_relative_to(ROOT.resolve()):
        raise MeasuringStopped("The results folder must be outside the repository")
    return resolved


def private_folder(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise MeasuringStopped(
            "The results and the plan must be outside the repository"
        )
    return outside_repository(path)


def write(path: Path, data: bytes) -> None:
    """Replace a file in one step, so that a stop never leaves half a result."""
    temporary = path.with_name(path.name + ".tmp")
    outside_repository(path)
    outside_repository(temporary)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary.write_bytes(data)
    os.replace(temporary, path)


def write_json(path: Path, value: object) -> None:
    write(path, (json.dumps(value, indent=2) + "\n").encode())


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> Never:
        raise MeasuringStopped("The package index sent a redirect")


def fetch_index(package: str) -> bytes:
    request = Request(
        f"https://pypi.org/simple/{canonicalize_name(package)}/",
        headers={"Accept": MEDIA_TYPE, "User-Agent": "ReproProof (case measuring)"},
    )
    opener = build_opener(ProxyHandler({}), _NoRedirects())
    try:
        with opener.open(request, timeout=30) as response:
            data: bytes = response.read(MAX_INDEX_BYTES + 1)
    except OSError as error:
        raise MeasuringStopped("The package index could not be read") from error
    return data


class Index:
    """Index data that is saved once, with its date and hash, and then reused."""

    def __init__(self, results: Path, fetch: Fetch) -> None:
        self.folder, self.fetch = results / "index", fetch
        self.record = results / "index.json"
        self.packages: dict[str, dict[str, str]] = (
            json.loads(self.record.read_bytes())["packages"]
            if self.record.exists()
            else {}
        )

    def data(self, package: str) -> bytes:
        name = canonicalize_name(package)
        if name in self.packages:
            entry = self.packages[name]
            data = (self.folder / entry["file"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise MeasuringStopped(f"{package}: saved index data has changed")
            return data
        data = self.fetch(name)
        try:
            parse_simple_index(data, package=name)
        except ValueError as error:
            raise MeasuringStopped(f"{package}: the index data is invalid") from error
        write(self.folder / f"{name}.json", data)
        self.packages[name] = {
            "file": f"{name}.json",
            "sha256": hashlib.sha256(data).hexdigest(),
            "saved_utc": datetime.now(UTC).isoformat(),
        }
        write_json(self.record, {"packages": self.packages})
        return data

    def lists_wheel(self, requirement: Requirement) -> bool:
        """Say whether a wheel for the target meets a requirement of pip."""
        # pip takes a yanked version only if exactly this version is asked for.
        exact = any(
            item.operator in ("==", "===") and "*" not in item.version
            for item in requirement.specifier
        )
        versions = usable_versions(
            self.data(requirement.name), requirement.name, yanked=exact
        )
        return any(True for _ in requirement.specifier.filter(versions))


def target_tags() -> frozenset[Tag]:
    platforms = [f"manylinux_2_{minor}_aarch64" for minor in range(17, GLIBC_MINOR + 1)]
    platforms += ["manylinux2014_aarch64", "linux_aarch64"]
    return frozenset(
        [
            *cpython_tags((3, 12), platforms=platforms),
            *compatible_tags((3, 12), interpreter="cp312", platforms=platforms),
        ]
    )


def _numbers(version: Version, length: int) -> tuple[int, ...]:
    release = version.release + (0,) * (length - len(version.release))
    return (version.epoch, *release, version.post or 0)


def usable_versions(
    index: bytes, package: str, *, yanked: bool = False
) -> dict[Version, str]:
    """Return the versions that have a wheel for the target."""
    tags = target_tags()
    usable: dict[Version, str] = {}
    for release in parse_simple_index(index, package=package):
        try:
            version = Version(release.version)
        except InvalidVersion:
            continue
        for file in release.files:
            if (file.yanked and not yanked) or not file.filename.endswith(".whl"):
                continue
            try:
                wheel_tags = parse_wheel_filename(file.filename)[3]
                fits = SpecifierSet(file.requires_python or "").contains(PYTHON)
            except ValueError:
                continue
            if fits and not tags.isdisjoint(wheel_tags):
                usable[version] = release.version
                break
    return usable


def nearest_versions(index: bytes, package: str, pin: str) -> list[str]:
    """Return the versions with a usable wheel, nearest first."""
    current = Version(pin)
    usable = {
        version: text
        for version, text in usable_versions(index, package).items()
        if version != current and not version.is_prerelease and not version.local
    }
    length = max((len(v.release) for v in [current, *usable]), default=0)
    start = _numbers(current, length)

    def distance(version: Version) -> tuple[tuple[int, ...], Version]:
        numbers = _numbers(version, length)
        return tuple(abs(a - b) for a, b in zip(numbers, start, strict=True)), version

    return [usable[version] for version in sorted(usable, key=distance)[:NEAREST]]


def set_version(requirements: Path, case: Case, version: str) -> None:
    old = f"{case.package}=={case.pin}\n"
    text = requirements.read_bytes().decode("utf-8")
    if text.count(old) != 1:
        raise MeasuringStopped(f"{case.id}: the pin is not in requirements.txt")
    requirements.write_bytes(
        text.replace(old, f"{case.package}=={version}\n").encode("utf-8")
    )


def _text(result: CommandResult) -> str:
    return (result.stdout + b"\n" + result.stderr).decode("utf-8", "replace")


def _oom_kills(container: ProjectContainer) -> dict[str, Any] | None:
    result = container.run_step("test", ("python", "-I", "-c", PROBE), timeout=30)
    try:
        value = json.loads(result.stdout) if result.exit_code == 0 else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def judge(step: str, result: CommandResult, probe: dict[str, Any] | None) -> str:
    """Name the outcome of the step that did not succeed."""
    text = _text(result)
    if result.startup_failed or result.interruption not in (None, "timeout"):
        raise MeasuringStopped("Docker did not finish a step")
    if result.exit_code in (125, 126, 127):
        # These codes are from Docker. The steps themselves never use them.
        raise MeasuringStopped("Docker could not start a step")
    if step in ("install", "oracle") and NETWORK.search(text):
        raise NotMeasured("The network failed during an install", text)
    if step == "oracle" and result.exit_code == 75:
        raise NotMeasured("The oracle could not reach the package index", text)
    if result.exit_code == 137 or MEMORY.search(text) or (probe or {}).get("oom_kill"):
        return "memory"
    if result.interruption == "timeout":
        return "timeout"
    return f"{step}_failed"


def missing_versions(text: str) -> set[str]:
    return {
        line.removeprefix(NO_VERSION)
        for line in text.splitlines()
        if line.startswith(NO_VERSION)
    }


def confirm_failure(
    container: ProjectContainer, failed: CommandResult, index: Index
) -> dict[str, Any]:
    """Tell a version that cannot be installed from trouble of the index."""
    text = _text(failed)
    missing = missing_versions(text)
    for requirement in sorted(missing):
        try:
            listed = index.lists_wheel(Requirement(requirement))
        except (InvalidRequirement, MeasuringStopped) as error:
            raise NotMeasured("The index data could not be compared", text) from error
        if listed:
            raise NotMeasured("The index data lists a wheel that pip did not see", text)
    # Several packages may need the missing one. Then pip reports a conflict, so
    # every failed install is asked again.
    result = container.run_step("install", INSTALL_CHECK, timeout=STEP_SECONDS)
    again = _text(result)
    if (
        result.exit_code != 1
        or missing_versions(again) != missing
        or NETWORK.search(again)
    ):
        raise NotMeasured("The package index did not answer reliably", text, again)
    return {"step": "install_check", "exit_code": 1, "output": again[-20_000:]}


def measure_once(
    case: Case,
    version: str,
    executor: CommandExecutor,
    index: Index,
    folder: Path = CASES,
) -> dict[str, Any]:
    """Run one version in one fresh container, with the limits of the product."""
    target: TargetSpec
    target, image = resolve_python_target(PLATFORM)
    check_files(case, folder)
    steps: list[dict[str, Any]] = []
    outcome, packages, probe, cleanup = "works", None, None, ""
    with TemporaryDirectory(
        prefix="reproproof-measure-", ignore_cleanup_errors=True
    ) as parent:
        copy = acquire_local(
            folder / case.id / "project", workspace_parent=Path(parent)
        )
        set_version(copy.workspace / "requirements.txt", case, version)
        started = monotonic()
        with project_container(
            executor,
            image,
            target,
            copy,
            timeout=START_SECONDS,
            lifetime=START_SECONDS + 4 * STEP_SECONDS,
        ) as container:
            if container.startup.exit_code != 0:
                raise MeasuringStopped("The container did not start")
            commands: tuple[tuple[Any, Sequence[str]], ...] = (
                ("install", INSTALL),
                ("test", ("python", "-m", "pytest")),
                ("oracle", ("python", f"{WORKDIR}/{ORACLE_DIR}/oracle.py")),
            )
            seconds = 0.0
            for step, command in commands:
                if step == "oracle":
                    oracle = copy.workspace / ORACLE_DIR
                    oracle.mkdir()
                    for name in case.oracle_sha256:
                        (oracle / name).write_bytes(
                            (folder / case.id / name).read_bytes()
                        )
                begun = monotonic()
                result = container.run_step(step, command, timeout=STEP_SECONDS)
                seconds = monotonic() - started
                steps.append(
                    {
                        "step": step,
                        "exit_code": result.exit_code,
                        "interruption": result.interruption,
                        "seconds": round(monotonic() - begun, 3),
                        "output": _text(result),
                    }
                )
                if result.exit_code != 0:
                    probe = _oom_kills(container)
                    outcome = judge(step, result, probe)
                    if outcome == "install_failed":
                        steps.append(confirm_failure(container, result, index))
                    break
            else:
                probe = _oom_kills(container)
            if steps[0]["exit_code"] == 0:
                listed = container.run_step("test", PIP_LIST, timeout=30)
                try:
                    packages = json.loads(listed.stdout)
                except ValueError:
                    packages = None
                if packages is None and outcome not in ("memory", "timeout"):
                    raise MeasuringStopped("The installed packages could not be listed")
        cleanup = container.cleanup_note
    if cleanup:
        raise MeasuringStopped("A container could not be removed")
    return {
        "case": case.id,
        "version": version,
        "outcome": outcome,
        "seconds": round(seconds, 3),
        "installed": steps[0]["exit_code"] == 0,
        "names_the_pin": outcome == "install_failed"
        and f"{NO_VERSION}{case.package}=={version}".casefold()
        in steps[0]["output"].casefold(),
        "packages": packages,
        "container": probe,
        "steps": steps,
        "measured_utc": datetime.now(UTC).isoformat(),
    }


def majority(outcomes: list[str]) -> str | None:
    """Two equal results decide. Without them another run is needed."""
    return next((item for item in outcomes if outcomes.count(item) >= 2), None)


@dataclass
class Session:
    results: Path
    executor: CommandExecutor
    index: Index
    folder: Path = CASES
    limit: float = SESSION_SECONDS
    clock: Callable[[], float] = monotonic
    say: Callable[[str], None] = print
    pause: Callable[[float], None] = sleep

    def __post_init__(self) -> None:
        self.started = self.clock()
        self.runs = 0

    def _run(self, case: Case, version: str, path: Path) -> dict[str, Any] | None:
        """Return a saved or new run, or None if it must be repeated later."""
        if path.exists():
            saved: dict[str, Any] = json.loads(path.read_bytes())
            return saved
        failed = len(list(path.parent.glob(f"{path.stem}-not-measured-*.json")))
        if failed <= REPEATS:
            if self.clock() - self.started >= self.limit:
                raise MeasuringStopped("The time limit of this session is reached")
            try:
                run = measure_once(
                    case, version, self.executor, self.index, self.folder
                )
            except NotMeasured as error:
                if getattr(error, "__notes__", None):
                    # Only a failed cleanup adds a note. Do not start another one.
                    raise MeasuringStopped(
                        "A container could not be removed"
                    ) from error
                failed += 1
                write_json(
                    path.with_name(f"{path.stem}-not-measured-{failed}.json"),
                    {
                        "reason": str(error),
                        "outputs": error.outputs,
                        "utc": datetime.now(UTC).isoformat(),
                    },
                )
                self.say(f"{case.id}: a run could not be measured")
            else:
                write_json(path, run)
                self.runs += 1
                self.say(f"{case.id}: run {self.runs} of this session is saved")
                return run
        if failed > REPEATS:
            raise NeedsUser(
                f"{case.id}: a run could not be measured after {REPEATS} repeats"
            )
        return None

    def version(self, case: Case, version: str) -> dict[str, Any] | None:
        runs: list[dict[str, Any]] = []
        for number in (1, 2, 3):
            if number == 3 and majority([run["outcome"] for run in runs]):
                break
            path = self.results / "runs" / case.id / version / f"run-{number}.json"
            run = self._run(case, version, path)
            if run is None:
                return None
            runs.append(run)
        outcomes = [run["outcome"] for run in runs]
        return {
            "version": version,
            # Three different results are no working version.
            "outcome": majority(outcomes) or "unstable",
            "outcomes": outcomes,
            "seconds": [run["seconds"] for run in runs],
            # Without an equal pair, a version that installed at least once counts.
            "installed": any(
                run["installed"]
                for run in runs
                if run["outcome"] == (majority(outcomes) or run["outcome"])
            ),
            "names_the_pin": all(
                run["names_the_pin"]
                for run in runs
                if run["outcome"] == "install_failed"
            ),
        }

    def case(self, case: Case) -> dict[str, Any] | None:
        """Return the result of a case, or None as long as one run is missing."""
        versions = nearest_versions(
            self.index.data(case.package), case.package, case.pin
        )
        measured = [self.version(case, item) for item in [case.pin, *versions]]
        complete = [item for item in measured if item is not None]
        if len(complete) < len(measured):
            return None
        return conclude(case, complete[0], complete[1:])

    def cases(self, cases: list[Case]) -> list[dict[str, Any]] | None:
        """Measure the chosen cases, then the reserves whose turn has come."""
        results = [self.case(case) for case in cases if not case.reserve]
        done = [item for item in results if item is not None]
        if len(done) < len(results):
            # Without all results, nobody knows which reserve is needed.
            return None
        while (reserve := next_reserve(cases, done)) is not None:
            result = self.case(reserve)
            if result is None:
                return None
            done.append(result)
        return done

    def all(self, cases: list[Case]) -> list[dict[str, Any]]:
        while (done := self.cases(cases)) is None:
            self.say(f"Waiting {REPEAT_PAUSE / 60:.0f} minutes before a repeat")
            self.pause(REPEAT_PAUSE)
        return done


def agreeing_seconds(item: dict[str, Any]) -> list[float]:
    """Return the times of the runs with the decided outcome, fastest first."""
    return sorted(
        seconds
        for seconds, outcome in zip(item["seconds"], item["outcomes"], strict=True)
        if outcome == item["outcome"] or item["outcome"] == "unstable"
    )


def conclude(
    case: Case, pin: dict[str, Any], tried: list[dict[str, Any]]
) -> dict[str, Any]:
    """Apply the rules of the proposal to the measured runs of one case."""
    working = [n for n, item in enumerate(tried, 1) if item["outcome"] == "works"]
    group, label, dropped = None, None, None
    if pin["outcome"] == "memory":
        dropped = "too big: the original pin cannot be measured"
    elif pin["outcome"] == "works":
        label = "control: the original pin works"
    elif pin["outcome"] != "install_failed" or not pin["names_the_pin"]:
        label = "no search can start"
    elif working and working[0] == 1:
        group = "A"
    elif working and tried[0]["installed"]:
        group = "B"
    elif working:
        label = "the nearest version does not install, but a later one works"
    elif any(item["outcome"] == "memory" for item in tried):
        dropped = "too big: no version works and one failed because of memory"
    else:
        group = "C"
        label = "none of the 8 nearest" if len(tried) == NEAREST else "no version works"
    first = agreeing_seconds(pin)[0]
    if working:
        # The two fastest working runs are the try and its second check.
        after = min(
            sum(agreeing_seconds(item)[:2])
            for item in tried
            if item["outcome"] == "works"
        )
    else:
        after = min((agreeing_seconds(item)[0] for item in tried), default=0)
    needed = round(first + after, 3)
    if group and needed > JOB_SECONDS:
        dropped, group = f"too slow: {needed} seconds", None
    return {
        "case": case.id,
        "planned_group": case.group,
        "reserve": case.reserve,
        "group": group,
        "label": label,
        "dropped": dropped,
        "first_working_position": working[0] if working else None,
        "working_positions": working,
        "needed_seconds": needed,
        "pin": pin,
        "tried": tried,
    }


def next_reserve(cases: list[Case], done: list[dict[str, Any]]) -> Case | None:
    """Return the next reserve of a group that is still too small, in fixed order."""
    measured = {item["case"] for item in done}
    for group, wanted in WANTED.items():
        if sum(item["group"] == group for item in done) < wanted:
            for case in cases:
                if case.reserve and case.group == group and case.id not in measured:
                    return case
    return None


def check_settings(results: Path, folder: Path = CASES) -> None:
    """A continued run must use the same cases, image and limits."""
    settings = {
        "candidates_sha256": hashlib.sha256(
            (folder / "candidates.json").read_bytes()
        ).hexdigest(),
        "image": resolve_python_target(PLATFORM)[1],
        "step_seconds": STEP_SECONDS,
        "nearest": NEAREST,
    }
    path = results / "settings.json"
    if not path.exists():
        write_json(path, settings)
    elif json.loads(path.read_bytes()) != settings:
        raise MeasuringStopped("The results folder belongs to other cases or limits")


def check_image(executor: CommandExecutor) -> None:
    image = resolve_python_target(PLATFORM)[1]
    result = executor(
        ("docker", "image", "inspect", "--format", "{{.Architecture}}", image),
        timeout=30,
        output_limit=4096,
    )
    if result.exit_code != 0 or result.stdout.strip() != b"arm64":
        raise MeasuringStopped(
            "Docker is not running, or the pinned Python image is not on this computer"
        )


def measure(
    results: Path,
    plan: Path,
    executor: CommandExecutor,
    fetch: Fetch,
    folder: Path = CASES,
    say: Callable[[str], None] = print,
    pause: Callable[[float], None] = sleep,
) -> None:
    cases = load_cases(plan, folder)
    for case in cases:
        check_files(case, folder)
    check_image(executor)
    check_settings(results, folder)
    index = Index(results, fetch)
    for case in cases:
        index.data(case.package)
    done = Session(results, executor, index, folder, say=say, pause=pause).all(cases)
    write_json(
        results / "summary.json",
        {
            "finished_utc": datetime.now(UTC).isoformat(),
            "groups": {
                group: [item["case"] for item in done if item["group"] == group]
                for group in WANTED
            },
            "cases": done,
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--results-dir", required=True, help="folder outside the repository"
    )
    parser.add_argument(
        "--plan", required=True, help="private file with the order and the groups"
    )
    args = parser.parse_args(argv)
    try:
        measure(
            private_folder(args.results_dir),
            private_folder(args.plan),
            step_subprocess_executor,
            fetch_index,
        )
    except NeedsUser as error:
        print(f"Stopped: {error}. Its not-measured files must be looked at first.")
        return 1
    except (MeasuringStopped, OSError) as error:
        reason = str(error) if isinstance(error, MeasuringStopped) else "A file failed"
        print(f"Stopped: {reason}. Start the same command to continue.")
        return 1
    except KeyboardInterrupt:
        print("Stopped by you. Start the same command to continue.")
        return 1
    print("Finished. The results are in summary.json in the results folder.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
