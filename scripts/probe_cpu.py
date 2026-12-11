"""Measure Python 3.12 and wheel support in bounded Linux containers."""

import importlib
import json
import platform
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path, PurePosixPath
from statistics import median
from time import perf_counter, time
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import uuid4

IMAGE = "python:3.12-slim"
PLATFORMS = (
    "linux/arm64",
    "linux/amd64",
    "linux/ppc64le",
    "linux/s390x",
    "linux/riscv64",
    "linux/arm/v7",
)
PACKAGES = ("markupsafe", "pyyaml", "numpy")
CONTAINER_TIMEOUT = 600
SOURCE_TIMEOUT = 300
SAMPLES = 3
EVENT_PREFIX = "S2_RESULT "
ROOT = Path(__file__).resolve().parent.parent


def parse_manifest(output: str) -> dict[str, str | None]:
    index = json.loads(output)
    if not isinstance(index, dict) or not isinstance(index.get("manifests"), list):
        raise TypeError("Expected a Docker image index")

    images: dict[str, str | None] = {}
    for entry in index["manifests"]:
        target = entry.get("platform") or {}
        if target.get("os") != "linux":
            continue
        architecture, variant = target.get("architecture"), target.get("variant")
        name = f"linux/{architecture}"
        if architecture == "arm":
            name = f"{name}/{variant}"
        if architecture == "arm64" and variant not in (None, "", "v8"):
            continue
        if name in PLATFORMS:
            images[name] = entry.get("digest")
    return images


def classify_install(returncode: int, output: str, package: str, binary: bool) -> str:
    if returncode == 0:
        return "installed"
    output = output.lower()
    index_failure = any(
        message in output
        for message in (
            "could not fetch url",
            "connection",
            "certificate",
            "read timed out",
            "temporary failure",
            "name resolution",
            "401 client error",
            "403 client error",
            "429 client error",
            "500 server error",
            "502 server error",
            "503 server error",
        )
    )
    missing = any(
        line.strip() == f"error: no matching distribution found for {package.lower()}"
        for line in output.splitlines()
    )
    return "no_wheel" if binary and missing and not index_failure else "install_failed"


