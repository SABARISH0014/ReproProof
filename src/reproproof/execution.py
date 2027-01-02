"""Run an attempt in one disposable Linux container, by default a Python one."""

import os
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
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
    _remove_container,
    container_arguments,
)

Step = Literal["install", "build", "test", "oracle"]
InstallPolicy = Literal["wheel-only", "allow-source"]
STEP_OUTPUT_LIMIT = 256 * 1024
WORKDIR = "/work"
# Outside the project, so that nothing in it can change or shadow the file.
LIMITS_PATH = "/reproproof/limits.txt"
PROJECT_TMPFS = "/tmp:rw,exec,nosuid,nodev,size=512m,mode=1777"
CONTAINER_IDLE = "import sys, time; time.sleep(float(sys.argv[1]))"
ORACLE_LAUNCHER = """\
import os
import re
import subprocess
import sys
from pathlib import Path

script_launcher, child_launcher, *command = sys.argv[1:]
if re.fullmatch(r"python(?:3(?:\\.\\d+)?)?(?:\\.exe)?", Path(command[0]).name, re.I):
    position = 1
    while position < len(command) and command[position].startswith("-"):
        option = command[position]
        if option == "--":
            command.pop(position)
            break
        if option in ("-m", "-c", "-"):
            # These modes already inherit the container environment.
            position = len(command)
            break
        position += 2 if option in ("-W", "-X") else 1
    if position < len(command):
        command[position:position] = ["-c", script_launcher, child_launcher]
if os.name == "nt":
    raise SystemExit(subprocess.call(command))
os.execvp(command[0], command)
"""
ORACLE_CHILD = """\
import os
import runpy
import site
import sys

args = sys.argv[1:]
split = next((i for i, arg in enumerate(args) if not arg.startswith("-")), len(args))
flags = args[:split]
if "-I" in flags and not {"-c", "-m"}.intersection(flags) and split < len(args):
    # Keep isolated imports and add only the container's pip user site.
    sys.dont_write_bytecode = True
    site.addsitedir(site.getusersitepackages())
    sys.argv[:] = args[split:]
    runpy.run_path(sys.argv[0], run_name="__main__")
else:
    os.execv(sys.executable, [sys.executable, *args])
"""
ORACLE_PYTHON = """\
import runpy
import site
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

with NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as launcher:
    launcher.write(f"#!{sys.executable} -I\\n")
    launcher.write(sys.argv[1])
path = Path(launcher.name)
try:
    path.chmod(0o700)
    sys.executable = str(path)
    sys.argv[:] = sys.argv[2:]
    user_site = site.getusersitepackages()
    if user_site not in sys.path:
        site.addsitedir(user_site)
    if not sys.flags.safe_path:
        sys.path[0] = str(Path(sys.argv[0]).parent)
    runpy.run_path(sys.argv[0], run_name="__main__")
finally:
    path.unlink(missing_ok=True)
"""
USER_BASE = "/tmp/reproproof-user"
PROJECT_ENV = (
    "HOME=/tmp",
    "TMPDIR=/tmp",
    f"PYTHONUSERBASE={USER_BASE}",
    "PYTHONNOUSERSITE=",
    "PYTHONDONTWRITEBYTECODE=1",
    f"PATH={USER_BASE}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "PIP_CONFIG_FILE=/dev/null",
    "PIP_DISABLE_PIP_VERSION_CHECK=1",
    "PIP_NO_CACHE_DIR=1",
    "PYTEST_ADDOPTS=-o cache_dir=/tmp/reproproof-pytest-cache",
)
DAEMON_UNAVAILABLE = re.compile(
    rb"cannot connect to the docker daemon|is the docker daemon running|"
    rb"error during connect:.*(?:docker_engine|docker\.sock|docker daemon)",
    re.IGNORECASE,
)


def step_subprocess_executor(
    argv: Sequence[str], *, timeout: float, output_limit: int
) -> CommandResult:
    """Drain project output while retaining only the end of each stream."""
    return _capture_process(argv, timeout=timeout, output_limit=output_limit, tail=True)


