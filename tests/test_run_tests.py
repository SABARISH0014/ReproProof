import subprocess
import sys
from pathlib import Path

import pytest

from scripts.run_tests import ROOT, main, project_files, run_all

GOOD = """import pytest

@pytest.mark.parametrize("value", ["a", "b::c", "ü"])
def test_values(value): pass

@pytest.mark.skip
def test_skipped(): pass

@pytest.mark.xfail
def test_known(): assert False
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / ".gitignore").write_text("__pycache__/\n.env*\n", encoding="utf-8")
    (root / "tests/test_good.py").write_text(GOOD, encoding="utf-8")
    (root / "tests/test_more.py").write_text("def test_1(): pass\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    return root


def run(project: Path, parts: int = 2) -> int:
    folder = project.parent / "logs"
    folder.mkdir()
    return run_all(project, folder, parts, 2)


def add(project: Path, text: str) -> None:
    (project / "tests/test_new.py").write_text(text, encoding="utf-8")


def test_total_is_the_total_of_a_normal_run(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    normal = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--color=no"],
        cwd=project,
        capture_output=True,
        encoding="utf-8",
        check=True,
    ).stdout
    assert "4 passed, 1 skipped, 1 xfailed in" in normal
    assert run(project, parts=3) == 0
    output = capsys.readouterr().out
    assert "Total: 4 passed, 1 skipped, 1 xfailed\n" in output
    assert "ran exactly once" in output


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("def test_new(): assert False\n", "pytest ended with 1"),
        (
            """import pytest
@pytest.fixture
def broken(): raise RuntimeError
def test_new(broken): pass
""",
            "pytest ended with 1",
        ),
        ("import os\ndef test_new(): os._exit(0)\n", "no record, pytest ended with 0"),
        ("import os\ndef test_new(): os._exit(7)\n", "no record, pytest ended with 7"),
        # The tests pass and the record is good, but the process ends badly.
        (
            "import atexit, os\ndef test_new(): atexit.register(os._exit, 9)\n",
            "pytest ended with 9",
        ),
        # The other way round: a test fails, but the process ends well.
        (
            """import atexit, os
def test_new():
    atexit.register(os._exit, 0)
    assert False
""",
            "1 failed or error",
        ),
        ("import missing_module\n", "pytest ended with 2"),
        ("", "files without a collected test: tests/test_new.py"),
        (
            """from pathlib import Path
def test_new(): Path('tests/left.txt').write_text('x')
""",
            "files changed during the run: tests/left.txt",
        ),
        (
            """from pathlib import Path
def test_new(): Path('pytest.ini').write_text('[pytest] ')
""",
            "files changed during the run: pytest.ini",
        ),
    ],
)
def test_bad_part_fails_the_run(
    project: Path, capsys: pytest.CaptureFixture[str], text: str, message: str
) -> None:
    add(project, text)
    assert run(project) == 1
    output = capsys.readouterr().out
    assert message in output
    assert "The run FAILED" in output
    assert "Total:" not in output


def test_failed_test_is_named(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add(project, "def test_new(): assert False\n")
    assert run(project) == 1
    output = capsys.readouterr().out
    assert "tests/test_new.py::test_new" in output
    assert "1 failed, 4 passed" in output


def test_test_with_an_error_is_named(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add(
        project,
        "import pytest\n@pytest.fixture\ndef broken(): raise RuntimeError\n"
        "def test_new(broken): pass\n",
    )
    assert run(project) == 1
    assert "tests/test_new.py::test_new" in capsys.readouterr().out


def test_lost_test_fails_the_run(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n"
        "    items[:] = [i for i in items if i.name != 'test_1']\n",
        encoding="utf-8",
    )
    assert run(project) == 1
    assert "1 did not run: tests/test_more.py::test_1" in capsys.readouterr().out


def test_other_order_in_each_part_loses_nothing(project: Path) -> None:
    (project / "conftest.py").write_text(
        "import os\n"
        "def pytest_generate_tests(metafunc):\n"
        "    if 'mixed' in metafunc.fixturenames:\n"
        "        first = os.environ['RUN_TESTS_PART'].startswith('1/')\n"
        "        metafunc.parametrize('mixed', 'abcd' if first else 'dcba')\n",
        encoding="utf-8",
    )
    add(project, "def test_new(mixed): pass\n")
    assert run(project) == 0


def test_folder_with_older_records_is_refused(tmp_path: Path) -> None:
    with pytest.raises(FileExistsError):
        main(["--folder", str(tmp_path)])


def test_folder_inside_the_project_is_refused() -> None:
    wanted = ROOT / "logs-of-a-test"
    with pytest.raises(ValueError, match="outside the project"):
        main(["--folder", str(wanted)])
    assert not wanted.exists()


def test_default_folder_inside_the_project_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(ROOT))
    before = set(ROOT.iterdir())
    with pytest.raises(ValueError, match="outside the project"):
        main([])
    assert set(ROOT.iterdir()) == before


def test_no_parts_is_no_success(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(project, parts=0) == 1
    assert "FAILED: no part ran" in capsys.readouterr().out


def test_file_behind_a_link_is_not_listed(project: Path) -> None:
    (project / ".gitignore").write_text("hidden/\n", encoding="utf-8")
    for folder in ("a", "hidden"):
        (project / folder).mkdir()
        (project / folder / "v.txt").write_text(folder, encoding="utf-8")
    subprocess.run(["git", "add", "a/v.txt"], cwd=project, check=True)
    assert "a/v.txt" in project_files(project)
    (project / "a/v.txt").unlink()
    (project / "a").rmdir()
    if sys.platform == "win32":
        # A junction needs no special right, unlike a symlink.
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", "a", "hidden"], cwd=project, check=True
        )
    else:
        (project / "a").symlink_to("hidden", target_is_directory=True)
    assert (project / "a/v.txt").read_text(encoding="utf-8") == "hidden"
    assert "a/v.txt" not in project_files(project)


def test_ignored_files_are_not_listed(project: Path) -> None:
    (project / ".env").write_text("made up", encoding="utf-8")
    (project / "ü.txt").write_text("new", encoding="utf-8")
    files = project_files(project)
    assert "ü.txt" in files and "tests/test_good.py" in files
    assert ".env" not in files
