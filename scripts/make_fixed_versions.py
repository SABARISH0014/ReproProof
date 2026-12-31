"""Make and check the upper limits and saved index data of the 13 comparison cases.

Only the user runs this script. It reads the private results of the measuring, so the
screen shows no version, no package list, no group and no reason, also after an error.
Reasons go into a file in the private output folder.

  easy   install the three easy cases and save their package lists and index data
  build  make one list of limits for each case, and copy the saved index data
  check  say yes or no for each case, and at the end whether all are covered

The limits have one shared source: the highest version of each package in all saved
package lists. Each case gets this list without the package that is tested there. So a
case without a package list of its own looks like every other case.
"""

import argparse
import hashlib
import json
import re
import secrets
import sys
import traceback
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NoReturn

from packaging.utils import canonicalize_name
from packaging.version import Version

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reproproof.acquisition import acquire_local
from reproproof.case_input import case_settings
from reproproof.contracts import EnvironmentProfile, TargetSpec
from reproproof.environment import (
    CommandExecutor,
    CommandResult,
    probe_target,
    subprocess_executor,
)
from reproproof.execution import project_container, step_subprocess_executor
from reproproof.fixed_versions import (
    INDEX_FOLDER,
    LIMITS_FOLDER,
    FixedVersionsError,
    load_fixed_versions,
)
from reproproof.python_candidates import select_versions
from reproproof.python_index import parse_simple_index
from reproproof.search_candidates import SHARED_PLACES
from scripts import measure_harder_cases as measuring

ROOT = Path(__file__).resolve().parents[1]
CASE_ROOT = ROOT / "benchmarks" / "cases"
HASHES = ROOT / "benchmarks" / "fixed-versions.json"
# Name of the file with the hashes in the private output folder. The user copies it.
HASHES_NAME = "fixed-versions.json"
REASONS = "reasons.txt"
# Easy cases and the compatible control: tested package and pin.
EASY = {
    "py-psutil-arm64-repair": ("psutil", "5.9.7"),
    "py-ormsgpack-arm64-repair": ("ormsgpack", "1.4.0"),
    "py-orjson-ppc64le-compatible": ("orjson", "3.11.9"),
}
# The control already works, so no search tries another version of it.
CONTROLS = frozenset({"py-orjson-ppc64le-compatible"})
# Every oracle first downloads exactly this version, and the limits apply there too.
ORACLE_NEEDS = {"packaging": Version("26.4")}
STEP_SECONDS = 240.0
RUN_FILE = re.compile(r"run-[0-9]+\.json")
RANDOM_LINE = re.compile(r"# [0-9a-f]{64}")
LIMIT_LINE = re.compile(r"([a-z0-9]+(?:-[a-z0-9]+)*)<=(\S+)")

Fetch = Callable[[str], bytes]
Say = Callable[[str], None]
# Every saved list: the case, and the version of each package.
PackageLists = list[tuple[str, dict[str, Version]]]


class Problem(RuntimeError):
    """The input is not usable. The text goes only into the private file."""


class FolderInUse(Problem):
    """The output folder has files of its own. Not even a reason may be written there."""


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        """Leave out the message, because it repeats what was typed."""
        self.exit(2, "The options are not right. Start the script with --help.\n")


@dataclass(frozen=True)
class Sources:
    first: Path
    later: Path
    easy: Path

    @property
    def folders(self) -> tuple[Path, ...]:
        return (self.first, self.later, self.easy)


def tested_packages() -> dict[str, str]:
    """Return the tested package of each of the 13 cases."""
    listed = json.loads((measuring.CASES / "candidates.json").read_bytes())["cases"]
    harder = {entry["id"]: canonicalize_name(entry["package"]) for entry in listed}
    return harder | {case: package for case, (package, _) in EASY.items()}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def new_folder(path: Path, sources: tuple[Path, ...] = ()) -> Path:
    """The output must be new, outside the repository and outside every input."""
    path = measuring.private_folder(str(path))
    if only_read(path, sources):
        raise Problem("The output folder is inside a folder that is only read")
    if path.exists() and {item.name for item in path.iterdir()} - {REASONS}:
        raise FolderInUse("The output folder is not empty")
    return path


# The three easy cases


