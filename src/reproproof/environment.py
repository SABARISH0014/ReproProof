"""Offline-capable Linux environment probes for pinned images, by default of Python."""

import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from threading import Event, Lock, Thread
from typing import Any, BinaryIO, Literal, Protocol
from uuid import uuid4

from pydantic import ValidationError

from reproproof.contracts import (
    EnvironmentProfile,
    EvidenceRef,
    ObservedTarget,
    TargetSpec,
)
from reproproof.credential_patterns import contains_credentials

OUTPUT_LIMIT = 16 * 1024
TIMEOUT = 30.0
CLEANUP_TIMEOUT = 5.0
# After an unclear start a cleanup makes two tries, so it ends after 5 + 2 + 5 seconds.
CLEANUP_PAUSE = 2.0
CLEANUP_COMMAND = ("docker", "rm", "--force")
# Only names that we made ourselves: a kind and 32 random hex digits.
OUR_CONTAINER = re.compile(r"reproproof-[a-z]+-[0-9a-f]{32}\Z")
# Both texts of Docker, the old and the new one, and a third one for a TCP connection.
DOCKER_LOST = re.compile(
    rb"^(?:docker: )?(?:cannot connect to the docker daemon"
    rb"|failed to connect to the docker api|error during connect:)",
    re.IGNORECASE | re.MULTILINE,
)
# Docker answered, and it will always say this about the image on this computer.
DOCKER_REFUSED = re.compile(
    rb"no such image|unable to find image|no match for platform|unsupported platform"
    rb"|(?:match|provide) the specified platform|invalid platform|unknown flag",
    re.IGNORECASE,
)
REFERENCE_LIMIT = 4096
STDERR_LIMIT = 512
REPOSITORY_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
PINNED_IMAGE = re.compile(
    rf"(?:{REPOSITORY_COMPONENT}:[0-9]+/)?"
    rf"{REPOSITORY_COMPONENT}(?:/{REPOSITORY_COMPONENT})*@sha256:[0-9a-f]{{64}}\Z"
)
TARGET_CPUS = frozenset({"arm64", "amd64", "ppc64le", "riscv64", "s390x"})
CPU = {
    "aarch64": "arm64",
    "arm64": "arm64",
    "x86_64": "amd64",
    "amd64": "amd64",
    "ppc64le": "ppc64le",
    "s390x": "s390x",
    "riscv64": "riscv64",
    "armv7l": "arm/v7",
    "armv7": "arm/v7",
    "arm/v7": "arm/v7",
    "i386": "386",
    "i686": "386",
    "386": "386",
}
ARCHITECTURE = re.compile(
    r"(?<![a-z0-9])(?:"
    + "|".join(sorted(CPU, key=len, reverse=True))
    + r")(?![a-z0-9])"
)
OS = {"linux": "linux", "darwin": "macos", "windows": "windows"}
SOABI = re.compile(r"(?:cpython-|pypy)[a-z0-9][a-z0-9._-]{0,119}\Z")
Interruption = Literal["timeout", "output limit", "interrupted", "read failure"]

CONTAINER_PROBE = """\
import json
import platform
import struct
import sys
import sysconfig

uname = platform.uname()
libc_name, libc_version = platform.libc_ver()
print(json.dumps({
    "machine": platform.machine(),
    "uname": {
        "system": uname.system, "release": uname.release,
        "version": uname.version, "machine": uname.machine,
    },
    "implementation": sys.implementation.name,
    "version_info": list(sys.version_info),
    "soabi": sysconfig.get_config_var("SOABI"),
    "ext_suffix": sysconfig.get_config_var("EXT_SUFFIX"),
    "libc": {"name": libc_name, "version": libc_version},
    "pointer_bits": struct.calcsize("P") * 8,
    "platform_tags": [sysconfig.get_platform().replace("-", "_").replace(".", "_")],
}))
"""


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    stdout: bytes = b""
    stderr: bytes = b""
    interruption: Interruption | None = None
    startup_failed: bool = False


class CommandExecutor(Protocol):
    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult: ...


def subprocess_executor(
    argv: Sequence[str], *, timeout: float, output_limit: int
) -> CommandResult:
    """Capture both streams with a shared byte budget and a bounded wait."""
    return _capture_process(
        argv, timeout=timeout, output_limit=output_limit, tail=False
    )


