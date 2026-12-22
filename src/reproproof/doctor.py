"""Bounded, read-only checks for a local Python runner."""

import platform
import sys
from collections.abc import Sequence
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from reproproof import __version__
from reproproof.environment import (
    CommandExecutor,
    CommandResult,
    ProbeUnavailable,
    _daemon_host,
    probe_target,
    subprocess_executor,
)
from reproproof.targets import PYTHON_DIGESTS, resolve_python_target

LOCAL_TIMEOUT = 5.0
MIN_FREE_MIB = 512
LOCAL_CHECKS = {
    "docker": "import shutil; raise SystemExit(0 if shutil.which('docker') else 1)",
    "temp": "import tempfile; tempfile.TemporaryFile().close()",
    "disk": (
        "import shutil, tempfile; "
        f"raise SystemExit(0 if shutil.disk_usage(tempfile.gettempdir()).free >= "
        f"{MIN_FREE_MIB} * 1024 * 1024 else 1)"
    ),
}


class DoctorInputError(ValueError):
    pass


class DoctorCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    check: str
    status: Literal["ok", "warn", "fail"]
    reason: str
    hint: str | None = None
    target: str | None = None


def _schema(schema: dict[str, Any]) -> None:
    schema.update(
        {
            "if": {
                "properties": {
                    "checks": {
                        "contains": {
                            "properties": {"status": {"const": "fail"}},
                            "required": ["status"],
                        }
                    }
                },
                "required": ["checks"],
            },
            "then": {"properties": {"ready": {"const": False}}},
            "else": {"properties": {"ready": {"const": True}}},
        }
    )


class DoctorReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_extra=_schema)

    report_version: Literal["1"] = "1"
    python_version: str
    package_version: str
    ready: StrictBool
    checks: tuple[DoctorCheck, ...]

    @model_validator(mode="after")
    def validate_ready(self) -> Self:
        if self.ready == any(check.status == "fail" for check in self.checks):
            raise ValueError("Readiness must agree with the checks")
        return self


def _local(check: str) -> bool:
    try:
        return (
            subprocess_executor(
                (sys.executable, "-I", "-B", "-c", LOCAL_CHECKS[check]),
                timeout=LOCAL_TIMEOUT,
                output_limit=1024,
            ).exit_code
            == 0
        )
    except OSError:
        return False


def check_doctor(
    executor: CommandExecutor, platforms: list[str], image: str | None = None
) -> DoctorReport:
    if image is not None and len(platforms) != 1:
        raise DoctorInputError("--image requires exactly one --target")
    requested = list(
        dict.fromkeys(platforms or [f"linux/{cpu}" for cpu in PYTHON_DIGESTS])
    )
    try:
        targets = [resolve_python_target(label, image) for label in requested]
    except ValueError as error:
        raise DoctorInputError(str(error)) from error
    checks = [
        DoctorCheck(
            check="versions",
            status="ok",
            reason=(f"Python {platform.python_version()}, ReproProof {__version__}"),
        )
    ]
    present = _local("docker")
    checks.append(
        DoctorCheck(
            check="docker",
            status="ok" if present else "fail",
            reason="Docker CLI found" if present else "Docker CLI unavailable",
            hint=None if present else "Install Docker and put its CLI on PATH",
        )
    )
    host = _daemon_host(executor) if present else {"os": "unknown", "cpu": "unknown"}
    reachable = host["os"] != "unknown"
    daemon_ready = reachable and host["cpu"] != "unknown"
    checks.append(
        DoctorCheck(
            check="daemon",
            status="ok" if daemon_ready else "fail",
            reason=f"Docker daemon {host['os']}/{host['cpu']}"
            if reachable
            else "Docker daemon unavailable",
            hint=(
                "Start Docker and check the active context"
                if not reachable
                else "Use a Docker daemon that reports a supported CPU architecture"
                if not daemon_ready
                else None
            ),
        )
    )
    for label, (target, pinned_image) in zip(requested, targets, strict=True):
        if not daemon_ready:
            for check in ("image", "probe"):
                checks.append(
                    DoctorCheck(
                        check=check,
                        status="warn",
                        target=label,
                        reason="Skipped because the daemon is unavailable",
                    )
                )
            continue
        inspection: CommandResult | None = None
        run_result: CommandResult | None = None

        def observe(
            argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            nonlocal inspection, run_result
            result = executor(argv, timeout=timeout, output_limit=output_limit)
            if tuple(argv[:3]) == ("docker", "image", "inspect"):
                inspection = result
            elif tuple(argv[:2]) == ("docker", "run"):
                run_result = result
            return result

        try:
            profile = probe_target(observe, pinned_image, target)
        except ProbeUnavailable:
            profile = None
        cached = inspection is not None and inspection.exit_code == 0
        checks.append(
            DoctorCheck(
                check="image",
                status="ok" if cached else "fail",
                target=label,
                reason="Pinned image present locally"
                if cached
                else "Pinned image unavailable locally",
                hint=None
                if cached
                else "Make the selected digest-pinned image available in the local cache",
            )
        )
        if not cached:
            checks.append(
                DoctorCheck(
                    check="probe",
                    status="warn",
                    target=label,
                    reason="Skipped because the pinned image is unavailable",
                )
            )
            continue
        confirmed = (
            profile is not None
            and profile.execution != "unknown"
            and target.accepts(profile.observed)
            and all(item.verdict == "supports" for item in profile.provenance)
        )
        emulation = (
            not confirmed
            and host["cpu"] not in (target.cpu, "unknown")
            and run_result is not None
            and b"exec format error" in run_result.stderr.lower()
        )
        reason = (
            "Hardened probe confirmed the target"
            if confirmed
            else "Hardened probe could not confirm the target"
        )
        if emulation:
            reason = "Emulation not registered"
        checks.append(
            DoctorCheck(
                check="probe",
                status="ok" if confirmed else "fail",
                target=label,
                reason=reason,
                hint=f"Run manually if appropriate: docker run --privileged --rm tonistiigi/binfmt --install {target.cpu}"
                if emulation
                else None,
            )
        )
    for key, success, failure in (
        (
            "temp",
            "Temporary directory is writable",
            "Temporary directory is unavailable or unwritable",
        ),
        (
            "disk",
            f"At least {MIN_FREE_MIB} MiB free in the temporary directory",
            f"Could not confirm {MIN_FREE_MIB} MiB free in the temporary directory",
        ),
    ):
        ok = _local(key)
        checks.append(
            DoctorCheck(
                check=key,
                status="ok" if ok else "fail",
                reason=success if ok else failure,
            )
        )
    checks.append(
        DoctorCheck(
            check="index",
            status="warn",
            reason="Package index reachability is not checked",
        )
    )
    return DoctorReport(
        python_version=platform.python_version(),
        package_version=__version__,
        ready=all(check.status != "fail" for check in checks),
        checks=tuple(checks),
    )
