"""Run the complete test suite in parallel parts, and check that no test was lost.

    python scripts/run_tests.py

Each part is a pytest process of its own. It collects every test and keeps its share.
The run fails if a part fails, crashes or leaves no record, if a test did not run
exactly once, or if a file of the project changed during the run. The last line shows
the same total as one normal pytest run.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import TYPE_CHECKING

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_split import Part, Record, expected_files, system_problems

if TYPE_CHECKING:
    import pytest

ROOT = Path(__file__).resolve().parents[1]
SYSTEM = "local"
PARTS = 18
WORKERS = 6
# The words of pytest's own last line, in its order.
OUTCOMES = ("failed", "passed", "skipped", "xfailed", "xpassed", "error")


class LocalRecord(Record):
    totals: dict[str, int]
    failed: list[str]


class LocalPart(Part):
    """Split by test and not by file, because two files need most of the time."""

    config: "pytest.Config"

    def pytest_collection_modifyitems(
        self, config: "pytest.Config", items: "list[pytest.Item]"
    ) -> None:
        # Sorted, so that the parts agree even if they collect in another order.
        mine = set(sorted(self.collected)[self.part - 1 :: self.parts])
        others = [item for item in items if item.nodeid not in mine]
        config.hook.pytest_deselected(items=others)
        items[:] = [item for item in items if item.nodeid in mine]

    def pytest_sessionfinish(self, exitstatus: int) -> None:
        super().pytest_sessionfinish(exitstatus)
        reporter = self.config.pluginmanager.get_plugin("terminalreporter")
        assert reporter is not None
        stats = reporter.stats
        record = json.loads(self.record.read_text(encoding="utf-8"))
        record["totals"] = {name: len(stats.get(name, ())) for name in OUTCOMES}
        record["failed"] = [
            report.nodeid
            for name in ("failed", "error")
            for report in stats.get(name, ())
        ]
        self.record.write_text(json.dumps(record), encoding="utf-8")


def pytest_configure(config: "pytest.Config") -> None:
    part, parts = map(int, os.environ["RUN_TESTS_PART"].split("/"))
    plugin = LocalPart(SYSTEM, part, parts, Path(os.environ["RUN_TESTS_RECORD"]))
    plugin.config = config
    config.pluginmanager.register(plugin)


def project_files(root: Path) -> list[str]:
    """List the tracked and the new files, but no ignored file such as `.env`.

    Links are left out, because they can lead to an ignored file.
    """
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    names = sorted(set(listed.decode("utf-8").split("\0")) - {""})
    return [
        name for name in names if (root / name).is_file() and not has_link(root, name)
    ]


def has_link(root: Path, name: str) -> bool:
    path = root
    for part in Path(name).parts:
        path = path / part
        if path.is_symlink() or path.is_junction():
            return True
    return False


def fingerprint(root: Path) -> dict[str, str]:
    return {
        name: hashlib.sha256((root / name).read_bytes()).hexdigest()
        for name in project_files(root)
    }


def run_part(root: Path, folder: Path, part: int, parts: int) -> int:
    temporary = folder / f"tmp-{part}"
    command = [sys.executable, "-m", "pytest", "-q", "-p", "scripts.run_tests"]
    command += ["-p", "no:cacheprovider", "--basetemp", str(temporary)]
    with (folder / f"part-{part}.log").open("wb") as log:
        code = subprocess.run(
            command,
            cwd=root,
            env={
                **os.environ,
                "RUN_TESTS_PART": f"{part}/{parts}",
                "RUN_TESTS_RECORD": str(folder / f"part-{part}.json"),
            },
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        ).returncode
    if code == 0:
        shutil.rmtree(temporary, ignore_errors=True)
    return code


def run_all(root: Path, folder: Path, parts: int, workers: int) -> int:
    """Run every part. `folder` must be new, so that it holds no older record."""
    before = fingerprint(root)
    problems = []
    records: list[LocalRecord] = []
    with ThreadPoolExecutor(workers) as pool:
        jobs = {
            pool.submit(run_part, root, folder, part, parts): part
            for part in range(1, parts + 1)
        }
        for job in as_completed(jobs):
            part, code = jobs[job], job.result()
            path = folder / f"part-{part}.json"
            print(f"part {part} of {parts}: pytest ended with {code}", flush=True)
            if not path.exists():
                problems.append(f"part {part}: no record, pytest ended with {code}")
                continue
            record: LocalRecord = json.loads(path.read_text(encoding="utf-8"))
            # A crash after the record was written shows only in the real exit code,
            # and a failure before such an end only in the record.
            record["exit_status"] = code or record["exit_status"]
            if record["failed"]:
                problems.append(f"part {part}: {len(record['failed'])} failed or error")
            records.append(record)

    if not records:
        problems.append("no part ran")
    problems += system_problems(SYSTEM, parts, records, expected_files(root))
    after = fingerprint(root)
    if before != after:
        changed = sorted(
            name
            for name in before.keys() | after.keys()
            if before.get(name) != after.get(name)
        )
        problems.append(f"files changed during the run: {', '.join(changed)}")
    for record in records:
        for test in record["failed"]:
            print(f"failed or error in part {record['part']}: {test}")
    for problem in problems:
        print(f"FAILED: {problem}")

    totals: Counter[str] = Counter()
    for record in records:
        totals.update(record["totals"])
    shown = ", ".join(f"{totals[name]} {name}" for name in OUTCOMES if totals[name])
    if problems:
        print(f"The run FAILED. Logs: {folder}")
        print(f"Not a complete result: {shown or 'nothing ran'}")
        return 1
    print("Every part passed, and every collected test ran exactly once.")
    print(f"Total: {shown}")
    return 0


def new_folder(wanted: Path | None) -> Path:
    if (wanted or Path(tempfile.gettempdir())).resolve().is_relative_to(ROOT):
        raise ValueError("the folder must be outside the project")
    if wanted is None:
        return Path(tempfile.mkdtemp(prefix="rp-tests-"))
    wanted.mkdir(parents=True)
    return wanted.resolve()


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--parts", type=int, default=PARTS)
    parser.add_argument("--workers", type=int, default=WORKERS)
    parser.add_argument(
        "--folder", type=Path, help="new folder outside the project for the logs"
    )
    options = parser.parse_args(arguments)
    folder = new_folder(options.folder)
    print(f"Logs: {folder}", flush=True)
    return run_all(ROOT, folder, options.parts, options.workers)


if __name__ == "__main__":
    sys.exit(main())
