"""The check before every batch. One "not ok" means that nothing may start.

It sends no AI request, downloads no package and repairs nothing by itself. No line
shows an address, a path or a text from outside.
"""

import shutil
import socket
import ssl
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from typing import Any, Self
from uuid import uuid4

from reproproof.ai_http import tls_context
from reproproof.connection import Ipv4Fallbacks, _attempt
from reproproof.environment import (
    CommandExecutor,
    CommandResult,
    _remove_unclear,
    container_arguments,
)
from reproproof.python_index import IndexErrorResponse, PyPIClient
from scripts.comparison.cases import ComparisonCase, FixedLoader
from scripts.comparison.private import Stop

INDEX_HOSTS = ("pypi.org", "files.pythonhosted.org")
CONNECTION_SECONDS = 5.0
INDEX_SECONDS = 10.0
DOCKER_SECONDS = 5.0
CONTAINER_SECONDS = 20.0
# The two clocks of the system differ by less than this without any sleep.
SLEPT_SECONDS = 1.0
# A busy computer can delay the thread a little, but not this long.
PAUSED_SECONDS = 20.0
FREE_BYTES = 10 * 1000**3
# Every container of this project has a name with this start.
OUR_CONTAINERS = "reproproof-"
KINDS = (("IPv4", socket.AF_INET), ("IPv6", socket.AF_INET6))
# With the certificates of pip, as in a real install. A HEAD request loads no file.
ONLINE = """\
import ssl
from http.client import HTTPSConnection
from pip._vendor import certifi
context = ssl.create_default_context(cafile=certifi.where())
for host, path in (("pypi.org", "/simple/pip/"), ("files.pythonhosted.org", "/")):
    connection = HTTPSConnection(host, timeout=8, context=context)
    connection.request("HEAD", path)
    status = connection.getresponse().status
    if host == "pypi.org" and status != 200:
        raise SystemExit(1)
print("online")
"""
MACHINE = "import platform; print(platform.machine())"
MACHINES = {"arm64": b"aarch64", "ppc64le": b"ppc64le"}


@dataclass(frozen=True)
class Line:
    name: str
    ok: bool
    # Only our own fixed words and seconds.
    note: str = ""

    def text(self) -> str:
        note = f" ({self.note})" if self.note else ""
        return f"{self.name}: {'ok' if self.ok else 'not ok'}{note}"


class Computer:
    """What only the system knows. Tests replace it."""

    def on_power(self) -> bool:
        """Whether the power supply is connected. Unknown counts as no."""
        if sys.platform != "win32":
            return False
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [
                ("line", ctypes.c_ubyte),
                ("battery", ctypes.c_ubyte),
                ("percent", ctypes.c_ubyte),
                ("saver", ctypes.c_ubyte),
                ("seconds", ctypes.c_ulong),
                ("full_seconds", ctypes.c_ulong),
            ]

        status = Status()
        found = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status))
        return bool(found) and status.line == 1

    def stay_awake(self, wanted: bool) -> bool:
        """Ask the system not to sleep until this program ends, or take it back."""
        if sys.platform != "win32":
            return False
        import ctypes

        continuous, system_required = 0x80000000, 0x00000001
        state = continuous | (system_required if wanted else 0)
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(state))

    def asleep_seconds(self) -> float:
        """How long the system has slept since its start. Only differences matter."""
        if sys.platform != "win32":
            return 0.0
        import ctypes

        kernel = ctypes.windll.kernel32
        kernel.GetTickCount64.restype = ctypes.c_ulonglong
        awake_time = ctypes.c_ulonglong()
        # The first clock goes on during sleep, the second one stands still.
        kernel.QueryUnbiasedInterruptTime(ctypes.byref(awake_time))
        return float(kernel.GetTickCount64() / 1_000 - awake_time.value / 10_000_000)

    def free_bytes(self, path: Path) -> int:
        return shutil.disk_usage(path).free


Resolve = Callable[..., Sequence[tuple[Any, ...]]]


