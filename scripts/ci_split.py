"""Split the tests of one CI system into parts, and check that no test was lost.

As a pytest plugin, one part collects every test and keeps only its own files:

    python -m pytest -p scripts.ci_split --ci-system ubuntu-latest \
        --ci-part 1 --ci-parts 2 --ci-record record.json

As a script, it reads the records of all parts and fails if anything is missing:

    python scripts/ci_split.py records jobs.json

The check uses only the standard library, because its job installs nothing.
"""

import json
import os
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

if TYPE_CHECKING:
    import pytest

ROOT = Path(__file__).resolve().parents[1]

# The matrix in .github/workflows/ci.yml must hold the same parts.
PARTS = {"windows-latest": 4, "ubuntu-latest": 2, "macos-latest": 2}
JOBS = {"checks", "tests"}
# Jobs of the workflow whose own result says nothing about the tests.
NOT_COMPARED = {"ci-result", "s4-rust-amd64-native"}

# Seconds on Windows, from the CI runs of 30 December 2026. This only balances
# the parts. A file that is not listed gets OTHER and always has a part.
SLOW = {
    "tests/test_ai_hiding.py": 347,
    "tests/test_ai_tools.py": 337,
    "tests/test_ai_provider.py": 165,
    "tests/test_search_fallback.py": 64,
    "tests/test_conan_cases.py": 37,
    "tests/test_ai_failover_parallel.py": 32,
    "tests/test_maven_cases.py": 31,
    "tests/test_harder_cases.py": 27,
    "tests/test_search_loop.py": 25,
    "tests/test_g2.py": 22,
    "tests/test_go_cases.py": 17,
    "tests/test_g1.py": 13,
    "tests/test_key_guard.py": 10,
}
OTHER = 2
SHOWN = 10


class Record(TypedDict):
    system: str
    part: int
    parts: int
    exit_status: int
    collected: list[str]
    ran: list[str]
    skipped: int


def assign(files: Iterable[str], parts: int) -> dict[str, int]:
    """Give every file one part, the slowest first, to the least busy part."""
    load = [0] * parts
    chosen = {}
    for file in sorted(set(files), key=lambda name: (-SLOW.get(name, OTHER), name)):
        part = load.index(min(load))
        load[part] += SLOW.get(file, OTHER)
        chosen[file] = part + 1
    return chosen


def file_of(test: str) -> str:
    return test.split("::", 1)[0]


class Part:
    """The pytest plugin of one part."""

    def __init__(self, system: str, part: int, parts: int, record: Path) -> None:
        self.system = system
        self.part = part
        self.parts = parts
        self.record = record
        self.collected: list[str] = []
        self.ran: list[str] = []
        self.skipped: set[str] = set()
        self.started: set[str] = set()

    def pytest_itemcollected(self, item: "pytest.Item") -> None:
        # Called before anything can be deselected.
        self.collected.append(item.nodeid)

    def pytest_collection_modifyitems(
        self, config: "pytest.Config", items: "list[pytest.Item]"
    ) -> None:
        chosen = assign(map(file_of, self.collected), self.parts)
        mine = [item for item in items if chosen[file_of(item.nodeid)] == self.part]
        others = [item for item in items if chosen[file_of(item.nodeid)] != self.part]
        config.hook.pytest_deselected(items=others)
        items[:] = mine

    def pytest_runtest_logreport(self, report: "pytest.TestReport") -> None:
        if report.skipped:
            self.skipped.add(report.nodeid)
        # With --setup-only and similar options no test body runs, and only the
        # setup and the teardown are reported as passed. That is not a test run.
        if report.when == "call" or not report.passed:
            self.started.add(report.nodeid)
        if report.when == "teardown" and report.nodeid in self.started:
            self.started.remove(report.nodeid)
            self.ran.append(report.nodeid)

    def pytest_sessionfinish(self, exitstatus: int) -> None:
        record = Record(
            system=self.system,
            part=self.part,
            parts=self.parts,
            exit_status=int(exitstatus),
            collected=self.collected,
            ran=self.ran,
            skipped=len(self.skipped),
        )
        self.record.write_text(json.dumps(record), encoding="utf-8")


def pytest_addoption(parser: "pytest.Parser") -> None:
    group = parser.getgroup("ci-split")
    group.addoption("--ci-system", required=True)
    group.addoption("--ci-part", type=int, required=True)
    group.addoption("--ci-parts", type=int, required=True)
    group.addoption("--ci-record", type=Path, required=True)


def pytest_configure(config: "pytest.Config") -> None:
    config.pluginmanager.register(
        Part(
            config.getoption("--ci-system"),
            config.getoption("--ci-part"),
            config.getoption("--ci-parts"),
            config.getoption("--ci-record").absolute(),
        )
    )


