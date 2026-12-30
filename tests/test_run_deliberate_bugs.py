import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from scripts import run_deliberate_bugs
from scripts.run_deliberate_bugs import Bug, main, run_bugs

SOURCE = "def small(value):\r\n    return value < 3\r\n"
BUG = Bug(
    name="limit",
    file="src/reproproof/limits.py",
    old="def small(value):\n    return value < 3",
    new="def small(value):\n    return True",
    tests=["tests/test_limits.py"],
)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    (root / "tests").mkdir(parents=True)
    (root / "src/reproproof").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    (root / "src/reproproof/__init__.py").write_bytes(b"")
    (root / BUG.file).write_bytes(SOURCE.encode())
    (root / "tests/test_limits.py").write_text(
        "from reproproof.limits import small\n"
        "def test_small(): assert small(2)\n"
        "def test_large(): assert not small(4)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    return root


def run(project: Path, *bugs: Bug) -> int:
    folder = project.parent / "copies"
    folder.mkdir()
    return run_bugs(project, folder, bugs, 2)


def test_bug_is_caught_and_the_project_stays_as_it_was(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(project, BUG) == 0
    output = capsys.readouterr().out
    assert "caught: limit: tests.test_limits::test_large" in output
    assert "1 deliberate bugs: 1 caught, 0 missed, 0 invalid" in output
    assert (project / BUG.file).read_bytes() == SOURCE.encode()
    assert not list(project.parent.glob("copies/*/project"))


@pytest.mark.parametrize(
    ("bug", "result", "message"),
    [
        (
            replace(BUG, new="def small(value):\n    return value < 4"),
            "missed",
            "none failed",
        ),
        # Broken code is no caught bug: no test looked at the behaviour.
        (replace(BUG, new="def small(value:"), "invalid", "the bug is broken code"),
        (replace(BUG, old="missing"), "invalid", "occurs 0 times"),
        (replace(BUG, old="value"), "invalid", "occurs 2 times"),
        (replace(BUG, new=BUG.old), "invalid", "changes nothing"),
        (replace(BUG, file="../other.py"), "invalid", "not a source file"),
        (replace(BUG, file="tests/test_limits.py"), "invalid", "not a source file"),
    ],
)
def test_bug_that_proves_nothing_fails_the_run(
    project: Path,
    capsys: pytest.CaptureFixture[str],
    bug: Bug,
    result: str,
    message: str,
) -> None:
    assert run(project, BUG, bug) == 1
    output = capsys.readouterr().out
    assert f"{result}: limit: " in output and message in output
    assert "2 deliberate bugs: 1 caught" in output and f"1 {result}" in output


def test_broken_code_that_is_imported_late_is_not_caught(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "tests/test_limits.py").write_text(
        "def test_large():\n"
        "    from reproproof.limits import small\n"
        "    assert not small(4)\n",
        encoding="utf-8",
    )
    assert run(project, replace(BUG, new="def small(value):\n    return ((")) == 1
    assert "0 caught, 0 missed, 1 invalid" in capsys.readouterr().out


def test_broken_import_with_two_test_files_is_invalid(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Pytest ends with 1 here, as after a failed test, although no test ran.
    (project / "tests/test_other.py").write_text(
        "from reproproof.limits import small\ndef test_other(): assert small(1)\n",
        encoding="utf-8",
    )
    bug = replace(
        BUG,
        new=f"{BUG.old}\nundefined_name",
        tests=["tests/test_limits.py", "tests/test_other.py"],
    )
    assert run(project, bug) == 1
    log = project.parent / "copies/b0/pytest.log"
    assert "ERROR tests/test_limits.py" in log.read_text(encoding="utf-8")
    output = capsys.readouterr().out
    assert "pytest ended with 1" in output
    assert "0 caught, 0 missed, 1 invalid" in output


def test_bug_that_breaks_a_fixture_is_invalid(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "tests/test_limits.py").write_text(
        "import pytest\n"
        "from reproproof.limits import small\n"
        "@pytest.fixture\n"
        "def ready():\n"
        "    print('FAILED tests/made_up.py::test_x - x')\n"
        "    assert not small(4)\n"
        "def test_large(ready): pass\n",
        encoding="utf-8",
    )
    assert run(project, BUG) == 1
    assert "0 caught, 0 missed, 1 invalid" in capsys.readouterr().out


def test_printed_text_is_not_read_as_a_result(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # With -s the text of the project stands in the log like a line of pytest.
    (project / "pytest.ini").write_text("[pytest]\naddopts = -s\n", encoding="utf-8")
    (project / "tests/test_limits.py").write_text(
        "import pytest\n"
        "from reproproof.limits import small\n"
        "@pytest.fixture\n"
        "def ready():\n"
        "    print('\\nFAILED tests/test_limits.py::test_large - x')\n"
        "    assert not small(4)\n"
        "def test_large(ready): pass\n",
        encoding="utf-8",
    )
    assert run(project, BUG) == 1
    assert "0 caught, 0 missed, 1 invalid" in capsys.readouterr().out


def test_clean_run_that_only_prints_passed_stops_the_run(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "tests/test_limits.py").write_text(
        "import atexit, pytest\n"
        "from reproproof.limits import small\n"
        "def test_large():\n"
        "    atexit.register(print, 'unrelated counter: 1 passed')\n"
        "    if not small(4): pytest.skip('made up')\n"
        "    assert False\n",
        encoding="utf-8",
    )
    assert run(project, BUG) == 1
    assert "No bug was tried." in capsys.readouterr().out


def test_failed_test_whose_process_ends_well_is_not_missed(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "tests/test_limits.py").write_text(
        "import atexit, os\n"
        "from reproproof.limits import small\n"
        "def test_large():\n"
        "    atexit.register(os._exit, 0)\n"
        "    assert not small(4)\n",
        encoding="utf-8",
    )
    assert run(project, BUG) == 1
    assert "0 caught, 0 missed, 1 invalid" in capsys.readouterr().out


def test_test_path_outside_the_copy_is_refused(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    test = project / "tests/test_limits.py"
    test.write_text(
        "from pathlib import Path\n"
        "def test_large(): Path(__file__).with_name('left.txt').write_text('x')\n",
        encoding="utf-8",
    )
    assert run(project, replace(BUG, tests=[str(test)])) == 1
    assert "not a test file of the project" in capsys.readouterr().out
    assert not (project / "tests/left.txt").exists()


def test_bug_without_tests_is_refused(project: Path) -> None:
    assert run(project, replace(BUG, tests=[])) == 1


def test_skipped_tests_do_not_count_as_run(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "tests/test_limits.py").write_text(
        "import pytest\n"
        "from reproproof.limits import small\n"
        "@pytest.mark.skipif(small(4), reason='made up')\n"
        "def test_large(): pass\n",
        encoding="utf-8",
    )
    assert run(project, BUG) == 1
    assert "0 caught, 0 missed, 1 invalid" in capsys.readouterr().out


def test_copy_has_no_ignored_file_and_keeps_the_line_endings(project: Path) -> None:
    (project / ".gitignore").write_text("__pycache__/\n.env*\n", encoding="utf-8")
    (project / ".env").write_text("made up", encoding="utf-8")
    (project / "tests/test_limits.py").write_text(
        "from pathlib import Path\n"
        "def test_copy():\n"
        "    assert not Path('.env').exists()\n"
        "    text = Path('src/reproproof/limits.py').read_bytes()\n"
        "    assert text.count(b'\\r\\n') == text.count(b'\\n') == 2\n",
        encoding="utf-8",
    )
    # Not caught, because the bug changes neither of the two.
    assert run(project, BUG) == 1
    log = project.parent / "copies/b0/pytest.log"
    assert "1 passed" in log.read_text(encoding="utf-8")


def test_tests_that_fail_without_a_bug_stop_the_run(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "tests/test_limits.py").write_text(
        "def test_large(): assert False\n", encoding="utf-8"
    )
    assert run(project, BUG) == 1
    output = capsys.readouterr().out
    assert "fails without a bug: tests.test_limits::test_large" in output
    assert "No bug was tried." in output


def test_other_code_than_the_copy_is_refused(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Without the package in the copy, Python would import the installed one.
    (project / "src/reproproof/__init__.py").unlink()
    (project / BUG.file).unlink()
    (project / "tests/test_limits.py").write_text(
        "def test_large(): pass\n", encoding="utf-8"
    )
    assert run(project, BUG) == 1
    assert "the tests would use other code" in capsys.readouterr().out


def test_tests_that_never_end_are_not_caught(
    project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_deliberate_bugs, "SECONDS", 15)
    assert run(project, replace(BUG, new="def small(value):\n    while 1: pass")) == 1
    output = capsys.readouterr().out
    assert "did not end within 15 seconds" in output
    assert "0 caught, 0 missed, 1 invalid" in output


def test_empty_list_is_no_success(project: Path) -> None:
    assert run(project) == 1


def test_command_reads_the_list(
    project: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(run_deliberate_bugs, "ROOT", project)
    listed = tmp_path / "bugs.json"
    listed.write_text(json.dumps([vars(BUG)]), encoding="utf-8")
    folder = str(tmp_path / "copies")
    assert main([str(listed), "--folder", folder]) == 0
    with pytest.raises(FileExistsError):
        main([str(listed), "--folder", folder])