@dataclass
class Checker:
    """All checks, with everything from outside as a replaceable part."""

    executor: CommandExecutor
    computer: Computer
    resolve: Resolve = socket.getaddrinfo
    attempt: Callable[..., Any] = _attempt
    index: Callable[[Callable[[str, float], None]], Any] = PyPIClient
    now: Callable[[], float] = monotonic

    # The connection

    def connection(self, ai_host: str) -> list[Line]:
        """Open TLS to each host over IPv4 and IPv6, as the program would do first."""
        lines = []
        for host in (*INDEX_HOSTS, ai_host):
            begun = self.now()
            try:
                found = self.resolve(host, 443, 0, socket.SOCK_STREAM)
            except OSError:
                lines.append(Line(f"Connection to {host}", False, "no address found"))
                continue
            if self.now() - begun >= CONNECTION_SECONDS:
                lines.append(Line(f"Connection to {host}", False, "names are slow"))
                continue
            for kind, family in KINDS:
                address = next((item for item in found if item[0] == family), None)
                lines.append(self._one(f"{kind} to {host}", kind, host, address))
        return lines

    def _one(
        self, name: str, kind: str, host: str, address: tuple[Any, ...] | None
    ) -> Line:
        if address is None:
            # Without an IPv6 address the program loses no time. It needs IPv4.
            return Line(name, kind == "IPv6", f"no {kind} address")
        begun = self.now()
        try:
            self.attempt(address, host, tls_context(), CONNECTION_SECONDS).close()
        except ssl.SSLCertVerificationError:
            return Line(name, False, "wrong certificate")
        except OSError:
            return Line(name, False, "no answer")
        seconds = self.now() - begun
        return Line(name, seconds < CONNECTION_SECONDS, f"{seconds:.1f} s")

    def package_index(self) -> Line:
        """Ask the client directly, because a job would hide a first failure."""
        name, begun, fallbacks = "Package index", self.now(), Ipv4Fallbacks()
        try:
            self.index(fallbacks.note).releases("pip", timeout=INDEX_SECONDS)
        except (IndexErrorResponse, OSError):
            return Line(name, False, "no usable answer")
        if fallbacks.record():
            return Line(name, False, "IPv4 had to replace IPv6")
        seconds = self.now() - begun
        return Line(name, seconds < INDEX_SECONDS, f"{seconds:.1f} s")

    # Docker

    def _docker(self, *arguments: str, seconds: float = DOCKER_SECONDS) -> bytes | None:
        """Return the output of a command that worked, or None."""
        try:
            result = self.executor(
                ("docker", *arguments), timeout=seconds, output_limit=64 * 1024
            )
        except OSError:
            return None
        return result.stdout.strip() if result.exit_code == 0 else None

    def docker_answers(self) -> Line:
        found = self._docker("version", "--format", "{{.Server.Os}}")
        return Line("Docker answers", found == b"linux")

    def no_container_left(self) -> Line:
        listed = self._docker(
            "ps",
            "--all",
            "--filter",
            f"name={OUR_CONTAINERS}",
            "--format",
            "{{.Names}}",
        )
        name = "No container of ours is left"
        if listed is None:
            return Line(name, False, "Docker did not answer")
        return Line(name, not listed, "some are still there" if listed else "")

    def images(self, cases: Sequence[ComparisonCase]) -> list[Line]:
        lines = []
        for image, cpu in _images(cases):
            found = self._docker(
                "image", "inspect", "--format", "{{.Architecture}}", image
            )
            lines.append(Line(f"Image for {cpu}", found == cpu.encode()))
        return lines

    def containers(self, cases: Sequence[ComparisonCase]) -> list[Line]:
        """Start each image once. The arm64 one also asks the package index."""
        lines = []
        for image, cpu in _images(cases):
            found = self._container(image, cpu, "none", MACHINE)
            lines.append(Line(f"Container for {cpu} starts", found == MACHINES[cpu]))
            if cpu == "arm64":
                found = self._container(image, cpu, "bridge", ONLINE)
                lines.append(
                    Line("Container reaches the package index", found == b"online")
                )
        return lines

    def _container(self, image: str, cpu: str, network: Any, code: str) -> bytes | None:
        name = f"{OUR_CONTAINERS}check-{uuid4().hex}"
        argv = (
            *container_arguments(name, f"linux/{cpu}", network),
            *("--user", "65532:65532", "--entrypoint", "python"),
            *(image, "-I", "-B", "-c", code),
        )
        result = CommandResult(None)
        try:
            result = self.executor(argv, timeout=CONTAINER_SECONDS, output_limit=4096)
        except OSError:
            return None
        finally:
            if result.exit_code in (None, 125):
                # Only the client was stopped, or Docker itself failed. The container
                # may still be there.
                _remove_unclear(self.executor, name)
        return result.stdout.strip() if result.exit_code == 0 else None

    def docker(self, cases: Sequence[ComparisonCase]) -> list[Line]:
        lines = [self.docker_answers()]
        if not lines[0].ok:
            return lines
        lines += [self.no_container_left(), *self.images(cases)]
        if all(line.ok for line in lines):
            # A missing image must not start a download, so this comes after the images.
            lines += self.containers(cases)
            after = self.no_container_left()
            lines.append(Line("Containers are removed again", after.ok, after.note))
        return lines

    # Files and computer

    def files(
        self, load: Callable[[], list[ComparisonCase]], fixed: FixedLoader
    ) -> list[Line]:
        try:
            cases = load()
        except Stop:
            return [Line("Files of the cases", False)]
        lines = [Line("Files of the cases", True)]
        try:
            for case in cases:
                fixed(case.id)
        except Stop:
            return [*lines, Line("Limits and index data", False)]
        return [*lines, Line("Limits and index data", True)]

    def machine(self, output: Path) -> list[Line]:
        # Docker normally keeps its data on the drive of the user's folder.
        free = min(map(self.computer.free_bytes, (output, Path.home())))
        return [
            Line("Power supply is connected", self.computer.on_power()),
            Line("At least 10 GB are free", free >= FREE_BYTES),
            Line("No sleep mode while a command runs", self.computer.stay_awake(True)),
        ]

    # Together

    def around_job(self, ai_host: str, cases: Sequence[ComparisonCase]) -> list[Line]:
        """The short check directly before and after a job.

        It also starts containers. The network can fail only for them, and an install
        that ran out of time would then look like a failed try.
        """
        lines = [*self.connection(ai_host), self.docker_answers()]
        if not lines[-1].ok:
            return lines
        left = self.no_container_left()
        # A failed job can leave a container. The network of a new one still counts.
        return [*lines, left, *self.containers(cases)]

    def all(
        self,
        ai_host: str,
        output: Path,
        load: Callable[[], list[ComparisonCase]],
        fixed: FixedLoader,
    ) -> list[Line]:
        lines = self.machine(output) + self.files(load, fixed)
        if not all(line.ok for line in lines if line.name == "Files of the cases"):
            # The images to start are named in these files.
            return lines
        return [
            *lines,
            *self.connection(ai_host),
            self.package_index(),
            *self.docker(load()),
        ]


