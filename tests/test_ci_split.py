import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from scripts.ci_split import (
    PARTS,
    SLOW,
    Record,
    assign,
    expected_files,
    find_problems,
    main,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/ci.yml"
PASSED = {"checks": {"result": "success"}, "tests": {"result": "success"}}
ALL_TESTS = ["tests/test_a.py::test_1", "tests/test_a.py::test_2"] + [
    f"tests/test_{name}.py::test_1" for name in "bcd"
]

FILES = {test.split("::")[0] for test in ALL_TESTS}


def job_list(systems: dict[str, int]) -> list[dict[str, Any]]:
    """The names as GitHub shows them, written out as in the workflow."""
    names = ["ci-result", "s4-rust-amd64-native"]
    for system, parts in systems.items():
        names.append(f"checks ({system})")
        names += [f"tests ({system}, part {n + 1} of {parts})" for n in range(parts)]
    return [{"name": name, "conclusion": "success"} for name in names]


JOBS = job_list(PARTS)
SMALL = {"small": 2}
SMALL_JOBS = job_list(SMALL)


def good_records() -> list[Record]:
    records = []
    for system, parts in PARTS.items():
        chosen = assign([test.split("::")[0] for test in ALL_TESTS], parts)
        for part in range(1, parts + 1):
            records.append(
                Record(
                    system=system,
                    part=part,
                    parts=parts,
                    exit_status=0,
                    collected=list(ALL_TESTS),
                    ran=[t for t in ALL_TESTS if chosen[t.split("::")[0]] == part],
                    skipped=0,
                )
            )
    return records


def test_complete_run_passes() -> None:
    assert find_problems(PASSED, JOBS, good_records(), FILES) == []


@pytest.mark.parametrize("parts", [1, 2, 4])
def test_every_real_test_file_gets_exactly_one_part(parts: int) -> None:
    files = [p.relative_to(ROOT).as_posix() for p in ROOT.glob("tests/**/test_*.py")]
    chosen = assign(files, parts)
    assert len(files) > 60
    assert chosen.keys() == set(files)
    assert set(chosen.values()) == set(range(1, parts + 1))


def test_split_does_not_depend_on_the_order_of_the_files() -> None:
    files = [*SLOW, "tests/test_new.py", "tests/test_other.py"]
    assert assign(files, 4) == assign(reversed(files), 4)


def test_slowest_files_are_not_in_the_same_part() -> None:
    chosen = assign([*SLOW, "tests/test_new.py"], 4)
    slowest = sorted(SLOW, key=lambda name: -SLOW[name])[:3]
    assert len({chosen[name] for name in slowest}) == 3


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", ""])
@pytest.mark.parametrize("job", ["checks", "tests"])
def test_job_that_did_not_pass_fails(job: str, result: str) -> None:
    needs = {**PASSED, job: {"result": result}}
    assert find_problems(needs, JOBS, good_records(), FILES) == [f"job {job}: {result}"]


@pytest.mark.parametrize("job", ["checks", "tests"])
def test_job_that_is_not_reported_fails(job: str) -> None:
    needs = {name: value for name, value in PASSED.items() if name != job}
    assert find_problems(needs, JOBS, good_records(), FILES) == [f"job {job}: missing"]


@pytest.mark.parametrize("position", range(sum(PARTS.values())))
def test_missing_part_fails(position: int) -> None:
    records = good_records()
    lost = records.pop(position)
    problems = find_problems(PASSED, JOBS, records, FILES)
    assert f"{lost['system']}: 0 records for part {lost['part']}, not 1" in problems


def test_no_records_at_all_fails() -> None:
    assert len(find_problems(PASSED, JOBS, [], FILES)) == sum(PARTS.values())


def drop_test(records: list[Record]) -> None:
    records[0]["ran"].pop()


def repeat_in_other_part(records: list[Record]) -> None:
    records[1]["ran"].append(records[0]["ran"][0])


def repeat_in_same_part(records: list[Record]) -> None:
    records[0]["ran"].append(records[0]["ran"][0])


def run_unknown_test(records: list[Record]) -> None:
    records[0]["ran"].append("tests/test_z.py::test_1")


def collect_less(records: list[Record]) -> None:
    records[1]["collected"].pop()


def collect_twice(records: list[Record]) -> None:
    for record in records:
        record["collected"].append(ALL_TESTS[0])


def fail_pytest(records: list[Record]) -> None:
    records[0]["exit_status"] = 1


def repeat_part(records: list[Record]) -> None:
    records[1]["part"] = 1


def change_parts(records: list[Record]) -> None:
    records[0]["parts"] = 3


def rename_system(records: list[Record]) -> None:
    records.append({**records[0], "system": "other"})


def collect_nothing(records: list[Record]) -> None:
    for record in records:
        record["collected"] = []
        record["ran"] = []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (drop_test, "1 did not run"),
        (repeat_in_other_part, "ran more than once"),
        (repeat_in_same_part, "ran more than once"),
        (run_unknown_test, "ran but not collected"),
        (collect_less, "the parts collected different tests"),
        (collect_twice, "collected more than once"),
        (fail_pytest, "pytest ended with 1"),
        (repeat_part, "2 records for part 1, not 1"),
        (change_parts, "expected 4 parts"),
        (rename_system, "unexpected system"),
        (collect_nothing, "no test was collected"),
    ],
)
def test_wrong_record_fails(
    change: Callable[[list[Record]], None], message: str
) -> None:
    records = good_records()
    change(records)
    assert any(
        message in problem for problem in find_problems(PASSED, JOBS, records, FILES)
    )


