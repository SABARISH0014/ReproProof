import json
import platform
from pathlib import Path

import pytest
from typer.testing import CliRunner

from reproproof import cli

runner = CliRunner()


@pytest.fixture
def mock_path(monkeypatch: pytest.MonkeyPatch) -> None:
    def which(command: str) -> str | None:
        return command if command in {"git", "node"} else None

    monkeypatch.setattr(cli.shutil, "which", which)


def test_version() -> None:
    result = runner.invoke(cli.app, ["--version"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "0.0.1"


def test_doctor(mock_path: None) -> None:
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        f"OS: {platform.system()}",
        f"CPU architecture: {platform.machine()}",
        f"Python version: {platform.python_version()}",
        "git on PATH: found",
        "docker on PATH: missing",
        "node on PATH: found",
    ]


def test_detect(tmp_path: Path, mock_path: None) -> None:
    output = tmp_path / "environment facts.json"
    result = runner.invoke(cli.app, ["detect", "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert json.loads(output.read_text(encoding="utf-8")) == {
        "os": platform.system(),
        "architecture": platform.machine(),
        "python_version": platform.python_version(),
        "git": True,
        "docker": False,
        "node": True,
    }
