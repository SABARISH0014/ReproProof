"""Build and measure the approved S4 toolchain fixtures on Linux."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
ARCHITECTURES = ("arm64", "amd64")
MACHINES = {"arm64": {"aarch64", "arm64"}, "amd64": {"x86_64", "amd64"}}
BUILD_TIMEOUT = 900
FIXTURE_TIMEOUT = 900
SAMPLE_COUNT = 3
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class Toolchain:
    tools: tuple[str, ...]
    files: tuple[str, ...]


TOOLCHAINS = {
    "python": Toolchain(
        ("python", "pip"), ("requirements.txt", "check.sh", "verify_six.py")
    ),
    "node": Toolchain(("node", "npm"), ("package.json", "check.sh", "check.cjs")),
    "rust": Toolchain(("rustc", "cargo"), ("Cargo.toml", "check.sh", "src/main.rs")),
    "go": Toolchain(("go",), ("go.mod", "check.sh", "probe.go", "probe_test.go")),
    "maven": Toolchain(("java", "mvn"), ("pom.xml", "check.sh", "Check.java")),
    "cpp": Toolchain(
        ("gcc", "cmake", "conan", "python", "pip"),
        ("conanfile.txt", "CMakeLists.txt", "check.sh", "check.cpp"),
    ),
}


@dataclass
class Command:
    seconds: float
    stdout: str
    error_class: str | None = None


@dataclass
class Sample:
    machine: str | None
    tool_versions: dict[str, str | None]
    fixture_seconds: float | None
    error_class: str | None = None
    cleanup_confirmed: bool | None = None


@dataclass
class Evidence:
    ecosystem: str
    platform: str
    base_tag: str | None
    tool_versions: dict[str, str | None]
    base_digest: str | None = None
    python_runtime_tag: str | None = None
    python_runtime_digest: str | None = None
    machine: str | None = None
    build_seconds: float | None = None
    fixture_samples: list[Sample] = field(default_factory=list)
    fixture_median_seconds: float | None = None
    status: str = "unresolved"
    error_class: str | None = None
    timestamp_utc: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


def parse_base_tag(dockerfile: str, argument: str = "BASE_IMAGE") -> str:
    match = re.search(
        rf"^ARG {re.escape(argument)}=([a-z][a-z0-9-]*:[0-9]+\.[0-9]+\.[0-9]+(?:[-.][a-z0-9_.-]+)?)$",
        dockerfile,
        re.MULTILINE,
    )
    if match is None:
        raise ValueError("Dockerfile must declare a versioned BASE_IMAGE.")
    return match.group(1)


def parse_digests(output: str) -> dict[str, str]:
    index = json.loads(output)
    if not isinstance(index, dict) or not isinstance(index.get("manifests"), list):
        raise TypeError("Expected a multi-platform image index.")
    digests = {}
    for entry in index["manifests"]:
        if not isinstance(entry, dict):
            continue
        target, digest = entry.get("platform"), entry.get("digest")
        if not isinstance(target, dict) or target.get("os") != "linux":
            continue
        arch = target.get("architecture")
        if (
            arch not in ARCHITECTURES
            or not isinstance(digest, str)
            or not DIGEST.fullmatch(digest)
        ):
            continue
        if arch == "arm64" and target.get("variant") not in (None, "", "v8"):
            continue
        digests[arch] = digest
    return digests


def parse_sample(output: str, tools: tuple[str, ...], token: str) -> Sample:
    sample = Sample(None, dict.fromkeys(tools), None)
    seen: set[tuple[str, str]] = set()
    prefix = f"{token} "
    for line in output.splitlines():
        if not line.startswith(prefix):
            continue
        line = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line.removeprefix(prefix))
        marker, _, value = line.partition(" ")
        tool, _, version = (
            value.partition("=") if marker == "S4_VERSION" else ("", "", "")
        )
        key = (marker, tool)
        if key in seen:
            continue
        seen.add(key)
        if marker == "S4_MACHINE" and re.fullmatch(r"[\w-]+", value):
            sample.machine = value
        elif marker == "S4_VERSION" and tool in sample.tool_versions:
            version = version.strip()
            if tool == "pip":
                match = re.match(r"pip ([0-9][A-Za-z0-9.+!-]*)(?:\s|$)", version)
                version = match.group(1) if match else ""
            sample.tool_versions[tool] = version[:100] or None
        elif marker == "S4_FIXTURE_NS" and re.fullmatch(r"[0-9]{1,18}", value):
            sample.fixture_seconds = int(value) / 1_000_000_000
    return sample


def run_command(command: list[str], timeout: int) -> Command:
    started = perf_counter()
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=True,
        )
        return Command(perf_counter() - started, result.stdout)
    except (OSError, subprocess.SubprocessError) as error:
        output = getattr(error, "stdout", None)
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        return Command(perf_counter() - started, output or "", type(error).__name__)


def stage_context(context: Path, ecosystem: str) -> None:
    root = ROOT / "fixtures" / "toolchains"
    paths = {
        "Dockerfile": ROOT / "docker" / "toolchains" / ecosystem / "Dockerfile",
        "run.sh": root / "run.sh",
        **{
            f"fixture/{name}": root / ecosystem / name
            for name in TOOLCHAINS[ecosystem].files
        },
    }
    if ecosystem == "cpp":
        lock = root / ecosystem / "requirements-tools.txt"
        if lock.is_file():
            paths["fixture/requirements-tools.txt"] = lock
    for name, source in paths.items():
        destination = context / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            source.read_text(encoding="utf-8"), encoding="utf-8", newline="\n"
        )


def cleanup_container(docker: str, name: str) -> bool:
    for _ in range(2):
        try:
            result = subprocess.run(
                [docker, "rm", "-f", name],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0 or "no such container" in result.stderr.lower():
            return True
    return False


def run_sample(docker: str, image: str, arch: str, tools: tuple[str, ...]) -> Sample:
    name = f"reproproof-s4-{uuid4().hex}"
    token = uuid4().hex
    command = [
        docker,
        "run",
        "--rm",
        "--platform",
        f"linux/{arch}",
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
        "--name",
        name,
        "--pull=never",
        image,
        token,
    ]
    try:
        result = run_command(command, FIXTURE_TIMEOUT)
    finally:
        cleanup_confirmed = cleanup_container(docker, name)
    sample = parse_sample(result.stdout, tools, token)
    sample.error_class = result.error_class
    sample.cleanup_confirmed = cleanup_confirmed
    if not result.error_class:
        if sample.machine and sample.machine not in MACHINES[arch]:
            sample.error_class = "ArchitectureMismatch"
        elif sample.machine is None or sample.fixture_seconds is None:
            sample.error_class = "MissingObservation"
        elif not cleanup_confirmed:
            sample.error_class = "CleanupFailed"
    return sample


def summarize(evidence: Evidence) -> None:
    samples = evidence.fixture_samples
    successful = [sample for sample in samples if sample.error_class is None]
    durations = [
        sample.fixture_seconds
        for sample in successful
        if sample.fixture_seconds is not None
    ]
    evidence.fixture_median_seconds = median(durations) if durations else None
    evidence.machine = next(
        (sample.machine for sample in samples if sample.machine), None
    )
    for tool in evidence.tool_versions:
        evidence.tool_versions[tool] = next(
            (version for sample in samples if (version := sample.tool_versions[tool])),
            None,
        )
    errors = [sample.error_class for sample in samples if sample.error_class]
    missing_versions = any(value is None for value in evidence.tool_versions.values())
    if "TimeoutExpired" in errors:
        evidence.status, evidence.error_class = "timeout", "TimeoutExpired"
    elif "ArchitectureMismatch" in errors:
        evidence.status, evidence.error_class = "error", "ArchitectureMismatch"
    elif not successful:
        evidence.status, evidence.error_class = (
            "error",
            errors[0] if errors else "MissingObservation",
        )
    elif len(successful) < SAMPLE_COUNT or missing_versions:
        evidence.status, evidence.error_class = (
            "partial",
            errors[0] if errors else "MissingObservation",
        )
    else:
        evidence.status, evidence.error_class = "ok", None


def probe_image(docker: str, arch: str, evidence: Evidence, context: Path) -> None:
    assert evidence.base_tag is not None and evidence.base_digest is not None
    base = evidence.base_tag.split(":", 1)[0] + "@" + evidence.base_digest
    build_args = ["--build-arg", f"BASE_IMAGE={base}"]
    if evidence.python_runtime_digest:
        assert evidence.python_runtime_tag is not None
        python_repository = evidence.python_runtime_tag.split(":", 1)[0]
        build_args += [
            "--build-arg",
            f"PYTHON_IMAGE={python_repository}@{evidence.python_runtime_digest}",
        ]
    context_hash = hashlib.sha256()
    context_hash.update((evidence.python_runtime_digest or "").encode())
    for path in sorted(context.rglob("*")):
        if path.is_file():
            context_hash.update(path.relative_to(context).as_posix().encode())
            context_hash.update(hashlib.sha256(path.read_bytes()).digest())
    image = f"reproproof-s4:{evidence.ecosystem}-{arch}-{evidence.base_digest[7:19]}-{context_hash.hexdigest()[:12]}"
    build = run_command(
        [
            docker,
            "buildx",
            "build",
            "--platform",
            evidence.platform,
            "--load",
            *build_args,
            "--tag",
            image,
            str(context),
        ],
        BUILD_TIMEOUT,
    )
    evidence.build_seconds = build.seconds
    if build.error_class:
        evidence.error_class = build.error_class
        evidence.status = (
            "timeout" if build.error_class == "TimeoutExpired" else "error"
        )
        return
    tools = TOOLCHAINS[evidence.ecosystem].tools
    evidence.fixture_samples = [
        run_sample(docker, image, arch, tools) for _ in range(SAMPLE_COUNT)
    ]
    summarize(evidence)


def probe_toolchain(
    ecosystem: str, docker: str | None, architectures: tuple[str, ...] = ARCHITECTURES
) -> list[Evidence]:
    evidence = [
        Evidence(
            ecosystem, f"linux/{arch}", None, dict.fromkeys(TOOLCHAINS[ecosystem].tools)
        )
        for arch in architectures
    ]
    try:
        with TemporaryDirectory(prefix="reproproof-s4-") as temporary:
            context = Path(temporary)
            stage_context(context, ecosystem)
            dockerfile = (context / "Dockerfile").read_text(encoding="utf-8")
            tag = parse_base_tag(dockerfile)
            runtime = (
                parse_base_tag(dockerfile, "PYTHON_IMAGE")
                if ecosystem == "cpp"
                else None
            )
            for cell in evidence:
                cell.base_tag = tag
                cell.python_runtime_tag = runtime
            if (
                runtime
                and not (context / "fixture" / "requirements-tools.txt").is_file()
            ):
                for cell in evidence:
                    cell.error_class = "MissingToolchainLock"
                return evidence
            if docker is None:
                for cell in evidence:
                    cell.error_class = "DockerUnavailable"
                return evidence
            inspection = run_command(
                [docker, "buildx", "imagetools", "inspect", "--raw", tag], 60
            )
            if inspection.error_class:
                for cell in evidence:
                    cell.error_class = inspection.error_class
                return evidence
            digests = parse_digests(inspection.stdout)
            runtime_digests = {}
            if runtime:
                inspection = run_command(
                    [docker, "buildx", "imagetools", "inspect", "--raw", runtime], 60
                )
                if inspection.error_class:
                    for cell in evidence:
                        cell.error_class = inspection.error_class
                    return evidence
                runtime_digests = parse_digests(inspection.stdout)
            for arch, cell in zip(architectures, evidence, strict=True):
                cell.base_digest = digests.get(arch)
                cell.python_runtime_digest = runtime_digests.get(arch)
                if cell.base_digest is None or (
                    runtime and cell.python_runtime_digest is None
                ):
                    cell.error_class = "PlatformManifestUnavailable"
                else:
                    probe_image(docker, arch, cell, context)
    except (OSError, ValueError, TypeError) as error:
        for cell in evidence:
            if cell.status == "unresolved" and cell.error_class is None:
                cell.error_class = type(error).__name__
    return evidence


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ecosystem", choices=TOOLCHAINS)
    parser.add_argument(
        "--platform", choices=[f"linux/{arch}" for arch in ARCHITECTURES]
    )
    parser.add_argument("--output-dir", type=Path, default=ROOT / "docs" / "evidence")
    args = parser.parse_args(argv)
    ecosystems = (args.ecosystem,) if args.ecosystem else tuple(TOOLCHAINS)
    architectures = (args.platform.split("/")[1],) if args.platform else ARCHITECTURES
    directory = args.output_dir
    directory.mkdir(parents=True, exist_ok=True)
    docker = shutil.which("docker")
    reports = []
    print(
        "Ecosystem | Platform | Machine | Build (s) | Fixture median (s) | Status | Error class",
        flush=True,
    )
    for ecosystem in ecosystems:
        for cell in probe_toolchain(ecosystem, docker, architectures):
            record = asdict(cell)
            reports.append(record)
            arch = cell.platform.split("/")[1]
            (directory / f"s4_{ecosystem}_{arch}.json").write_text(
                json.dumps(record, indent=2) + "\n", encoding="utf-8"
            )
            fields = (
                ecosystem,
                cell.platform,
                cell.machine,
                cell.build_seconds,
                cell.fixture_median_seconds,
                cell.status,
                cell.error_class,
            )
            print(
                " | ".join(
                    str(value) if value is not None else "-" for value in fields
                ),
                flush=True,
            )
    summary = {"timestamp_utc": datetime.now(UTC).isoformat(), "cells": reports}
    (directory / "s4_summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