def _capture_process(
    argv: Sequence[str],
    *,
    timeout: float,
    output_limit: int,
    tail: bool,
    cancelled: Event | None = None,
) -> CommandResult:
    if isinstance(argv, str) or not argv or timeout <= 0 or output_limit <= 0:
        raise ValueError("Expected an argument vector and positive execution limits")
    ended, overflow, read_failed = Event(), Event(), Event()
    lock = Lock()
    stdout, stderr = bytearray(), bytearray()

    def drain(stream: BinaryIO, destination: bytearray) -> None:
        try:
            with stream:
                while chunk := os.read(stream.fileno(), 4096):
                    with lock:
                        if tail:
                            excess = len(destination) + len(chunk) - output_limit
                            if excess > 0:
                                removed = min(excess, len(destination))
                                del destination[:removed]
                                chunk = chunk[excess - removed :]
                            destination.extend(chunk)
                            continue
                        available = output_limit - len(stdout) - len(stderr)
                        destination.extend(chunk[:available])
                        if len(chunk) > available:
                            overflow.set()
                            ended.set()
                            return
        except OSError:
            read_failed.set()
            ended.set()

    deadline = time.monotonic() + timeout
    process = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
    )
    assert process.stdout is not None and process.stderr is not None
    readers = (
        Thread(target=drain, args=(process.stdout, stdout), daemon=True),
        Thread(target=drain, args=(process.stderr, stderr), daemon=True),
    )
    for reader in readers:
        reader.start()

    interruption: Interruption | None = None
    try:
        while (
            process.poll() is None
            and not ended.is_set()
            and time.monotonic() < deadline
        ):
            if cancelled is not None and cancelled.is_set():
                raise KeyboardInterrupt
            ended.wait(min(0.02, max(0.0, deadline - time.monotonic())))
        code = process.poll()
        if read_failed.is_set():
            interruption = "read failure"
        elif code is None:
            interruption = "output limit" if overflow.is_set() else "timeout"
        else:
            for reader in readers:
                reader.join(max(0.0, deadline - time.monotonic()))
            if read_failed.is_set():
                interruption = "read failure"
            elif any(reader.is_alive() for reader in readers):
                interruption = "timeout"
            elif overflow.is_set():
                interruption = "output limit"
            elif code < 0 or 128 < code <= 192 or code == 0xC000013A:
                interruption = "interrupted"
    finally:
        if process.poll() is None:
            try:
                process.kill()
                process.wait(
                    timeout=max(0.0, deadline - time.monotonic())
                    if tail
                    else CLEANUP_TIMEOUT
                )
            except (OSError, subprocess.TimeoutExpired):
                interruption = interruption or "interrupted"

    with lock:
        return CommandResult(
            None if interruption else process.returncode,
            bytes(stdout),
            bytes(stderr),
            interruption,
        )


