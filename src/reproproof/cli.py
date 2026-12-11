import json
import platform
import shutil
from pathlib import Path
from typing import Annotated

import typer

from reproproof import __version__

app = typer.Typer(invoke_without_command=True, no_args_is_help=True)


def environment_facts() -> dict[str, str | bool]:
    return {
        "os": platform.system(),
        "architecture": platform.machine(),
        "python_version": platform.python_version(),
        "git": shutil.which("git") is not None,
        "docker": shutil.which("docker") is not None,
        "node": shutil.which("node") is not None,
    }


@app.callback()
def main(version: Annotated[bool, typer.Option("--version", is_eager=True)] = False) -> None:
    if version:
        typer.echo(__version__)
        raise typer.Exit()


@app.command()
def doctor() -> None:
    """Print details about the current environment."""
    facts = environment_facts()
    typer.echo(f"OS: {facts['os']}")
    typer.echo(f"CPU architecture: {facts['architecture']}")
    typer.echo(f"Python version: {facts['python_version']}")
    for tool in ("git", "docker", "node"):
        status = "found" if facts[tool] else "missing"
        typer.echo(f"{tool} on PATH: {status}")


@app.command()
def detect(output: Annotated[Path, typer.Option("--output", dir_okay=False)]) -> None:
    """Write details about the current environment as JSON."""
    try:
        output.write_text(json.dumps(environment_facts(), indent=2) + "\n", encoding="utf-8")
    except OSError as error:
        raise typer.BadParameter(str(error), param_hint="--output") from error
