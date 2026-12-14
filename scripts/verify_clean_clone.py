"""Run the locked bootstrap and offline checks in a disposable Git clone."""

import argparse
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from time import perf_counter
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = Path("clean-clone-report.json")
TAIL_LINES = 20
TAIL_CHARS = 6000
PROCESS_ENV = {
    "APPDATA",
    "COMSPEC",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LOCALAPPDATA",
    "PATH",
    "PATHEXT",
    "SSH_AUTH_SOCK",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USERPROFILE",
    "WINDIR",
    "XDG_CONFIG_HOME",
}
ENV_ASSIGNMENT = re.compile(r"(?m)^\s*(?:export\s+)?[A-Za-z_]\w*\s*=.*$")
SENSITIVE_ENV = re.compile(
    r"token|secret|password|passphrase|(?:api|private)[_-]?key", re.IGNORECASE
)
URL_CREDENTIALS = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/\s@]+@", re.IGNORECASE)
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
PYTHON_VERSION = re.compile(r"Python ([0-9]+\.[0-9]+\.[0-9]+(?:[a-z0-9]+)?)")
Runner = Callable[[list[str], Path], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class Step:
    name: str
    exit_code: int
    duration_seconds: float
    output_tail: str


def run_command(command: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    env = {
        key: value for key, value in os.environ.items() if key.upper() in PROCESS_ENV
    }
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_LFS_SKIP_SMUDGE="1",
        PIP_CONFIG_FILE=os.devnull,
        PIP_DISABLE_PIP_VERSION_CHECK="1",
        PYTHONNOUSERSITE="1",
    )
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def output_tail(output: str, source: str | None) -> str:
    if source:
        output = output.replace(source, "[clone source]")
    output = URL_CREDENTIALS.sub(r"\1[redacted]@", output)
    output = ENV_ASSIGNMENT.sub("[environment assignment redacted]", output)
    sensitive = {
        value
        for key, value in os.environ.items()
        if value and SENSITIVE_ENV.search(key)
    }
    for value in sorted(sensitive, key=len, reverse=True):
        output = output.replace(value, "[redacted]")
    return "\n".join(output.splitlines()[-TAIL_LINES:])[-TAIL_CHARS:]


def remove_workspace(workspace: Path) -> None:
    def retry(
        operation: Callable[[str], object], path: str, error: BaseException
    ) -> None:
        if not isinstance(error, PermissionError):
            raise error
        target = Path(path)
        if target.is_symlink() or target.is_junction():
            raise error
        target.chmod(target.stat().st_mode | stat.S_IWUSR)
        operation(path)

    shutil.rmtree(workspace, onexc=retry)


def verify_clone(
    source: str | None,
    branch: str,
    ref: str | None,
    *,
    runner: Runner = run_command,
    root: Path = ROOT,
) -> dict[str, Any]:
    steps: list[Step] = []
    commit = None
    python_version = platform.python_version()

    def run(
        name: str, command: list[str], cwd: Path, *, private_output: bool = False
    ) -> str | None:
        started = perf_counter()
        try:
            result = runner(command, cwd)
        except (OSError, subprocess.SubprocessError) as error:
            steps.append(Step(name, 1, perf_counter() - started, type(error).__name__))
            return None
        logs = output_tail(
            "\n".join(
                part
                for part in (None if private_output else result.stdout, result.stderr)
                if part
            ),
            source,
        )
        steps.append(Step(name, result.returncode, perf_counter() - started, logs))
        return (result.stdout or "").strip() if result.returncode == 0 else None

    def checks(workspace: Path) -> None:
        nonlocal source, commit, python_version
        clone = workspace / "clone"
        if source is None:
            source = run(
                "source",
                ["git", "remote", "get-url", "origin"],
                root,
                private_output=True,
            )
            if not source:
                if source == "":
                    last = steps[-1]
                    steps[-1] = Step(
                        last.name, 1, last.duration_seconds, "Origin URL is empty"
                    )
                return
        if (
            run(
                "clone",
                ["git", "clone", "--branch", branch, "--", source, str(clone)],
                root,
            )
            is None
        ):
            return
        if ref is not None:
            resolved = run(
                "resolve_ref",
                [
                    "git",
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    f"{ref}^{{commit}}",
                ],
                clone,
            )
            if resolved is None:
                return
            if not COMMIT.fullmatch(resolved):
                last = steps[-1]
                steps[-1] = Step(
                    last.name,
                    1,
                    last.duration_seconds,
                    "Git did not return a commit id",
                )
                return
            if (
                run("checkout", ["git", "checkout", "--detach", resolved], clone)
                is None
            ):
                return
        commit = run("commit", ["git", "rev-parse", "HEAD"], clone)
        if commit is None:
            return
        if not COMMIT.fullmatch(commit):
            last = steps[-1]
            steps[-1] = Step(
                last.name, 1, last.duration_seconds, "Git did not return a commit id"
            )
            commit = None
            return
        if (
            run(
                "bootstrap", [sys.executable, "scripts/bootstrap.py", "--locked"], clone
            )
            is None
        ):
            return
        python = (
            clone
            / ".venv"
            / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        )
        version = run("python_version", [str(python), "--version"], clone)
        if version is None:
            return
        match = PYTHON_VERSION.fullmatch(version)
        if match is None:
            last = steps[-1]
            steps[-1] = Step(
                last.name, 1, last.duration_seconds, "Unexpected Python version output"
            )
            return
        python_version = match[1]
        commands = (
            ("ruff", ["-m", "ruff", "check", "."]),
            ("mypy", ["-m", "mypy", "src", "tests", "scripts", "fixtures"]),
            ("golden_cases", ["scripts/check_golden_cases.py"]),
            ("pytest", ["-m", "pytest", "--basetemp", str(workspace / "pytest")]),
        )
        for name, arguments in commands:
            if run(name, [str(python), *arguments], clone) is None:
                return

    started = perf_counter()
    try:
        workspace = Path(tempfile.mkdtemp(prefix="s8-clean-clone-"))
    except OSError as error:
        steps.append(
            Step("workspace", 1, perf_counter() - started, type(error).__name__)
        )
    else:
        try:
            checks(workspace)
        finally:
            started = perf_counter()
            try:
                remove_workspace(workspace)
            except OSError as error:
                steps.append(
                    Step("cleanup", 1, perf_counter() - started, type(error).__name__)
                )
            else:
                steps.append(Step("cleanup", 0, perf_counter() - started, ""))
    return {
        "passed": bool(steps) and all(step.exit_code == 0 for step in steps),
        "commit": commit,
        "platform": {"os": platform.system(), "architecture": platform.machine()},
        "python_version": python_version,
        "steps": [asdict(step) for step in steps],
    }


def main(argv: list[str] | None = None, *, runner: Runner = run_command) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", help="Git URL or local repository path (default: origin)"
    )
    parser.add_argument(
        "--branch", default="main", help="branch to clone (default: main)"
    )
    parser.add_argument(
        "--ref", help="commit or ref to check out after cloning (default: branch HEAD)"
    )
    parser.add_argument(
        "--output", type=Path, default=DEFAULT_OUTPUT, help="JSON report path"
    )
    args = parser.parse_args(argv)
    if runner is run_command and shutil.which("git") is None:
        print("Git is not on PATH.", file=sys.stderr)
        return 1
    source = args.source
    if source and Path(source).exists():
        source = str(Path(source).resolve())
    report = verify_clone(source, args.branch, args.ref, runner=runner)
    try:
        args.output.write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
    except OSError:
        print("Could not write the clean-clone report.", file=sys.stderr)
        return 1
    if report["passed"]:
        print("Clean clone passed.")
    else:
        print("Clean clone failed. See the JSON report.", file=sys.stderr)
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