def _python_step(
    step: Step, command: tuple[str, ...], install_policy: InstallPolicy
) -> tuple[str, ...]:
    if step == "install":
        if command[:4] != ("python", "-m", "pip", "install"):
            raise ValueError("Expected a pip install argument vector")
        binary = ("--only-binary=:all:",) if install_policy == "wheel-only" else ()
        return (*command[:4], "--user", *binary, *command[4:])
    return oracle_argv("python", command) if step == "oracle" else command


def _as_it_is(argv: tuple[str, ...], result: CommandResult) -> CommandResult:
    return result


@dataclass(frozen=True)
class Runtime:
    """What differs between the containers of two languages. The limits never differ."""

    # Waits in the container. The number of seconds follows as the last argument.
    program: str
    idle: tuple[str, ...]
    env: tuple[str, ...]
    # Turns the command of a step into the one that runs.
    prepare: Callable[[Step, tuple[str, ...], InstallPolicy], tuple[str, ...]]
    # Gets the prepared command and its result, before anything else reads the result.
    finish: Callable[[tuple[str, ...], CommandResult], CommandResult] = _as_it_is
    # What Docker prints if it cannot be reached.
    lost: re.Pattern[bytes] = DAEMON_UNAVAILABLE


PYTHON = Runtime(
    program="python",
    idle=("-I", "-B", "-c", CONTAINER_IDLE),
    env=PROJECT_ENV,
    prepare=_python_step,
)


def _invoke(
    executor: CommandExecutor,
    argv: Sequence[str],
    timeout: float,
    lost: re.Pattern[bytes] = DAEMON_UNAVAILABLE,
) -> CommandResult:
    if timeout <= 0:
        return CommandResult(None, interruption="timeout")
    try:
        result = executor(argv, timeout=timeout, output_limit=STEP_OUTPUT_LIMIT)
    except OSError:
        return CommandResult(
            None, stderr=b"Docker execution could not be started", startup_failed=True
        )
    if result.exit_code in (1, 125) and lost.search(result.stderr):
        return CommandResult(None, result.stdout, result.stderr, startup_failed=True)
    return result


def _unavailable(result: CommandResult) -> CommandResult:
    return CommandResult(
        None,
        result.stdout,
        result.stderr,
        result.interruption or "interrupted",
        result.startup_failed,
    )


@dataclass
class ProjectContainer:
    executor: CommandExecutor
    name: str
    startup: CommandResult
    cleanup_note: str = ""
    runtime: Runtime = PYTHON

    def _docker(self, argv: Sequence[str], timeout: float) -> CommandResult:
        return _invoke(self.executor, argv, timeout, self.runtime.lost)

    def inspect(self, command: Sequence[str], *, timeout: float) -> CommandResult:
        """Run a command of our own between two steps, without changing it."""
        if self.startup.exit_code != 0:
            return _unavailable(self.startup)
        return self._docker(("docker", "exec", self.name, *command), timeout)

    def run_step(
        self,
        step: Step,
        command: Sequence[str],
        *,
        timeout: float,
        install_policy: InstallPolicy = "wheel-only",
    ) -> CommandResult:
        if isinstance(command, str) or not command:
            raise ValueError("Expected a command argument vector")
        if timeout <= 0:
            return CommandResult(None, interruption="timeout")
        if self.startup.exit_code != 0:
            return _unavailable(self.startup)
        prepared = self.runtime.prepare(step, tuple(command), install_policy)
        started = monotonic()
        if step == "build":
            disconnected = self._docker(
                ("docker", "network", "disconnect", "bridge", self.name), timeout
            )
            if disconnected.exit_code != 0:
                return _unavailable(disconnected)
        result = self._docker(
            ("docker", "exec", self.name, *prepared),
            remaining_seconds(timeout, started, monotonic()),
        )
        result = self.runtime.finish(prepared, result)
        if step == "build" and result.exit_code == 0:
            connected = self._docker(
                ("docker", "network", "connect", "bridge", self.name),
                remaining_seconds(timeout, started, monotonic()),
            )
            if connected.exit_code != 0:
                return _unavailable(connected)
        return result