def _run(
    case: str,
    version: str,
    project: Path,
    target: TargetSpec,
    image: str,
    executor: CommandExecutor,
) -> dict[str, Any]:
    """Install one version in a fresh container and list the packages."""
    package, pin = EASY[case]
    with TemporaryDirectory(
        prefix="reproproof-easy-", ignore_cleanup_errors=True
    ) as parent:
        copy = acquire_local(project, workspace_parent=Path(parent))
        requirements = copy.workspace / "requirements.txt"
        text = requirements.read_bytes().decode("utf-8")
        if text.count(f"{package}=={pin}") != 1:
            raise Problem(f"{case}: the pin is not in requirements.txt")
        requirements.write_bytes(
            text.replace(f"{package}=={pin}", f"{package}=={version}").encode()
        )
        with project_container(
            executor, image, target, copy, timeout=60.0, lifetime=2 * STEP_SECONDS + 60
        ) as container:
            if container.startup.exit_code != 0:
                raise Problem(f"{case}: the container did not start")
            result = container.run_step(
                "install", measuring.INSTALL, timeout=STEP_SECONDS
            )
            output = (result.stdout + b"\n" + result.stderr).decode("utf-8", "replace")
            _check_run(case, version, result, output)
            packages = None
            if result.exit_code == 0:
                listed = container.run_step(
                    "test", measuring.PIP_LIST, timeout=STEP_SECONDS
                )
                if listed.exit_code != 0:
                    raise Problem(f"{case} {version}: no package list")
                packages = json.loads(listed.stdout)
        if container.cleanup_note:
            raise Problem(f"{case}: a container could not be removed")
    return {
        "case": case,
        "version": version,
        "installed": result.exit_code == 0,
        "packages": packages,
        "output": output,
        "measured_utc": datetime.now(UTC).isoformat(),
    }


def _check_run(case: str, version: str, result: CommandResult, output: str) -> None:
    """Trouble of Docker or the network says nothing about a version."""
    if (
        result.startup_failed
        or result.interruption is not None
        or result.exit_code not in (0, 1)
        or (result.exit_code == 1 and measuring.NETWORK.search(output))
    ):
        raise Problem(f"{case} {version}: the install did not finish\n{output}")


def check_images(executor: CommandExecutor) -> None:
    """Docker would otherwise download a missing image by itself."""
    for case in EASY:
        image = case_settings(CASE_ROOT / case / "case.json", CASE_ROOT)[2]
        found = executor(
            ("docker", "image", "inspect", "--format", "{{.Architecture}}", image),
            timeout=30,
            output_limit=4096,
        )
        if found.exit_code != 0:
            raise Problem(
                f"{case}: Docker is not running, or its image is not on this computer"
            )


def easy(
    output: Path,
    executor: CommandExecutor,
    fetch: Fetch,
    say: Say = print,
    probe: CommandExecutor | None = None,
) -> None:
    """Save the package lists of every version that a search can reach."""
    output = new_folder(output)
    check_images(executor)
    files: dict[str, bytes] = {}
    index: dict[str, dict[str, str]] = {}
    for case, (package, pin) in EASY.items():
        project, target, image, _, _ = case_settings(
            CASE_ROOT / case / "case.json", CASE_ROOT
        )
        data = fetch(package)
        releases = parse_simple_index(data, package=package)
        files[f"{INDEX_FOLDER}/{package}.json"] = data
        index[package] = {
            "file": f"{package}.json",
            "sha256": sha256(data),
            "saved_utc": datetime.now(UTC).isoformat(),
        }
        versions = [pin]
        if case not in CONTROLS:
            profile: EnvironmentProfile = probe_target(probe or executor, image, target)
            versions = list(
                select_versions(
                    releases, pin, target, profile=profile, wheel_only=True, limit=None
                )[:SHARED_PLACES]
            )
        runs = [_run(case, item, project, target, image, executor) for item in versions]
        if not any(run["packages"] for run in runs):
            raise Problem(f"{case}: no version could be installed")
        for run in runs:
            name = f"runs/{case}/{run['version']}/run-1.json"
            files[name] = _json(run)
        say(f"{case}: saved")
    files["index.json"] = _json({"packages": index})
    # Written last, as the sign that everything is there.
    files["summary.json"] = _json({"finished_utc": datetime.now(UTC).isoformat()})
    for name, content in files.items():
        measuring.write(output / name, content)


def _json(value: object) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode()


# The limits


