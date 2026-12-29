"""Verify a pinned Linux repair case independently of discovery."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter
from typing import Never, cast
from uuid import uuid4

from pydantic import TypeAdapter

from reproproof.acquisition import AcquiredProject
from reproproof.cases import CaseId, CaseSpec, resolve_oracle_command
from reproproof.execution import WORKDIR, project_container, step_subprocess_executor
from reproproof.source_tree import SourceMismatch, snapshot, tree_hash
from reproproof.targets import resolve_python_target

ROOT = Path(__file__).resolve().parent.parent
HARDER = "harder-cases"
TIMEOUT = 600
FAILURE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,79}")
PLATFORMS = {
    "amd64": "linux/amd64",
    "x86_64": "linux/amd64",
    "arm64": "linux/arm64",
    "aarch64": "linux/arm64",
    "ppc64le": "linux/ppc64le",
    "s390x": "linux/s390x",
    "riscv64": "linux/riscv64",
    "armv7": "linux/arm/v7",
    "armv7l": "linux/arm/v7",
}
WRAPPER = r"""
token=$1
shift
log=$(mktemp) || exit 125
status=0
"$@" > "$log" 2>&1 || status=$?
while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
        REPROPROOF_FAILURE_CLASS=*)
            printf '%s CLASS %s\n' "$token" "${line#*=}"
            ;;
        INFRASTRUCTURE_ERROR)
            printf '%s INFRASTRUCTURE_ERROR\n' "$token"
            ;;
    esac