def remaining_seconds(limit: float, started: float, now: float) -> float:
    """Subtract elapsed time without rounding an absolute deadline."""
    return min(limit, limit - (now - started))


def oracle_argv(python: str, command: Sequence[str]) -> tuple[str, ...]:
    return (python, "-c", ORACLE_LAUNCHER, ORACLE_PYTHON, ORACLE_CHILD, *command)


@contextmanager
def _limits_arguments(limits: bytes | None) -> Iterator[tuple[str, ...]]:
    """Mount upper limits for pip, read-only. pip reads them in every step."""
    if limits is None:
        yield ()
        return
    with TemporaryDirectory(
        prefix="reproproof-limits-", ignore_cleanup_errors=True
    ) as folder:
        path = Path(folder).resolve() / "limits.txt"
        if any(char in str(path) for char in ',\r\n"'):
            raise ValueError("Temporary path is unsafe for a Docker mount")
        path.write_bytes(limits)
        path.chmod(0o644)
        yield (
            "--mount",
            f"type=bind,source={path},target={LIMITS_PATH},readonly",
            "--env",
            f"PIP_CONSTRAINT={LIMITS_PATH}",
        )


@contextmanager
def project_container(
    executor: CommandExecutor,
    image: str,
    target: TargetSpec,
    copy: AcquiredProject,
    *,
    timeout: float,
    lifetime: float,
    limits: bytes | None = None,
    runtime: Runtime = PYTHON,
) -> Iterator[ProjectContainer]:
    """Start a container for one run. `limits` holds upper limits for every pip call."""
    with (
        _limits_arguments(limits) as extra,
        _started_container(
            executor, image, target, copy, timeout, lifetime, extra, runtime
        ) as container,
    ):
        yield container


@contextmanager
def _started_container(
    executor: CommandExecutor,
    image: str,
    target: TargetSpec,
    copy: AcquiredProject,
    timeout: float,
    lifetime: float,
    extra: tuple[str, ...],
    runtime: Runtime,
) -> Iterator[ProjectContainer]:
    if len(image) > 256 or not PINNED_IMAGE.fullmatch(image):
        raise ValueError("Expected a digest-pinned image")
    if target.os != "linux" or target.cpu not in TARGET_CPUS:
        raise ValueError("Expected a supported Linux target")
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
    if chown is not None and uid == 0:
        # The container user must be able to build in the acquired copy.
        chown(path, 65532, gid or 65532, follow_symlinks=False)
        for entry in path.rglob("*"):
            chown(entry, 65532, gid or 65532, follow_symlinks=False)
    name = f"reproproof-step-{uuid4().hex}"
    argv = (
        *container_arguments(
            name, f"linux/{target.cpu}", "bridge", tmpfs=PROJECT_TMPFS
        ),
        "--detach",
        "--user",
        f"{uid or 65532}:{gid or 65532}",
        "--mount",
        f"type=bind,source={path},target={WORKDIR}",
        "--workdir",
        WORKDIR,
        *(arg for value in runtime.env for arg in ("--env", value)),
        *extra,
        "--entrypoint",
        runtime.program,
        image,
        *runtime.idle,
        str(lifetime),
    )
    started = False
    try:
        startup = _invoke(executor, argv, timeout, runtime.lost)
        started = startup.exit_code == 0
        container = ProjectContainer(executor, name, startup, runtime=runtime)
        yield container
        if timeout > 0:
            # Also after a lost connection, because Docker may have started it.
            container.cleanup_note = _remove_container(executor, name, started=started)
    except BaseException as error:
        _cleanup_before_raise(executor, name, error, started=started)
        raise