def shorten(tests: Iterable[str]) -> str:
    names = sorted(tests)
    more = f" and {len(names) - SHOWN} more" if len(names) > SHOWN else ""
    return ", ".join(names[:SHOWN]) + more


def expected_files(root: Path) -> set[str]:
    """List the test files that must be collected, without asking pytest."""
    return {
        path.relative_to(root).as_posix() for path in root.glob("tests/**/test_*.py")
    }


def system_problems(
    system: str, parts: int, records: Sequence[Record], files: set[str]
) -> list[str]:
    """Compare the parts of one system with each other and with the test files."""
    problems = []
    found = Counter(record["part"] for record in records)
    for part in range(1, parts + 1):
        if found[part] != 1:
            problems.append(f"{system}: {found[part]} records for part {part}, not 1")
    for record in records:
        name = f"{system}, part {record['part']}"
        if record["part"] not in range(1, parts + 1) or record["parts"] != parts:
            problems.append(f"{name} of {record['parts']}: expected {parts} parts")
        if record["exit_status"] != 0:
            problems.append(f"{name}: pytest ended with {record['exit_status']}")
        if not record["ran"]:
            problems.append(f"{name}: no test ran")
    if not records:
        return problems

    collected = Counter(records[0]["collected"])
    if not collected:
        problems.append(f"{system}: no test was collected")
    if any(Counter(record["collected"]) != collected for record in records):
        problems.append(f"{system}: the parts collected different tests")
    if unseen := files - set(map(file_of, collected)):
        problems.append(f"{system}: files without a collected test: {shorten(unseen)}")
    if repeated := [test for test, count in collected.items() if count > 1]:
        problems.append(f"{system}: collected more than once: {shorten(repeated)}")

    ran = Counter(test for record in records for test in record["ran"])
    if lost := collected.keys() - ran.keys():
        problems.append(f"{system}: {len(lost)} did not run: {shorten(lost)}")
    if extra := ran.keys() - collected.keys():
        problems.append(f"{system}: ran but not collected: {shorten(extra)}")
    if twice := [test for test, count in ran.items() if count > 1]:
        problems.append(f"{system}: ran more than once: {shorten(twice)}")
    return problems


def job_problems(
    jobs: Sequence[Mapping[str, Any]], expected: Mapping[str, int]
) -> list[str]:
    """Check every single job, as listed by GitHub for this attempt.

    The result of a whole matrix in `needs` can be "success" although one of its
    jobs was cancelled before it had a runner.
    """
    names = {f"checks ({system})" for system in expected} | {
        f"tests ({system}, part {part} of {parts})"
        for system, parts in expected.items()
        for part in range(1, parts + 1)
    }
    found = Counter(job["name"] for job in jobs)
    problems = [
        f"job {name}: listed {found[name]} times, expected {int(name in names)}"
        for name in sorted(names | found.keys() - NOT_COMPARED)
        if found[name] != int(name in names)
    ]
    return problems + [
        f"job {job['name']}: {job['conclusion']}"
        for job in jobs
        if job["name"] in names and job["conclusion"] != "success"
    ]


def find_problems(
    needs: Mapping[str, Any],
    jobs: Sequence[Mapping[str, Any]],
    records: Sequence[Record],
    files: set[str],
    expected: Mapping[str, int] = PARTS,
) -> list[str]:
    """Return every reason why the run must not count as passed."""
    problems = []
    for job in sorted(JOBS | needs.keys()):
        result = needs.get(job, {}).get("result", "missing")
        if result != "success":
            problems.append(f"job {job}: {result}")
    problems += job_problems(jobs, expected)
    for system in sorted({record["system"] for record in records} - expected.keys()):
        problems.append(f"{system}: unexpected system")
    for system, parts in expected.items():
        own = [record for record in records if record["system"] == system]
        problems += system_problems(system, parts, own, files)
    return problems


def main(arguments: Sequence[str]) -> int:
    folder, job_list = arguments
    needs = json.loads(os.environ["CI_NEEDS"])
    jobs = json.loads(Path(job_list).read_text(encoding="utf-8"))["jobs"]
    records: list[Record] = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(Path(folder).glob("*.json"))
    ]
    for record in records:
        print(
            f"{record['system']}, part {record['part']} of {record['parts']}: "
            f"{len(record['ran'])} ran, {record['skipped']} of them skipped"
        )
    for system in PARTS:
        own = [record for record in records if record["system"] == system]
        print(
            f"{system}: {sum(len(record['ran']) for record in own)} ran, "
            f"{max((len(record['collected']) for record in own), default=0)} collected"
        )
    problems = find_problems(needs, jobs, records, expected_files(ROOT))
    for problem in problems:
        print(f"FAILED: {problem}")
    if not problems:
        print("Every job passed, and every collected test ran exactly once.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