done < "$log"
printf '%s EXIT %s\n' "$token" "$status"
"""


class OracleHashMismatch(ValueError):
    pass


class DisallowedEdit(ValueError):
    pass


class UnsafeResultFolder(ValueError):
    pass


class InvalidTarget(ValueError):
    pass


class PatchHashMismatch(ValueError):
    pass


class MissingPatch(ValueError):
    pass


@dataclass
class Observation:
    exit_status: int | None = None
    failure_class: str | None = None
    seconds: float | None = None
    error_class: str | None = None
    cleanup_confirmed: bool | None = None


def parse_observation(output: str, token: str) -> Observation:
    prefix = f"{token} "
    lines = [
        line.removeprefix(prefix)
        for line in output.splitlines()
        if line.startswith(prefix)
    ]
    exits = [line[5:] for line in lines if line.startswith("EXIT ")]
    classes = [line[6:] for line in lines if line.startswith("CLASS ")]
    if len(exits) != 1 or not re.fullmatch(r"[0-9]{1,3}", exits[0]):
        return Observation(error_class="MissingOracleResult")
    if (
        int(exits[0]) > 255
        or len(classes) > 1
        or any(not FAILURE.fullmatch(c) for c in classes)
    ):
        return Observation(error_class="InvalidOracleResult")
    status = int(exits[0])
    if status == 75 or "INFRASTRUCTURE_ERROR" in lines:
        return Observation(exit_status=status, error_class="InfrastructureError")
    return Observation(status, classes[0] if classes else None)


def pinned_image(spec: CaseSpec) -> str:
    image = spec.target.image
    digest = spec.pins.runner_image_digest
    if (
        image is None
        or digest is None
        or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_./:-]*(?:@sha256:[0-9a-f]{64})?", image
        )
        or PLATFORMS.get(spec.target.cpu.lower()) != spec.target.label
    ):
        raise InvalidTarget
    repository, _, existing = image.partition("@")
    if existing and existing != digest:
        raise InvalidTarget
    return f"{repository}@{digest}"


def cleanup_container(docker: str, name: str) -> bool:
    for arguments in (("rm", "-f"), ("container", "inspect")):
        try:
            result = subprocess.run(
                [docker, *arguments, name],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        message = (result.stderr or "").lower()
        if "no such container" in message or "no such object" in message:
            return True
        if arguments[0] == "rm" and (
            result.returncode == 0
            or (
                "removal of container " in message
                and " is already in progress" in message
            )
        ):
            return True
    return False


def run_docker(
    docker: str, spec: CaseSpec, project: Path, oracle: Path, image: str
) -> Observation:
    started = perf_counter()
    deadline = monotonic() + TIMEOUT
    token = uuid4().hex
    name = f"reproproof-s5-{token}"
    workdir = f"/tmp/{name}"
    oracle_dir = f"{workdir}-oracle"
    command = resolve_oracle_command(spec.oracle.command, oracle_dir)

    def invoke(*args: str) -> str:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(args, TIMEOUT)
        return subprocess.run(
            [docker, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=remaining,
            check=True,
        ).stdout

    try:
        invoke(
            "create",
            "--rm",
            "--name",
            name,
            "--platform",
            spec.target.label,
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
            "--pull=never",
            "--workdir",
            workdir,
            "--entrypoint",
            "/bin/sh",
            image,
            "-c",
            WRAPPER,
            "reproproof-oracle",
            token,
            *command,
        )
        # Copy the host project after container creation. Nothing is mounted.
        invoke("cp", f"{project}/.", f"{name}:{workdir}")
        invoke("cp", f"{oracle}/.", f"{name}:{oracle_dir}")
        observation = parse_observation(invoke("start", "-a", name), token)
    except (OSError, subprocess.SubprocessError) as error:
        observation = Observation(error_class=type(error).__name__)
    finally:
        cleanup_confirmed = cleanup_container(docker, name)
    observation.cleanup_confirmed = cleanup_confirmed
    if not cleanup_confirmed and observation.error_class is None:
        observation.error_class = "CleanupFailed"
    observation.seconds = round(perf_counter() - started, 5)
    return observation


def run_in_product_container(
    docker: str, spec: CaseSpec, project: Path, oracle: Path, image: str
) -> Observation:
    """Run the oracle of a harder case with the limits of the product, without a pull."""
    started = perf_counter()
    repository, _, digest = image.partition("@")
    target, reference = resolve_python_target(
        spec.target.label, f"{repository.partition(':')[0]}@{digest}"
    )
    directory = ".verify-oracle"
    shutil.copytree(oracle, project / directory)
    with project_container(
        step_subprocess_executor,
        reference,
        target,
        AcquiredProject(project, "", 0, ()),
        timeout=60,
        lifetime=TIMEOUT + 60,
    ) as container:
        result = container.run_step(
            "oracle",
            resolve_oracle_command(spec.oracle.command, f"{WORKDIR}/{directory}"),
            timeout=TIMEOUT,
        )
    if result.exit_code in (None, 125, 126, 127):
        observation = Observation(error_class="InfrastructureError")
    else:
        lines = [
            line.replace("REPROPROOF_FAILURE_CLASS=", "CLASS ", 1)
            for line in (result.stdout + result.stderr)
            .decode("utf-8", "replace")
            .splitlines()
            if line.startswith("REPROPROOF_FAILURE_CLASS=")
            or line == "INFRASTRUCTURE_ERROR"
        ]
        observation = parse_observation(
            "\n".join(
                f"oracle {line}" for line in [*lines, f"EXIT {result.exit_code}"]
            ),
            "oracle",
        )
    observation.cleanup_confirmed = not container.cleanup_note
    if container.cleanup_note and observation.error_class is None:
        observation.error_class = "CleanupFailed"
    observation.seconds = round(perf_counter() - started, 5)
    return observation


def authenticated_patches(
    spec: CaseSpec, private: Path, manifest: Path
) -> tuple[bytes, bytes]:
    if spec.negative_patch is None:
        raise MissingPatch
    positive, negative = read_patches(
        spec, private, manifest, (f"{spec.id}.patch", spec.negative_patch)
    )
    return positive, negative


def read_patches(
    spec: CaseSpec, private: Path, manifest: Path, names: tuple[str, ...]
) -> list[bytes]:
    directory = private.resolve(strict=True)
    if not directory.is_dir() or directory.is_relative_to(ROOT.resolve()):
        raise MissingPatch
    hashes = json.loads(manifest.read_bytes())
    contents = []
    for filename in names:
        path = directory / filename
        if (
            path.is_symlink()
            or not path.is_file()
            or path.resolve().parent != directory
        ):
            raise MissingPatch
        data = path.read_bytes()
        expected = hashes.get(spec.id, {}).get(filename)
        if hashlib.sha256(data).hexdigest() != expected:
            raise PatchHashMismatch
        contents.append(data)
    return contents


def apply_patch(
    project: Path,
    patch: bytes,
    allowed: list[str],
    original: dict[str, tuple[str, int]],
) -> None:
    # Fixture bytes must be independent of the host Git line-ending preference.
    command = ["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn"]
    stats = subprocess.run(
        [*command, "--numstat", "-z"],
        cwd=project,
        input=patch,
        capture_output=True,
        timeout=60,
        check=True,
    ).stdout
    for entry in stats.split(b"\0"):
        if entry and entry.split(b"\t", 2)[-1].decode() not in allowed:
            raise DisallowedEdit
    subprocess.run(
        command, cwd=project, input=patch, capture_output=True, timeout=60, check=True
    )
    changed = snapshot(project)
    edits = {
        name
        for name in original.keys() | changed.keys()
        if original.get(name) != changed.get(name)
    }
    if not edits.issubset(allowed):
        raise DisallowedEdit


def matches_failure(result: Observation, spec: CaseSpec) -> bool:
    return (
        result.exit_status not in (None, 0, 75, spec.oracle.expected_exit_status)
        and spec.expected_failure_class is not None
        and result.failure_class == spec.expected_failure_class
    )


def matches_success(result: Observation, spec: CaseSpec) -> bool:
    return (
        result.exit_status == spec.oracle.expected_exit_status
        and result.exit_status != 75
        and result.failure_class is None
    )


def verify(
    spec: CaseSpec,
    project: Path,
    private: Path | None,
    manifest: Path,
    docker: str,
    *,
    harder: bool = False,
) -> dict[str, object]:
    baseline: list[Observation] = []
    repaired: list[Observation] = []
    negative = None
    error_class = None
    started = perf_counter()
    try:
        patches: tuple[bytes, ...] = ()
        if spec.outcome_class == "repair":
            if private is None:
                raise MissingPatch
            positive_patch, negative_patch = authenticated_patches(
                spec, private, manifest
            )
            patches = (positive_patch, positive_patch, negative_patch)
        elif (
            spec.outcome_class == "unrepairable"
            and spec.allowed_edits
            # A search needs one editable file, or it stops before its first try.
            and not (harder and spec.allowed_edits == ["requirements.txt"])
        ):
            raise DisallowedEdit
        elif harder and spec.outcome_class == "unrepairable":
            # Without a repair there is only the wrong fix, which must fail.
            if private is None or spec.negative_patch is None:
                raise MissingPatch
            patches = tuple(
                read_patches(spec, private, manifest, (spec.negative_patch,))
            )
        image = pinned_image(spec)
        original = snapshot(project)
        if tree_hash(original, spec.executable_files) != spec.pins.source_tree_sha256:
            raise SourceMismatch
        with TemporaryDirectory(prefix="reproproof-s5-") as temporary:
            workspace = Path(temporary)
            oracle = workspace / "oracle"
            oracle.mkdir()
            for name in spec.oracle.files:
                source = project.parent / name
                if source.is_symlink() or not source.is_file():
                    raise SourceMismatch
                contents = source.read_bytes()
                if (
                    hashlib.sha256(contents).hexdigest()
                    != spec.pins.oracle_sha256[name]
                ):
                    raise OracleHashMismatch
                destination = oracle / name
                destination.write_bytes(contents)
                shutil.copymode(source, destination)
            fixed = []
            for index, patch in enumerate(patches):
                copy = workspace / f"patch-{index}"
                shutil.copytree(project, copy)
                apply_patch(copy, patch, spec.allowed_edits, original)
                fixed.append(copy)

            run = run_in_product_container if harder else run_docker
            if not harder:
                subprocess.run(
                    [docker, "pull", "--platform", spec.target.label, image],
                    capture_output=True,
                    timeout=TIMEOUT,
                    check=True,
                )
            baseline_matches = (
                matches_success
                if spec.outcome_class == "compatible"
                else matches_failure
            )
            for index in range(2):
                copy = workspace / f"baseline-{index}"
                shutil.copytree(project, copy)
                result = run(docker, spec, copy, oracle, image)
                baseline.append(result)
                error_class = result.error_class
                if not error_class and not baseline_matches(result, spec):
                    error_class = "BaselineMismatch"
                if error_class:
                    break
            if not error_class:
                for copy in fixed[:-1]:
                    result = run(docker, spec, copy, oracle, image)
                    repaired.append(result)
                    error_class = result.error_class
                    if not error_class and not matches_success(result, spec):
                        error_class = "OracleMismatch"
                    if error_class:
                        break
            if not error_class and fixed:
                negative = run(docker, spec, fixed[-1], oracle, image)
                error_class = negative.error_class
                if not error_class and not matches_failure(negative, spec):
                    error_class = "NegativeControlMismatch"
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError) as error:
        error_class = type(error).__name__
    return {
        "case_id": spec.id,
        "target": spec.target.model_dump(),
        "baseline": [asdict(result) for result in baseline],
        "repaired": [asdict(result) for result in repaired],
        "negative": asdict(negative) if negative else None,
        "error_class": error_class,
        "success": error_class is None,
        "seconds": round(perf_counter() - started, 5),
        "timestamp_utc": datetime.now(UTC).isoformat(),
    }


def print_result(
    result: object,
    case_id: str | None = None,
    spec: CaseSpec | None = None,
    report: dict[str, object] | None = None,
) -> None:
    report = report or {}
    image = None
    if spec is not None:
        try:
            image = pinned_image(spec)
        except InvalidTarget:
            pass
    runs = []
    for group, prefix in (
        ("baseline", "baseline"),
        ("repaired", "fix"),
        ("negative", "negative"),
    ):
        entries = report.get(group)
        observations = [entries] if isinstance(entries, dict) else entries or []
        for index, observation in enumerate(
            cast(list[dict[str, object]], observations), start=1
        ):
            runs.append(
                {
                    "label": prefix if group == "negative" else f"{prefix}-{index}",
                    "exit_code": observation["exit_status"],
                    "failure_class": observation["failure_class"],
                    "duration_seconds": observation["seconds"],
                    "cleanup_confirmed": observation["cleanup_confirmed"],
                }
            )
    print(
        json.dumps(
            {
                "case_id": case_id,
                "outcome_class": spec.outcome_class if spec else None,
                "result": result,
                "target": spec.target.model_dump() if spec else None,
                "runner_image": image,
                "timestamp_utc": report.get("timestamp_utc")
                or datetime.now(UTC).isoformat(),
                "runs": runs,
            }
        )
    )


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        print_result("ArgumentError")
        self.exit(2)


def private_results(value: str | None, case_id: str) -> Path:
    """Results of the harder cases must not be readable in the repository."""
    if not value or not Path(value).is_absolute():
        raise UnsafeResultFolder
    directory = Path(value).resolve()
    # The file itself can be a link into the repository.
    for path in (directory, directory / f"s5_{case_id}.json"):
        if path.resolve().is_relative_to(ROOT.resolve()):
            raise UnsafeResultFolder
    return directory


def main() -> int:
    parser = JsonArgumentParser(description=__doc__)
    parser.add_argument("case_id")
    parser.add_argument("--fixes-dir", default=os.getenv("REPROPROOF_GOLDEN_FIXES"))
    parser.add_argument(
        "--results-dir", help="folder outside the repository, for harder cases only"
    )
    args = parser.parse_args()
    try:
        case_id = TypeAdapter(CaseId).validate_python(args.case_id)
    except ValueError:
        parser.error("invalid case id")
    benchmarks = ROOT / "benchmarks"
    case = benchmarks / "cases" / case_id
    directory = ROOT / "docs" / "evidence"
    manifest = benchmarks / "fixes-manifest.json"
    harder = not case.exists() and (benchmarks / HARDER / case_id).is_dir()
    try:
        if harder:
            case = benchmarks / HARDER / case_id
            directory = private_results(args.results_dir, case_id)
            manifest = benchmarks / HARDER / "fixes-manifest.json"
        elif args.results_dir is not None:
            raise UnsafeResultFolder
        spec = CaseSpec.model_validate_json((case / "case.json").read_bytes())
        if spec.id != case_id:
            raise ValueError
    except (OSError, ValueError) as error:
        print_result(type(error).__name__, case_id)
        return 1
    if spec.target.os != "linux":
        print_result("UnsupportedTarget", case_id, spec)
        return 1
    patched = spec.outcome_class == "repair" or harder
    if patched and not args.fixes_dir:
        print_result("MissingPatch", case_id, spec)
        parser.exit(2)
    if not (docker := shutil.which("docker")):
        print_result("DockerUnavailable", case_id, spec)
        return 1
    report = verify(
        spec,
        case / "project",
        Path(args.fixes_dir) if patched else None,
        manifest,
        docker,
        **({"harder": True} if harder else {}),
    )
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"s5_{case_id}.json"
        path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    except OSError as error:
        print_result(type(error).__name__, case_id, spec, report)
        return 1
    print_result(
        "passed" if report["success"] else report["error_class"], case_id, spec, report
    )
    return 0 if report["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