class SleepWatch:
    """Notice whether the computer slept while a job ran.

    The clocks of the system show normal sleep. A thread that wakes up every second also
    shows the newer kind, in which the system only pauses its programs.
    """

    def __init__(
        self,
        computer: Computer,
        now: Callable[[], float] = monotonic,
        every: float = 1.0,
    ) -> None:
        self._computer, self._now, self._every = computer, now, every
        self._done = Event()
        self._longest = 0.0
        self.seconds = 0.0

    def _beat(self) -> None:
        last = self._now()
        ended = False
        while not ended:
            ended = self._done.wait(self._every)
            now = self._now()
            self._longest = max(self._longest, now - last)
            last = now

    def __enter__(self) -> Self:
        self._begun = self._computer.asleep_seconds()
        self._thread = Thread(target=self._beat, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._done.set()
        self._thread.join()
        by_clock = self._computer.asleep_seconds() - self._begun
        paused = self._longest if self._longest >= PAUSED_SECONDS else 0.0
        self.seconds = max(by_clock, paused)

    @property
    def slept(self) -> bool:
        return self.seconds >= SLEPT_SECONDS


def _images(cases: Sequence[ComparisonCase]) -> list[tuple[str, str]]:
    return list(dict.fromkeys((case.image, case.target.cpu) for case in cases))


@contextmanager
def awake(computer: Computer) -> Iterator[None]:
    computer.stay_awake(True)
    try:
        yield
    finally:
        computer.stay_awake(False)
