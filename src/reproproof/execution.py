"""Run one planned command in a disposable Linux project copy."""

import os
import re
from collections.abc import Sequence
from typing import Literal
from uuid import uuid4

from reproproof.acquisition import AcquiredProject
from reproproof.contracts import TargetSpec
from reproproof.environment import (
    PINNED_IMAGE,
    TARGET_CPUS,
    CommandExecutor,
    CommandResult,
    _capture_process,
    _cleanup_before_raise,
    _kill_container,
    container_arguments,
)

Step = Literal["install", "build", "test"]
STEP_OUTPUT_LIMIT = 256 * 1024
DAEMON_UNAVAILABLE = re.compile(
    rb"cannot connect to the docker daemon|is the docker daemon running|"
    rb"error during connect:.*(?:docker_engine|docker\.sock|docker daemon)",
    re.IGNORECASE,
)
WORKDIR = "/work"
VENV_NAME = ".reproproof-venv"
# The probe uses the host interpreter; all project commands use a disposable venv.
STEP_SCRIPT = """\
import os
import sys
import venv
from pathlib import Path

directory = Path(".reproproof-venv")
if sys.argv[1] == "install" and not directory.exists():
    venv.create(directory, with_pip=True)
bin_dir = (directory / "bin").absolute()
temporary = (directory / "tmp").absolute()
temporary.mkdir(exist_ok=True)
os.environ["PATH"] = str(bin_dir) + os.pathsep + os.defpath
os.environ["HOME"] = "/tmp"
os.environ["TMPDIR"] = str(temporary)
os.environ["PIP_CONFIG_FILE"] = os.devnull
os.environ["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
os.environ["PIP_NO_CACHE_DIR"] = "1"
os.execvp(sys.argv[2], sys.argv[2:])
"""


def step_subprocess_executor(
    argv: Sequence[str], *, timeout: float, output_limit: int
) -> CommandResult:
    """Drain project output while retaining only the end of each stream."""
    return _capture_process(argv, timeout=timeout, output_limit=output_limit, tail=True)


def run_step(
    executor: CommandExecutor,
    image: str,
    target: TargetSpec,
    copy: AcquiredProject,
    step: Step,
    command: Sequence[str],
    *,
    timeout: float,
) -> CommandResult:
    if len(image) > 256 or not PINNED_IMAGE.fullmatch(image):
        raise ValueError("Expected a digest-pinned image")
    if target.os != "linux" or target.cpu not in TARGET_CPUS:
        raise ValueError("Expected a supported Linux target")
    if isinstance(command, str) or not command or timeout <= 0:
        raise ValueError("Expected a command argument vector and a positive timeout")
    path = copy.workspace
    if (
        not path.is_absolute()
        or path.is_symlink()
        or path.is_junction()
        or not path.is_dir()
    ):
        raise ValueError("Expected an acquired workspace")
    if any(char in str(path) for char in ',\r\n"'):
        raise ValueError("Workspace path is unsafe for a Docker mount")
    uid = getattr(os, "getuid", lambda: 0)()
    gid = getattr(os, "getgid", lambda: 0)()
    chown = getattr(os, "chown", None)
    if (
        chown is not None
        and uid == 0
        and step == "install"
        and not (path / VENV_NAME).exists()
    ):
        # The copy was acquired as root, but the container must be able to build in it.
        chown(path, 65532, gid or 65532, follow_symlinks=False)
        for entry in path.rglob("*"):
            chown(entry, 65532, gid or 65532, follow_symlinks=False)
    name = f"reproproof-step-{uuid4().hex}"
    argv = (
        *container_arguments(
            name, f"linux/{target.cpu}", "none" if step == "build" else "bridge"
        ),
        "--user",
        f"{uid or 65532}:{gid or 65532}",
        "--mount",
        f"type=bind,source={path},target={WORKDIR}",
        "--workdir",
        WORKDIR,
        "--entrypoint",
        "python",
        image,
        "-I",
        "-B",
        "-c",
        STEP_SCRIPT,
        step,
        *command,
    )
    try:
        result = executor(argv, timeout=timeout, output_limit=STEP_OUTPUT_LIMIT)
    except OSError:
        return CommandResult(
            None, stderr=b"Docker execution could not be started", startup_failed=True
        )
    except BaseException as error:
        _cleanup_before_raise(executor, name, error)
        raise
    if result.exit_code is None:
        suffix = _kill_container(executor, name).encode()
        return CommandResult(
            None,
            result.stdout,
            result.stderr + suffix,
            result.interruption,
            result.startup_failed,
        )
    if result.exit_code == 125 and DAEMON_UNAVAILABLE.search(result.stderr):
        return CommandResult(None, result.stdout, result.stderr, startup_failed=True)
    return result