def package_lists(sources: Sources) -> PackageLists:
    """Read every saved package list of the three folders."""
    lists: PackageLists = []
    for folder in sources.folders:
        if not (folder / "summary.json").is_file():
            raise Problem(f"{folder}: this measuring is not finished")
        for path in sorted((folder / "runs").glob("*/*/run-*.json")):
            if not RUN_FILE.fullmatch(path.name):
                continue
            case, version = path.parent.parent.name, path.parent.name
            run = json.loads(path.read_bytes())
            if (run["case"], run["version"]) != (case, version):
                raise Problem(f"{path}: the run belongs to another version")
            if run["packages"] is None:
                continue
            packages: dict[str, Version] = {
                canonicalize_name(item["name"], validate=True): Version(item["version"])
                for item in run["packages"]
            }
            if not packages:
                raise Problem(f"{path}: the package list is empty")
            lists.append((case, packages))
    if not lists:
        raise Problem("There is no saved package list")
    return lists


def without_list(sources: Sources) -> list[str]:
    """Name the runs that installed something, but whose package list was not saved."""
    found = []
    for folder in sources.folders:
        for path in sorted((folder / "runs").glob("*/*/run-*.json")):
            if RUN_FILE.fullmatch(path.name):
                run = json.loads(path.read_bytes())
                if run["packages"] is None and run.get("installed"):
                    found.append(f"{run['case']} {run['version']}")
    return found


def highest_versions(lists: PackageLists) -> dict[str, Version]:
    highest: dict[str, Version] = {}
    for _, packages in lists:
        for name, version in packages.items():
            # pip compares an upper limit without the local part of a version.
            version = Version(version.public)
            highest[name] = max(highest.get(name, version), version)
    for name, needed in ORACLE_NEEDS.items():
        if name in highest:
            highest[name] = max(highest[name], needed)
    return highest


def limits_text(highest: dict[str, Version], tested: str) -> bytes:
    """The random line keeps anybody from guessing the content from its hash."""
    lines = [f"# {secrets.token_hex(32)}"]
    lines += [
        f"{name}<={version}"
        for name, version in sorted(highest.items())
        if name != tested
    ]
    return ("\n".join(lines) + "\n").encode("ascii")


def index_data(sources: Sources, tested: dict[str, str]) -> dict[str, bytes]:
    """Return the saved index data of the tested packages, after checking each hash."""
    freeze = json.loads((measuring.CASES / "freeze.json").read_bytes())["index"]
    recorded = json.loads((sources.easy / "index.json").read_bytes())["packages"]
    found = {}
    for case, package in tested.items():
        folder, known = (
            (sources.easy, recorded) if case in EASY else (sources.first, freeze)
        )
        data = (folder / INDEX_FOLDER / f"{package}.json").read_bytes()
        if sha256(data) != known[package]["sha256"]:
            raise Problem(f"{package}: the saved index data has changed")
        parse_simple_index(data, package=package)
        found[package] = data
    return found


def build(sources: Sources, output: Path, say: Say = print) -> None:
    output = new_folder(output, sources.folders)
    tested = tested_packages()
    index = index_data(sources, tested)
    highest = highest_versions(package_lists(sources))
    files = {f"{INDEX_FOLDER}/{package}.json": data for package, data in index.items()}
    hashes = {}
    for case, package in tested.items():
        limits = limits_text(highest, package)
        files[f"{LIMITS_FOLDER}/{case}.txt"] = limits
        hashes[case] = {
            "limits_sha256": sha256(limits),
            "index_sha256": {package: sha256(index[package])},
        }
    files[HASHES_NAME] = _json({"cases": hashes})
    for name, content in files.items():
        measuring.write(output / name, content)
    say(f"Finished. Copy {HASHES_NAME} from the output folder to benchmarks.")


# The coverage check


def read_limits(text: str) -> dict[str, Version]:
    first, *lines = text.removesuffix("\n").split("\n")
    if not RANDOM_LINE.fullmatch(first):
        raise Problem("the first line is not random")
    limits: dict[str, Version] = {}
    for line in lines:
        match = LIMIT_LINE.fullmatch(line)
        if match is None or match[1] in limits:
            raise Problem("a line is no upper limit, or a package has two")
        limits[match[1]] = Version(match[2])
    return limits


