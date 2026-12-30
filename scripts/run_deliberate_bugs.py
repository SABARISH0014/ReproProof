"""Put deliberate bugs into copies of the project, and check that a test catches each.

    python scripts/run_deliberate_bugs.py bugs.json

The project itself is never changed. The list of bugs stays outside the repository:

    [{"name": "limit ignored", "file": "src/reproproof/jobs.py",
      "old": "if count > limit:", "new": "if False:",
      "tests": ["tests/test_jobs.py"]}]

`old` must occur exactly once. The named tests first run without any bug, because a
test that fails anyway proves nothing. Each bug is then one of these:

- caught: a test ran and failed
- missed: tests ran, and all passed
- invalid: no test ran and failed or passed, for example because of a broken import

Keep the output of the first run: it shows how many were caught on the first try.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.run_tests import new_folder, project_files

ROOT = Path(__file__).resolve().parents[1]
WORKERS = 4
SECONDS = 900
CAUGHT, MISSED, INVALID = "caught", "missed", "invalid"


@dataclass(frozen=True)
class Bug:
    name: str
    file: str
    old: str
    new: str
    tests: list[str]


def change(path: Path, bug: Bug) -> str | None:
    """Put the bug into one file, or say why this is not possible."""
    text = path.read_bytes().decode("utf-8")
    ending = "\r\n" if "\r\n" in text else "\n"
    text = text.replace("\r\n", "\n")
    if bug.old == bug.new:
        return "the bug changes nothing"
    if (count := text.count(bug.old)) != 1:
        return f"the old text occurs {count} times, not once"
    changed = text.replace(bug.old, bug.new)
    if path.suffix == ".py":
        # Broken code fails every test that imports it, and proves nothing.
        try:
            compile(changed, bug.file, "exec", dont_inherit=True)
        except SyntaxError as error:
            return f"the bug is broken code: {error}"
    path.write_bytes(changed.replace("\n", ending).encode("utf-8"))
    return None


def run_tests(copy: Path, tests: Sequence[str]) -> tuple[str, str]:
    """Run tests in a copy. Return CAUGHT, MISSED or INVALID, and the reason.

    MISSED means that tests ran and all passed, which is good without a bug.
    """
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(copy / "src"), str(copy)]),
    }
    source = subprocess.run(
        [sys.executable, "-c", "import reproproof; print(reproproof.__file__)"],
        cwd=copy,
        env={**environment, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        check=False,
    ).stdout.strip()
    if not source or not Path(source).resolve().is_relative_to(copy.resolve()):
        return INVALID, f"the tests would use other code: {source or 'none'}"
    command = [sys.executable, "-m", "pytest", "-q", "-x", "--color=no", "--tb=line"]
    command += ["-p", "no:cacheprovider", "--basetemp", str(copy.parent / "tmp")]
    report = copy.parent / "result.xml"
    command += ["--junitxml", str(report)]
    log = copy.parent / "pytest.log"
    with log.open("wb") as output:
        try:
            code = subprocess.run(
                [*command, *tests],
                cwd=copy,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=SECONDS,
                check=False,
            ).returncode
        except subprocess.TimeoutExpired:
            return INVALID, f"the tests did not end within {SECONDS} seconds"
    return judge(report, code)


def judge(report: Path, code: int) -> tuple[str, str]:
    """Read the result file of pytest. Its printed text can hold anything."""
    try:
        cases = list(ElementTree.parse(report).iter("testcase"))
    except (OSError, ElementTree.ParseError):
        return INVALID, f"no result file, pytest ended with {code}"
    # A broken import or fixture is an "error" there, and not a "failure".
    found = {
        kind: [case for case in cases if case.find(kind) is not None]
        for kind in ("failure", "error", "skipped")
    }
    if code == 1 and found["failure"]:
        first = found["failure"][0]
        return CAUGHT, f"{first.get('classname')}::{first.get('name')}"
    if code == 0 and not found["failure"] and len(cases) > len(found["skipped"]):
        return MISSED, "tests ran, and none failed"
    return INVALID, f"no test ran and failed or passed, pytest ended with {code}"


def try_bug(
    root: Path, folder: Path, bug: Bug | None, tests: Sequence[str]
) -> tuple[str, str]:
    """Run the tests in a new copy, with the bug or without any."""
    files = project_files(root)
    if bug is not None and (bug.file not in files or bug.file.startswith("tests/")):
        return INVALID, "the file is not a source file of the project"
    # Another path, such as an absolute one, could run the tests of the project itself.
    if not tests or any(
        test.split("::")[0] not in files or not test.startswith("tests/")
        for test in tests
    ):
        return INVALID, "a test path is not a test file of the project"
    copy = folder / "project"
    for name in files:
        (copy / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, copy / name)
    if bug is not None and (problem := change(copy / bug.file, bug)):
        return INVALID, problem
    return run_tests(copy, tests)


def run_bugs(root: Path, folder: Path, bugs: Sequence[Bug], workers: int) -> int:
    def attempt(item: tuple[str, Bug | None, Sequence[str]]) -> tuple[str, str]:
        name, bug, tests = item
        own = folder / name
        own.mkdir()
        try:
            return try_bug(root, own, bug, tests)
        finally:
            shutil.rmtree(own / "project", ignore_errors=True)
            shutil.rmtree(own / "tmp", ignore_errors=True)

    groups = sorted({tuple(bug.tests) for bug in bugs})
    with ThreadPoolExecutor(workers) as pool:
        clean = list(
            pool.map(attempt, [(f"c{n}", None, g) for n, g in enumerate(groups)])
        )
        broken = [
            f"{' '.join(group)}: fails without a bug: {reason}"
            for group, (result, reason) in zip(groups, clean, strict=True)
            if result != MISSED
        ]
        for line in broken:
            print(f"FAILED: {line}")
        if broken or not bugs:
            print("No bug was tried.")
            return 1
        results = pool.map(
            attempt, [(f"b{n}", bug, bug.tests) for n, bug in enumerate(bugs)]
        )
        counts: Counter[str] = Counter()
        for bug, (result, reason) in zip(bugs, results, strict=True):
            counts[result] += 1
            print(f"{result}: {bug.name}: {reason}", flush=True)
    shown = ", ".join(f"{counts[name]} {name}" for name in (CAUGHT, MISSED, INVALID))
    print(f"{len(bugs)} deliberate bugs: {shown}")
    return 0 if counts[CAUGHT] == len(bugs) else 1


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("bugs", type=Path)
    parser.add_argument("--workers", type=int, default=WORKERS)
    parser.add_argument(
        "--folder", type=Path, help="new folder outside the project for the copies"
    )
    options = parser.parse_args(arguments)
    bugs = [Bug(**item) for item in json.loads(options.bugs.read_text("utf-8"))]
    folder = new_folder(options.folder)
    print(f"Logs: {folder}", flush=True)
    return run_bugs(ROOT, folder, bugs, options.workers)


if __name__ == "__main__":
    sys.exit(main())