def test_file_that_no_part_collected_fails() -> None:
    problems = find_problems(
        PASSED, JOBS, good_records(), {*FILES, "tests/test_lost.py"}
    )
    assert problems == [
        f"{system}: files without a collected test: tests/test_lost.py"
        for system in PARTS
    ]


def test_command_compares_with_the_real_test_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CI_NEEDS", json.dumps(PASSED))
    write_records(tmp_path, good_records())
    assert main([str(tmp_path), write_jobs(tmp_path)]) == 1
    assert "files without a collected test: tests/test_" in capsys.readouterr().out
    assert "tests/test_ci_split.py" in expected_files(ROOT)


@pytest.mark.parametrize("conclusion", ["cancelled", "failure", "skipped", None])
@pytest.mark.parametrize("position", range(2, len(JOBS)))
def test_single_job_that_did_not_pass_fails(
    position: int, conclusion: str | None
) -> None:
    # GitHub can report "success" for the whole matrix in this case.
    jobs = [dict(job) for job in JOBS]
    jobs[position]["conclusion"] = conclusion
    problems = find_problems(PASSED, jobs, good_records(), FILES)
    assert problems == [f"job {jobs[position]['name']}: {conclusion}"]


@pytest.mark.parametrize("position", range(2, len(JOBS)))
def test_job_that_is_missing_or_listed_twice_fails(position: int) -> None:
    name = JOBS[position]["name"]
    missing = [job for job in JOBS if job["name"] != name]
    problems = find_problems(PASSED, missing, good_records(), FILES)
    assert problems == [f"job {name}: listed 0 times, expected 1"]
    twice = [*JOBS, JOBS[position]]
    problems = find_problems(PASSED, twice, good_records(), FILES)
    assert problems == [f"job {name}: listed 2 times, expected 1"]


def test_unknown_job_fails() -> None:
    jobs = [*JOBS, {"name": "tests (new-system)", "conclusion": "success"}]
    problems = find_problems(PASSED, jobs, good_records(), FILES)
    assert problems == ["job tests (new-system): listed 1 times, expected 0"]


def test_only_own_result_and_manual_job_may_be_unfinished() -> None:
    jobs = [{**job, "conclusion": None} for job in JOBS[:2]] + JOBS[2:]
    assert find_problems(PASSED, jobs, good_records(), FILES) == []


def write_jobs(folder: Path) -> str:
    path = folder / "jobs.txt"
    path.write_text(json.dumps({"jobs": JOBS}), encoding="utf-8")
    return str(path)


def write_records(folder: Path, records: list[Record]) -> None:
    for number, record in enumerate(records):
        (folder / f"{number}.json").write_text(json.dumps(record), encoding="utf-8")