def problems(
    case: str,
    package: str,
    fixed: Path,
    hashes: Path,
    entry: dict[str, Any] | None,
    index: dict[str, bytes],
    highest: dict[str, Version],
) -> Iterator[str]:
    """Name every defect of one case. A result of the measuring is never a defect."""
    if entry is None:
        yield "the hash file in the repository does not name this case"
        return
    try:
        # The same checks as before a job, with the same limit for the size.
        load_fixed_versions(fixed, case, hashes)
    except FixedVersionsError as error:
        yield f"a job would refuse the files: {error}"
    try:
        data = (fixed / INDEX_FOLDER / f"{package}.json").read_bytes()
        if entry["index_sha256"] != {package: sha256(data)}:
            yield "the index data does not have the hash of the repository"
        if data != index[package]:
            yield "the index data is not the saved one"
    except OSError:
        yield "the index data is missing"
    try:
        limits_file = (fixed / LIMITS_FOLDER / f"{case}.txt").read_bytes()
        limits = read_limits(limits_file.decode("ascii"))
    except OSError:
        yield "the limits are missing"
        return
    except (Problem, ValueError) as error:
        yield f"the limits are not usable: {error}"
        return
    if package in limits:
        yield "the tested package has a limit"
    for name in sorted(limits.keys() - highest.keys()):
        yield f"{name} has a limit, but is in no saved package list"
    for name, version in sorted(highest.items()):
        if name == package:
            continue
        if name not in limits:
            yield f"{name} has no limit"
        elif limits[name] != version:
            yield f"{name} has another limit than its highest saved version"


def check(sources: Sources, fixed: Path, hashes: Path, say: Say = print) -> bool:
    fixed = measuring.private_folder(str(fixed))
    if only_read(fixed, sources.folders):
        raise Problem("The folder to check is inside a folder that is only read")
    tested = tested_packages()
    index = index_data(sources, tested)
    lists = package_lists(sources)
    highest = highest_versions(lists)
    entries = json.loads(hashes.read_bytes())["cases"]
    with_list = {case for case, _ in lists}
    reasons, answers = [], {}
    if set(entries) - set(tested):
        raise Problem("The hash file names an unknown case")
    for case, package in tested.items():
        found = list(
            problems(case, package, fixed, hashes, entries.get(case), index, highest)
        )
        answers[case] = not found
        reasons += [f"{case}: {reason}" for reason in found]
        if case not in with_list:
            # Only a note for the user. It must not change the answer on the screen.
            reasons.append(f"{case}: note, this case has no package list of its own")
    reasons += [
        f"{run}: note, installed, but its package list was not saved"
        for run in without_list(sources)
    ]
    measuring.write(fixed / REASONS, ("\n".join(reasons) + "\n").encode())
    for case, covered in answers.items():
        say(f"{case}: {'yes' if covered else 'no'}")
    say("all covered" if all(answers.values()) else "not all covered")
    return all(answers.values())


# The command


def only_read(path: Path, sources: tuple[Path, ...]) -> bool:
    """Tell whether nothing may be written to this folder."""
    return any(path.is_relative_to(source.resolve()) for source in sources)


def save_reason(folder: Path, reason: str, sources: tuple[Path, ...]) -> bool:
    try:
        folder = measuring.private_folder(str(folder))
        if only_read(folder, sources):
            return False
        measuring.write(folder / REASONS, reason.encode("utf-8"))
    except (KeyboardInterrupt, Exception):  # noqa: BLE001 - its text could be private
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = Parser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("easy", "build", "check"):
        command = commands.add_parser(name)
        if name != "easy":
            command.add_argument("--first", type=Path, required=True)
            command.add_argument("--later", type=Path, required=True)
            command.add_argument("--easy", type=Path, required=True)
        command.add_argument(
            "--fixed" if name == "check" else "--output",
            dest="output",
            type=Path,
            required=True,
        )
    options = parser.parse_args(argv)
    inputs: tuple[Path, ...] = ()
    if options.command != "easy":
        inputs = (options.first, options.later, options.easy)
    try:
        if options.command == "easy":
            easy(
                options.output,
                step_subprocess_executor,
                measuring.fetch_index,
                probe=subprocess_executor,
            )
            print("Finished. The results are in the output folder.")
            return 0
        if options.command == "build":
            # First of all, so that no other error writes into a used folder.
            new_folder(options.output, inputs)
        sources = Sources(*(measuring.private_folder(str(path)) for path in inputs))
        if options.command == "build":
            build(sources, options.output)
            return 0
        return 0 if check(sources, options.output, HASHES) else 1
    except KeyboardInterrupt:
        print("Stopped by you. Nothing is finished.")
        return 1
    except FolderInUse:
        print("Stopped. The output folder must be new or empty. Nothing was changed.")
        return 1
    except Exception:  # noqa: BLE001 - the screen must not show any reason
        saved = save_reason(options.output, traceback.format_exc(), inputs)
        print(
            f"Stopped. The reason is in {REASONS} in the output folder."
            if saved
            else "Stopped. The reason could not be saved in the output folder."
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