class ProbeUnavailable(RuntimeError):
    """An execution attempt produced no usable environment observation."""

    outcome = "unavailable"

    def __init__(
        self,
        reason: str,
        profile: EnvironmentProfile,
        exit_code: int | None,
        *,
        outage: bool = False,
        late: bool = False,
    ) -> None:
        super().__init__(reason)
        # Docker itself did not answer. Every other reason would come back.
        self.outage = outage
        # It did not answer in the time that we gave it, which can be too short.
        self.late = late
        self.profile = profile
        self.exit_code = exit_code


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def _decode_probe(stdout: bytes) -> dict[str, Any]:
    if len(stdout) > OUTPUT_LIMIT:
        raise ValueError("Probe output exceeds the size limit")
    data = json.loads(
        stdout.decode("utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_invalid_constant,
    )
    if not isinstance(data, dict):
        raise TypeError("Expected one probe JSON object")
    return data


def _field[T](data: dict[str, Any], key: str, expected: type[T]) -> T | None:
    value = data.get(key)
    if value is not None and type(value) is not expected:
        raise ValueError(f"Invalid probe field {key}")
    return value


def _string(data: dict[str, Any], key: str) -> str:
    value = _field(data, key, str)
    if not value or not value.isprintable() or len(value) > 160:
        return "unknown"
    return str(value)


def _architecture_disagrees(value: str, cpu: str) -> bool:
    return cpu != "unknown" and any(
        CPU[match[0]] != cpu for match in ARCHITECTURE.finditer(value)
    )


def _facts(stdout: bytes) -> tuple[ObservedTarget, dict[str, object], tuple[str, ...]]:
    data = _decode_probe(stdout)
    uname = _field(data, "uname", dict) or {}
    libc = _field(data, "libc", dict) or {}
    version = _field(data, "version_info", list)
    if version is not None and (
        not 2 <= len(version) <= 5
        or any(type(part) is not int or not 0 <= part <= 999 for part in version[:3])
        or (
            len(version) >= 4
            and version[3] not in ("alpha", "beta", "candidate", "final")
        )
        or (
            len(version) == 5
            and (type(version[4]) is not int or not 0 <= version[4] <= 999)
        )
    ):
        raise ValueError("Invalid probe version_info")
    implementation = _string(data, "implementation").lower()
    runtime = "unknown"
    if implementation == "cpython" and version and version[0] == 3:
        runtime = f"python {version[0]}.{version[1]}"
    abi = _string(data, "soabi").lower()
    tags = _field(data, "platform_tags", list) or []
    if any(type(tag) is not str for tag in tags):
        raise ValueError("Invalid probe platform_tags")
    pointer_bits = _field(data, "pointer_bits", int)
    cpu = CPU.get(_string(data, "machine").lower(), "unknown")
    issues: list[str] = []
    if SOABI.fullmatch(abi):
        parts = abi.split("-", 2)
        if len(parts) == 3 and _architecture_disagrees(parts[2], cpu):
            issues.append("SOABI architecture disagrees with observed CPU")
            abi = "unknown"
        elif len(abi) > 64:
            abi = "unknown"
    else:
        abi = "unknown"
    if any(_architecture_disagrees(tag.lower(), cpu) for tag in tags):
        issues.append("Platform tag architecture disagrees with observed CPU")
        tags = ["unknown"]
    observed = ObservedTarget(
        os=OS.get(_string(uname, "system").lower(), "unknown"),
        cpu=cpu,
        runtime=runtime,
        abi=abi,
    )
    details: dict[str, object] = {
        "uname": {
            key: _string(uname, key)
            for key in ("system", "release", "version", "machine")
        },
        "implementation": implementation,
        "version_info": version if version is not None else "unknown",
        "ext_suffix": _string(data, "ext_suffix"),
        "libc": {key: _string(libc, key) for key in ("name", "version")},
        "pointer_bits": pointer_bits if pointer_bits in (32, 64) else "unknown",
        "platform_tags": [
            tag for tag in tags[:8] if tag.isprintable() and len(tag) <= 80
        ],
    }
    return observed, details, tuple(issues)


@dataclass(frozen=True)
class Probe:
    """A program that describes its container, and the function that reads its answer."""

    program: str
    arguments: tuple[str, ...]
    facts: Callable[[bytes], tuple[ObservedTarget, dict[str, object], tuple[str, ...]]]


PYTHON_PROBE = Probe("python", ("-I", "-B", "-c", CONTAINER_PROBE), _facts)


def _daemon_host(executor: CommandExecutor) -> dict[str, str]:
    unknown = {"os": "unknown", "cpu": "unknown"}
    try:
        result = executor(
            ("docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"),
            timeout=TIMEOUT,
            output_limit=OUTPUT_LIMIT,
        )
        if result.exit_code != 0 or len(result.stdout) > OUTPUT_LIMIT:
            return unknown
        system, slash, machine = (
            result.stdout.decode("ascii").strip().lower().partition("/")
        )
    except (OSError, UnicodeError):
        return unknown
    if not slash:
        return unknown
    return {"os": OS.get(system, "unknown"), "cpu": CPU.get(machine, "unknown")}


def _reference(base: dict[str, object], details: dict[str, object]) -> str:
    data = dict(base)
    for key, value in details.items():
        if len(json.dumps({**data, key: value}, ensure_ascii=False)) <= REFERENCE_LIMIT:
            data[key] = value
    return json.dumps(data, ensure_ascii=False)


def _diagnosed(reason: str, stderr: str) -> str:
    if contains_credentials(stderr):
        return reason
    printable = "".join(
        " " if char.isspace() else char
        for char in stderr
        if char.isprintable() or char.isspace()
    )
    compact = " ".join(printable.split())
    if not compact or contains_credentials(compact):
        return reason
    return f"{reason}: {compact[-STDERR_LIMIT:]}"


def is_cleanup(argv: Sequence[str]) -> bool:
    """Tell whether a command removes a container.

    It has its own time limit, and the end of the job does not stop it.
    """
    return tuple(argv[:3]) == CLEANUP_COMMAND


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _remove_container(
    executor: CommandExecutor, container: str, *, started: bool = False
) -> str:
    """Remove our container, also one that was created but does not run.

    `started` says that Docker confirmed the start. Then one try is enough: a missing
    container ended by itself, and one that stays ends at its own time limit. More time
    here could make a finished run too late. After an unclear start Docker may still be
    creating the container, and one that never ran has no time limit, so a first try
    without success is repeated.
    """
    if not OUR_CONTAINER.fullmatch(container):
        raise ValueError("Expected the name of a container of this program")
    note = ""
    for final in (True,) if started else (False, True):
        if final and not started:
            _pause(CLEANUP_PAUSE)
        try:
            result = executor(
                (*CLEANUP_COMMAND, container),
                timeout=CLEANUP_TIMEOUT,
                output_limit=OUTPUT_LIMIT,
            )
        except OSError:
            note = "; Docker cleanup could not be started"
            continue
        note = "; Docker cleanup was not confirmed"
        # Docker prints the name of a removed container. For a missing one, new versions
        # print nothing and exit with 0, and old versions print an error.
        if result.exit_code == 0 and container.encode() in result.stdout.split():
            return ""
        missing = b"no such container" in result.stderr.lower() or (
            result.exit_code == 0 and not (result.stdout + result.stderr).strip()
        )
        if missing and final:
            return ""
    return note


def _remove_unclear(executor: CommandExecutor, container: str) -> str:
    """Remove a container after an unclear start, also if Ctrl-C comes meanwhile."""
    try:
        return _remove_container(executor, container)
    except BaseException as error:
        _cleanup_before_raise(executor, container, error)
        raise


def probe_target(
    executor: CommandExecutor,
    image_ref: str,
    target: TargetSpec,
    probe: Probe = PYTHON_PROBE,
) -> EnvironmentProfile:
    """Probe a local pinned image or raise an explicit unavailable outcome."""
    if len(image_ref) > 256 or not PINNED_IMAGE.fullmatch(image_ref):
        raise ValueError("Expected a digest-pinned image reference")
    requested_platform = f"{target.os}/{target.cpu}"
    reference: dict[str, object] = {
        "image": image_ref,
        "platform": requested_platform,
        "host": {"os": "unknown", "cpu": "unknown"},
    }

    def unavailable(
        reason: str,
        exit_code: int | None = None,
        *,
        outage: bool = False,
        late: bool = False,
    ) -> ProbeUnavailable:
        return ProbeUnavailable(
            reason,
            EnvironmentProfile(
                requested=target,
                observed=ObservedTarget(
                    os="unknown", cpu="unknown", runtime="unknown", abi="unknown"
                ),
                execution="unknown",
                provenance=(
                    EvidenceRef(
                        source="docker",
                        reference=_reference(reference, {"reason": reason}),
                        subject="runtime probe",
                        target=target,
                        verdict="inconclusive",
                    ),
                ),
            ),
            exit_code,
            outage=outage,
            late=late,
        )

    if target.cpu not in TARGET_CPUS:
        raise unavailable(f"Cannot probe unsupported target CPU: {target.cpu}")
    if target.os != "linux" or target.runtime == "any":
        raise unavailable(
            "A concrete Linux OS and runtime are required for a container probe"
        )

    try:
        inspection = executor(
            (
                "docker",
                "image",
                "inspect",
                "--format",
                "{{json .Config.Volumes}}",
                image_ref,
            ),
            timeout=TIMEOUT,
            output_limit=OUTPUT_LIMIT,
        )
    except OSError as error:
        raise unavailable(
            "Docker executable could not be started", outage=True
        ) from error
    if inspection.exit_code != 0:
        if (
            b"no such image" in inspection.stderr.lower()
            or b"no such object" in inspection.stderr.lower()
        ):
            raise unavailable("Pinned image is unavailable locally")
        raise unavailable(
            "Docker could not inspect the local pinned image",
            outage=True,
            late=inspection.interruption == "timeout",
        )
    if inspection.stdout.strip() not in (b"null", b"{}"):
        raise unavailable(
            "The local image declares volumes or returned invalid volume metadata"
        )

    host = _daemon_host(executor)
    reference["host"] = host
    container = f"reproproof-probe-{uuid4().hex}"
    argv = (
        *container_arguments(container, requested_platform, "none"),
        "--entrypoint",
        probe.program,
        image_ref,
        *probe.arguments,
    )
    try:
        result = executor(argv, timeout=TIMEOUT, output_limit=OUTPUT_LIMIT)
    except OSError as error:
        raise unavailable(
            _diagnosed("Docker run could not be started", str(error)), outage=True
        ) from None
    except BaseException as error:
        _cleanup_before_raise(executor, container, error)
        raise
    if result.exit_code is None:
        reason = _diagnosed(
            f"Container probe interrupted ({result.interruption or 'unknown reason'})",
            result.stderr.decode("utf-8", errors="replace"),
        )
        raise unavailable(
            reason + _remove_unclear(executor, container),
            outage=True,
            late=result.interruption == "timeout",
        )
    if result.exit_code != 0:
        reason = _diagnosed(
            f"Container probe exited with status {result.exit_code}",
            result.stderr.decode("utf-8", errors="replace"),
        )
        if result.exit_code == 125:
            # Docker itself failed, maybe after it had created the container.
            reason += _remove_unclear(executor, container)
        # New versions of Docker end with 1 if the connection is lost.
        lost = DOCKER_LOST.search(result.stderr) is not None or (
            result.exit_code == 125 and DOCKER_REFUSED.search(result.stderr) is None
        )
        raise unavailable(reason, result.exit_code, outage=lost)
    try:
        observed, details, issues = probe.facts(result.stdout)
        return _observed_profile(
            reference, target, host, observed, details, issues, result.stdout
        )
    except ValidationError:
        raise unavailable(
            "Container probe facts did not validate against the environment profile",
            result.exit_code,
        ) from None
    except (TypeError, ValueError, RecursionError) as error:
        raise unavailable(
            f"Invalid container probe output: {error}", result.exit_code
        ) from error


def container_arguments(
    container: str,
    requested_platform: str,
    network: Literal["none", "bridge"],
    *,
    tmpfs: str = "/tmp:rw,noexec,nosuid,nodev,size=16m",
) -> tuple[str, ...]:
    return (
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--name",
        container,
        "--platform",
        requested_platform,
        "--network",
        network,
        "--memory",
        "2g",
        "--memory-swap",
        "2g",
        "--cpus",
        "2",
        "--pids-limit",
        "256",
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--tmpfs",
        tmpfs,
    )


def _cleanup_before_raise(
    executor: CommandExecutor,
    container: str,
    error: BaseException,
    *,
    started: bool = False,
) -> None:
    try:
        cleanup_note = _remove_container(executor, container, started=started)
    except BaseException:  # noqa: BLE001 - Cleanup must preserve the original exception.
        error.add_note("Docker cleanup raised another exception")
    else:
        if cleanup_note:
            error.add_note(cleanup_note.removeprefix("; "))


def _observed_profile(
    reference: dict[str, object],
    target: TargetSpec,
    host: dict[str, str],
    observed: ObservedTarget,
    details: dict[str, object],
    issues: tuple[str, ...],
    stdout: bytes,
) -> EnvironmentProfile:
    verdict: Literal["supports", "contradicts", "inconclusive"]
    requested_values = target.model_dump()
    observed_values = observed.model_dump()
    if any(
        measured not in ("unknown", requested_values[key])
        and requested_values[key] != "any"
        for key, measured in observed_values.items()
    ):
        verdict = "contradicts"
    elif not issues and target.accepts(observed):
        verdict = "supports"
    else:
        verdict = "inconclusive"
    execution: Literal["native", "emulated", "unknown"] = "unknown"
    if (
        host["os"] != "unknown"
        and host["cpu"] != "unknown"
        and observed.cpu != "unknown"
    ):
        execution = "native" if host["cpu"] == observed.cpu else "emulated"
    if issues:
        details = {"reason": "; ".join(issues), **details}
    evidence_target = TargetSpec.model_validate(
        {
            key: "any" if measured == "unknown" else measured
            for key, measured in observed_values.items()
        }
    )
    return EnvironmentProfile(
        requested=target,
        observed=observed,
        execution=execution,
        provenance=(
            EvidenceRef(
                source="docker",
                reference=_reference(reference, details),
                subject="runtime probe",
                target=evidence_target,
                verdict=verdict,
                sha256=hashlib.sha256(stdout).hexdigest(),
            ),
        ),
    )