def pip_install(
    package: str, *, binary: bool = True, timeout: int | None = None
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": None,
        "seconds": None,
        "wheel_filename": None,
        "source_filename": None,
        "functional_check": None,
    }
    with tempfile.TemporaryDirectory() as directory:
        report = Path(directory) / "report.json"
        command = [
            sys.executable,
            "-m",
            "pip",
            "--isolated",
            "install",
            "--disable-pip-version-check",
            "--no-cache-dir",
            "--retries",
            "0",
            "--report",
            str(report),
        ]
        if binary:
            command.append("--only-binary=:all:")
        started = perf_counter()
        try:
            completed = subprocess.run(
                [*command, package],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            result["status"] = "timeout"
            return result
        finally:
            result["seconds"] = round(perf_counter() - started, 5)

        result["status"] = classify_install(
            completed.returncode, completed.stdout + completed.stderr, package, binary
        )
        if result["status"] != "installed":
            return result
        if report.is_file():
            for item in json.loads(report.read_text(encoding="utf-8"))["install"]:
                if item["metadata"]["name"].lower() == package.lower():
                    filename = unquote(
                        PurePosixPath(urlsplit(item["download_info"]["url"]).path).name
                    )
                    if filename:
                        field = (
                            "wheel_filename"
                            if filename.endswith(".whl")
                            else "source_filename"
                        )
                        result[field] = filename
                    break
    return result


def functional_check(package: str) -> bool:
    checks = {
        "markupsafe": "from markupsafe import escape; assert str(escape('<')) == '&lt;'",
        "pyyaml": "import yaml; assert yaml.safe_load('value: 2') == {'value': 2}",
        "numpy": "import numpy; assert numpy.array([1, 2, 3]).sum() == 6",
    }
    return (
        subprocess.run(
            [sys.executable, "-I", "-c", checks[package]],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def observe_environment() -> dict[str, Any]:
    try:
        tags = importlib.import_module("packaging.tags")
    except ModuleNotFoundError:
        pip_install("packaging")
        importlib.invalidate_caches()
        try:
            tags = importlib.import_module("packaging.tags")
        except ModuleNotFoundError:
            tags = None

    cpuinfo = Path("/proc/cpuinfo")
    model_name = None
    if cpuinfo.is_file():
        model_name = next(
            (
                line
                for line in cpuinfo.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
                if line.partition(":")[0].strip().lower() == "model name"
            ),
            None,
        )
    libc_name, libc_version = platform.libc_ver()
    return {
        "python_version": platform.python_version(),
        "machine": platform.machine() or None,
        "system": platform.system() or None,
        "soabi": sysconfig.get_config_var("SOABI"),
        "tags": [str(tag) for tag in islice(tags.sys_tags(), 5)] if tags else None,
        "libc": {"name": libc_name or None, "version": libc_version or None},
        "cpu": {
            "uname_m": platform.uname().machine or None,
            "model_name_line": model_name,
        },
    }


def emit(field: str, value: object) -> None:
    print(EVENT_PREFIX + json.dumps({field: value}), flush=True)


def container_worker(full_probe: bool) -> None:
    emit("worker_started", time())
    emit("pure_python", pip_install("six"))
    if not full_probe:
        return
    emit("environment", observe_environment())
    fallback = None
    for package in PACKAGES:
        result = pip_install(package)
        if result["status"] == "installed":
            result["functional_check"] = functional_check(package)
        elif result["status"] == "no_wheel" and fallback is None:
            fallback = package
        emit(package, result)
    if fallback is not None:
        result = pip_install(fallback, binary=False, timeout=SOURCE_TIMEOUT)
        if result["status"] == "installed":
            result["functional_check"] = functional_check(fallback)
        emit("source_fallback", {"package": fallback, **result})


def read_events(output: str | bytes | None) -> dict[str, Any]:
    if isinstance(output, bytes):
        output = output.decode(errors="replace")
    events: dict[str, Any] = {}
    for line in (output or "").splitlines():
        if line.startswith(EVENT_PREFIX):
            try:
                event = json.loads(line.removeprefix(EVENT_PREFIX))
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                events.update(event)
    return events


def cleanup_container(docker: str, name: str) -> bool | None:
    try:
        result = subprocess.run(
            [docker, "rm", "-f", name],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.returncode == 0 or "no such container" in result.stderr.lower()


def run_sample(
    docker: str, target: str, digest: str | None, script: str, full_probe: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    name = f"reproproof-s2-{uuid4().hex}"
    image = f"{IMAGE}@{digest}" if digest else IMAGE
    command = [
        docker,
        "run",
        "--rm",
        "--platform",
        target,
        "--memory",
        "2g",
        "--cpus",
        "2",
        "--pids-limit",
        "256",
        "--name",
        name,
        "-i",
        image,
        "python",
        "-",
        "--worker",
        "full" if full_probe else "timing",
    ]
    started = time()
    cleanup = None
    returncode = None
    reason = None
    output: str | bytes | None
    try:
        completed = subprocess.run(
            command,
            input=script,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=CONTAINER_TIMEOUT,
            check=False,
        )
        output = completed.stdout
        returncode = completed.returncode
        status = "ok" if returncode == 0 else "error"
        if "exec format error" in completed.stderr.lower():
            reason = "exec format error"
    except subprocess.TimeoutExpired as error:
        output, status = error.stdout, "timeout"
        reason = "container exceeded the 600-second timeout"
        # Killing the Docker CLI alone does not stop the daemon-owned container.
        cleanup = cleanup_container(docker, name)
    except OSError:
        output, status = None, "error"

    events = read_events(output)
    worker_started = events.get("worker_started")
    startup = (
        worker_started - started if isinstance(worker_started, (int, float)) else None
    )
    pure_python = events.get("pure_python")
    if status == "ok" and (startup is None or startup < 0 or not pure_python):
        status = "error"
        reason = "worker did not produce a valid timing sample"
    return {
        "status": status,
        "exit_code": returncode,
        "reason": reason,
        "cleanup_confirmed": cleanup,
        "startup_seconds": round(startup, 5)
        if startup is not None and startup >= 0
        else None,
        "pure_python_install": pure_python,
    }, events


def observed_median(values: list[float | None]) -> float | None:
    observed = [value for value in values if value is not None]
    return round(median(observed), 5) if observed else None


def platform_status(
    samples: list[dict[str, Any]],
    environment: dict[str, Any] | None,
    packages: dict[str, Any],
) -> str:
    if any(sample["status"] == "timeout" for sample in samples):
        return "timeout"
    if samples[0]["status"] == "error" or environment is None:
        return "error"
    if environment["tags"] is None or any(
        sample["status"] != "ok"
        or (sample["pure_python_install"] or {}).get("status") != "installed"
        for sample in samples
    ):
        return "partial"
    if any(
        not package
        or package["status"] != "installed"
        or not package["wheel_filename"]
        or not package["functional_check"]
        for package in packages.values()
    ):
        return "partial"
    return "ok"


def platform_evidence(target: str, host_machine: str | None) -> dict[str, Any]:
    aliases = {"aarch64": "arm64", "x86_64": "amd64", "armv7l": "arm/v7"}
    host_architecture = (
        aliases.get(host_machine.lower(), host_machine.lower())
        if host_machine
        else None
    )
    return {
        "platform": target,
        "image": IMAGE,
        "image_digest": None,
        "status": None,
        "reason": None,
        "host_architecture": host_architecture,
        "execution": (
            (
                "native"
                if target.removeprefix("linux/") == host_architecture
                else "emulated"
            )
            if host_architecture
            else None
        ),
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "environment": None,
        "packages": dict.fromkeys(PACKAGES),
        "source_fallback": None,
        "timings": {
            "samples": [],
            "startup_median_seconds": None,
            "pure_python_install_median_seconds": None,
        },
    }


def probe_platform(
    evidence: dict[str, Any],
    docker: str,
    images: dict[str, str | None],
    script: str,
) -> None:
    target = evidence["platform"]
    if target not in images:
        evidence.update(status="no_image", reason="no image for this platform")
        return
    digest = images[target]
    samples = []
    first_events = {}
    for index in range(SAMPLES):
        sample, events = run_sample(
            docker, target, digest, script, full_probe=index == 0
        )
        samples.append(sample)
        if index == 0:
            first_events = events
    environment = first_events.get("environment")
    packages = {package: first_events.get(package) for package in PACKAGES}
    evidence.update(
        image_digest=digest,
        status=platform_status(samples, environment, packages),
        environment=environment,
        packages=packages,
        source_fallback=first_events.get("source_fallback"),
        timings={
            "samples": samples,
            "startup_median_seconds": observed_median(
                [sample["startup_seconds"] for sample in samples]
            ),
            "pure_python_install_median_seconds": observed_median(
                [
                    install["seconds"]
                    if (install := sample["pure_python_install"])
                    and install["status"] == "installed"
                    else None
                    for sample in samples
                ]
            ),
        },
    )


def main() -> None:
    directory = ROOT / "docs" / "evidence"
    directory.mkdir(parents=True, exist_ok=True)
    host_machine = platform.machine() or None
    docker = shutil.which("docker")
    images = {}
    if docker:
        try:
            inspected = subprocess.run(
                [docker, "buildx", "imagetools", "inspect", "--raw", IMAGE],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
            images = parse_manifest(inspected.stdout)
            script = Path(__file__).read_text(encoding="utf-8")
            failure = None
        except (OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
            failure = (
                "error",
                f"Image manifest inspection failed ({type(error).__name__})",
            )
    else:
        failure = ("unavailable", "docker not found on PATH")

    reports = []
    print(
        f"{'Platform':<16} {'Execution':<10} {'Status':<12} {'Startup median (s)':>18} {'six median (s)':>15}"
    )
    for target in PLATFORMS:
        evidence = platform_evidence(target, host_machine)
        if failure:
            evidence["status"], evidence["reason"] = failure
        elif docker:
            probe_platform(evidence, docker, images, script)
        filename = f"s2_{target.replace('/', '_')}.json"
        (directory / filename).write_text(
            json.dumps(evidence, indent=2) + "\n", encoding="utf-8"
        )
        reports.append(evidence)
        timings = evidence["timings"]
        print(
            f"{target:<16} {evidence['execution'] or '-':<10} {evidence['status']:<12}"
            f" {timings['startup_median_seconds']!s:>18}"
            f" {timings['pure_python_install_median_seconds']!s:>15}"
        )
    summary = {"timestamp_utc": datetime.now(UTC).isoformat(), "platforms": reports}
    (directory / "s2_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        container_worker(sys.argv[2:] == ["full"])
    else:
        main()