def test_command_reports_counts_and_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CI_NEEDS", json.dumps(PASSED))
    monkeypatch.setattr("scripts.ci_split.expected_files", lambda root: FILES)
    records = good_records()
    write_records(tmp_path, records)
    assert main([str(tmp_path), write_jobs(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "windows-latest: 5 ran, 5 collected" in output
    assert "ran exactly once" in output

    records[0]["ran"].pop()
    write_records(tmp_path, records)
    assert main([str(tmp_path), write_jobs(tmp_path)]) == 1
    output = capsys.readouterr().out
    assert "FAILED: windows-latest: 1 did not run" in output
    assert "ran exactly once" not in output


def test_command_fails_without_the_records_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI_NEEDS", json.dumps(PASSED))
    assert main([str(tmp_path / "missing"), write_jobs(tmp_path)]) == 1


def run_part(project: Path, part: int, parts: int = 2) -> tuple[int, Record]:
    """Run one real part of a small project."""
    record = project / f"record-{part}.json"
    environment = {
        name: value for name, value in os.environ.items() if "PYTEST" not in name
    }
    result = subprocess.run(
        [
            *(sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"),
            *("-p", "scripts.ci_split", "--ci-system", "small"),
            *("--ci-part", str(part), "--ci-parts", str(parts)),
            *("--ci-record", record.name, "tests"),
        ],
        check=False,
        cwd=project,
        env={**environment, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        timeout=120,
    )
    loaded: Record = json.loads(record.read_text(encoding="utf-8"))
    return result.returncode, loaded


@pytest.fixture
def project(tmp_path: Path) -> Path:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    # The first name is on the slow list, the others are not.
    (tests / "test_ai_hiding.py").write_text(
        "def test_slow(): pass\n", encoding="utf-8"
    )
    (tests / "test_known.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('value', ['a', 'b::c', 'ü'])\n"
        "def test_values(value): pass\n"
        "@pytest.mark.skip\n"
        "def test_skipped(): pass\n",
        encoding="utf-8",
    )
    return tmp_path


def test_new_file_that_is_not_on_the_slow_list_runs_and_is_counted(
    project: Path,
) -> None:
    before = [run_part(project, part) for part in (1, 2)]
    assert [code for code, _ in before] == [0, 0]
    assert (
        find_problems(
            PASSED, SMALL_JOBS, [r for _, r in before], expected_files(project), SMALL
        )
        == []
    )

    assert "tests/test_brand_new.py" not in SLOW
    new = project / "tests/test_brand_new.py"
    new.write_text("def test_new(): pass\n", encoding="utf-8")
    after = [run_part(project, part) for part in (1, 2)]
    records = [record for _, record in after]
    assert (
        find_problems(PASSED, SMALL_JOBS, records, expected_files(project), SMALL) == []
    )
    ran = [test for record in records for test in record["ran"]]
    assert ran.count("tests/test_brand_new.py::test_new") == 1
    assert len(ran) == sum(len(record["ran"]) for _, record in before) + 1 == 6
    assert sum(record["skipped"] for record in records) == 1


def test_new_failing_file_turns_its_part_and_the_result_red(project: Path) -> None:
    new = project / "tests/test_brand_new.py"
    new.write_text("def test_new(): assert False\n", encoding="utf-8")
    results = [run_part(project, part) for part in (1, 2)]
    assert sorted(code for code, _ in results) == [0, 1]
    problems = find_problems(
        PASSED, SMALL_JOBS, [r for _, r in results], expected_files(project), SMALL
    )
    assert len(problems) == 1 and "pytest ended with 1" in problems[0]


@pytest.mark.parametrize("option", ["--setup-only", "--setup-plan"])
def test_test_whose_body_did_not_run_counts_as_lost(project: Path, option: str) -> None:
    (project / "pytest.ini").write_text(
        f"[pytest]\naddopts = {option}\n", encoding="utf-8"
    )
    results = [run_part(project, part) for part in (1, 2)]
    assert [code for code, _ in results] == [0, 0]
    records = [record for _, record in results]
    problems = find_problems(
        PASSED, SMALL_JOBS, records, expected_files(project), SMALL
    )
    assert any("did not run" in problem for problem in problems)


def test_failed_setup_counts_as_run_but_not_as_passed(project: Path) -> None:
    (project / "tests/test_brand_new.py").write_text(
        "import pytest\n"
        "@pytest.fixture\n"
        "def broken(): raise RuntimeError\n"
        "def test_new(broken): pass\n",
        encoding="utf-8",
    )
    results = [run_part(project, part) for part in (1, 2)]
    records = [record for _, record in results]
    problems = find_problems(
        PASSED, SMALL_JOBS, records, expected_files(project), SMALL
    )
    assert len(problems) == 1 and "pytest ended with 1" in problems[0]


def test_test_that_is_deselected_elsewhere_counts_as_lost(project: Path) -> None:
    (project / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n"
        "    items[:] = [i for i in items if 'test_slow' not in i.name]\n",
        encoding="utf-8",
    )
    records = [run_part(project, part)[1] for part in (1, 2)]
    problems = find_problems(
        PASSED, SMALL_JOBS, records, expected_files(project), SMALL
    )
    assert any("1 did not run" in problem for problem in problems)


def jobs() -> dict[str, str]:
    text = WORKFLOW.read_text(encoding="utf-8").split("\njobs:\n", 1)[1]
    entries = re.split(r"(?m)^  ([\w-]+):\n", text)
    return dict(zip(entries[1::2], entries[2::2], strict=True))


def test_workflow_runs_exactly_the_expected_parts() -> None:
    matrix = jobs()["tests"].split("        include:\n")[1].split("    steps:\n")[0]
    # Every line is one entry in this form, so no other form can add a part.
    assert len(matrix.splitlines()) == sum(PARTS.values())
    rows: list[Any] = re.findall(
        r"- \{ os: ([\w-]+), part: (\d+), parts: (\d+) \}\n", matrix
    )
    assert sorted((system, int(part), int(parts)) for system, part, parts in rows) == (
        sorted((s, part, n) for s, n in PARTS.items() for part in range(1, n + 1))
    )


def test_workflow_result_depends_on_everything_and_always_runs() -> None:
    result = jobs()["ci-result"]
    # A job that is skipped would count as passed on GitHub.
    assert re.findall(r"(?m)^    if: (.*)$", result) == ["always()"]
    # Also no step may have a condition of its own.
    assert len(re.findall(r"\bif:", result)) == 1
    assert "    needs: [checks, tests]\n" in result
    assert "CI_NEEDS: ${{ toJSON(needs) }}" in result
    assert "run: python scripts/ci_split.py records jobs.json\n" in result
    # The list of this attempt, not of an earlier one.
    assert "/runs/$GITHUB_RUN_ID/attempts/$GITHUB_RUN_ATTEMPT/jobs?" in result
    permissions = result.split("    permissions:\n")[1].split("    steps:\n")[0]
    assert permissions == "      contents: read\n      actions: read\n"
    assert (
        "    name: tests (${{ matrix.os }}, part ${{ matrix.part }} of "
        in (jobs()["tests"])
    )
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "continue-on-error" not in workflow


def test_workflow_keeps_the_required_names_and_runs_pytest_once_per_part() -> None:
    checks, tests = jobs()["checks"], jobs()["tests"]
    assert "        os: [ubuntu-latest, windows-latest, macos-latest]\n" in checks
    assert not re.search(r"(?m)^    name:", checks)
    assert "pytest" not in checks
    # Nothing here may select tests, such as a path, -k or --ignore.
    assert re.findall(r"(?m)^          (.*pytest.*(?:\n          -.*)*)$", tests) == [
        (
            "python -m pytest -p scripts.ci_split\n"
            "          --ci-system ${{ matrix.os }}\n"
            "          --ci-part ${{ matrix.part }}\n"
            "          --ci-parts ${{ matrix.parts }}\n"
            "          --ci-record tests-${{ matrix.os }}-${{ matrix.part }}.json"
        )
    ]
    assert tests.count("pytest") == 1
