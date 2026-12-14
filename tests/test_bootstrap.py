import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import bootstrap


@pytest.mark.parametrize("inside", [True, False])
def test_bootstrap_reuses_only_its_running_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, inside: bool
) -> None:
    environment = tmp_path / ".venv"
    environment.mkdir()
    interpreter = environment / "running-python"
    monkeypatch.setattr(
        bootstrap, "__file__", str(tmp_path / "scripts" / "bootstrap.py")
    )
    monkeypatch.setattr(sys, "prefix", str(environment if inside else tmp_path))
    monkeypatch.setattr(sys, "executable", str(interpreter))
    create = Mock()
    run = Mock()
    monkeypatch.setattr(bootstrap.venv, "create", create)
    monkeypatch.setattr(bootstrap.subprocess, "run", run)

    bootstrap.main([])

    if inside:
        create.assert_not_called()
        python = interpreter
    else:
        create.assert_called_once_with(environment, with_pip=True)
        python = environment / (
            "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
        )
    run.assert_called_once_with(
        [str(python), "-m", "pip", "install", "-e", ".[dev]"], cwd=tmp_path, check=True
    )


def test_locked_bootstrap_uses_only_the_ci_lock_for_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    environment = tmp_path / ".venv"
    environment.mkdir()
    interpreter = environment / "running-python"
    monkeypatch.setattr(bootstrap, "__file__", str(tmp_path / "scripts/bootstrap.py"))
    monkeypatch.setattr(sys, "prefix", str(environment))
    monkeypatch.setattr(sys, "executable", str(interpreter))
    run = Mock()
    monkeypatch.setattr(bootstrap.subprocess, "run", run)
    bootstrap.main(["--locked"])
    assert [call.args[0] for call in run.call_args_list] == [
        [
            str(interpreter),
            "-m",
            "pip",
            "install",
            "--require-hashes",
            "-r",
            "requirements-ci.txt",
        ],
        [
            str(interpreter),
            "-m",
            "pip",
            "install",
            "--no-index",
            "--no-build-isolation",
            "--no-deps",
            "-e",
            ".[dev]",
        ],
    ]
