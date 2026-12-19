"""Try a bounded Python dependency repair using a locally available pinned image."""

import argparse
import hashlib
import json
import os
import re
from dataclasses import asdict
from pathlib import Path

from reproproof.adapters.python import ManifestParseError
from reproproof.cases import CaseSpec
from reproproof.classifier import sanitized_log
from reproproof.contracts import TargetSpec
from reproproof.environment import CommandExecutor, subprocess_executor
from reproproof.python_index import IndexClient, PyPIClient
from reproproof.repair import (
    MAX_STEP_SECONDS,
    MAX_TOTAL_SECONDS,
    WALL_SECONDS,
    SuppliedValidation,
    repair_project,
)
from reproproof.source_tree import is_link, read_regular_file

CASE_ROOT = Path(__file__).resolve().parents[1] / "benchmarks/cases"


class CaseInputError(ValueError):
    pass


def case_settings(
    path: Path,
) -> tuple[Path, TargetSpec, str, tuple[str, ...], SuppliedValidation]:
    root = CASE_ROOT.resolve()
    if str(path).replace("\\", "/").startswith("//"):
        raise CaseInputError(
            "Case input must be a local benchmarks/cases/<id>/case.json path"
        )
    path = Path(os.path.abspath(path))
    if (
        path.name != "case.json"
        or path.parent.parent != root
        or is_link(path.parent.lstat())
        or is_link(path.lstat())
        or path.resolve() != path
    ):
        raise CaseInputError("Case input must be benchmarks/cases/<id>/case.json")
    spec = CaseSpec.model_validate_json(read_regular_file(path, 64 * 1024))
    runtime = re.fullmatch(r"(?:python )?(3\.\d{1,3})(?:\.\d+)?", spec.target.runtime)
    if spec.id != path.parent.name or spec.ecosystem != "python" or runtime is None:
        raise CaseInputError("Case input must describe the selected Python case")
    if spec.target.label != f"{spec.target.os}/{spec.target.cpu}":
        raise CaseInputError("The case platform label does not match its target")
    if spec.target.image is None or spec.pins.runner_image_digest is None:
        raise CaseInputError("The case has no digest-pinned runner image")
    reference, _, existing = spec.target.image.partition("@")
    digest = spec.pins.runner_image_digest
    if existing and existing != digest:
        raise CaseInputError("The case runner image digests disagree")
    repository, colon, suffix = reference.rpartition(":")
    if colon and "/" not in suffix:
        reference = repository
    files = []
    available = 1024 * 1024
    for name in spec.oracle.files:
        data = read_regular_file(path.parent / name, available)
        if hashlib.sha256(data).hexdigest() != spec.pins.oracle_sha256[name]:
            raise CaseInputError(
                "A declared oracle file does not match its pinned digest"
            )
        available -= len(data)
        files.append((name, data))
    target = TargetSpec(
        os=spec.target.os,
        cpu=spec.target.cpu,
        runtime=f"python {runtime[1]}",
        abi="any",
    )
    validation = SuppliedValidation(
        (tuple(spec.oracle.command),), spec.oracle.expected_exit_status, tuple(files)
    )
    return (
        path.parent / "project",
        target,
        f"{reference}@{digest}",
        tuple(spec.allowed_edits),
        validation,
    )


def main(
    argv: list[str] | None = None,
    *,
    executor: CommandExecutor | None = None,
    index: IndexClient | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case",
        type=Path,
        help="Python case.json directly under benchmarks/cases/<id>",
    )
    parser.add_argument("--project", type=Path)
    parser.add_argument("--platform", help="Linux platform for the Python 3.12 target")
    parser.add_argument("--image", help="Locally cached name@sha256:digest")
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        help="Allowed project-relative edit path; repeatable",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="New directory for a successful repair",
    )
    parser.add_argument(
        "--install-policy",
        choices=("wheel-only", "allow-source"),
        default="wheel-only",
        help="Dependency install policy (default wheel-only)",
    )
    parser.add_argument(
        "--step-timeout",
        type=int,
        metavar="SECONDS",
        help=f"Maximum {MAX_STEP_SECONDS}; defaults to 60 native, 120 emulated, or 240 for emulated allow-source",
    )
    parser.add_argument(
        "--total-timeout",
        type=int,
        default=WALL_SECONDS,
        metavar="SECONDS",
        help=f"Wall-clock budget (default {WALL_SECONDS}, maximum {MAX_TOTAL_SECONDS})",
    )
    args = parser.parse_args(argv)
    for option, seconds, maximum in (
        ("--step-timeout", args.step_timeout, MAX_STEP_SECONDS),
        ("--total-timeout", args.total_timeout, MAX_TOTAL_SECONDS),
    ):
        if seconds is not None and not 1 <= seconds <= maximum:
            parser.error(f"{option} must be between 1 and {maximum} seconds")
    if args.step_timeout is not None and args.step_timeout > args.total_timeout:
        parser.error("--step-timeout cannot exceed --total-timeout")
    validation = None
    try:
        if args.case is not None:
            if args.project is not None or args.platform or args.image or args.allow:
                parser.error(
                    "--case supplies project, platform, image and allowed paths"
                )
            project, target, image, allowed, validation = case_settings(args.case)
        else:
            if args.project is None or not args.platform or not args.image:
                parser.error(
                    "provide --case or all of --project, --platform and --image"
                )
            os_name, _, cpu = args.platform.partition("/")
            target = TargetSpec(os=os_name, cpu=cpu, runtime="python 3.12", abi="any")
            project, image, allowed = args.project, args.image, tuple(args.allow)
        report = repair_project(
            project,
            target,
            image,
            allowed,
            args.output_dir,
            executor=subprocess_executor if executor is None else executor,
            index=PyPIClient() if index is None else index,
            install_policy=args.install_policy,
            step_timeout=args.step_timeout,
            wall_seconds=args.total_timeout,
            supplied_validation=validation,
        )
    except (CaseInputError, ManifestParseError) as error:
        reason = (
            sanitized_log(str(error).encode()) or "Could not read the Python manifest"
        )
        print(json.dumps({"outcome": "unavailable", "reason": reason}))
        return 2
    except (OSError, ValueError):
        print(
            json.dumps(
                {
                    "outcome": "unavailable",
                    "reason": "Invalid input or local workspace error",
                }
            )
        )
        return 2
    print(
        json.dumps(
            {
                "outcome": report.outcome,
                "reason": report.reason,
                "install_policy": report.install_policy,
                "result": report.result.model_dump(mode="json"),
                "attempts": [asdict(attempt) for attempt in report.attempts],
            },
            separators=(",", ":"),
        )
    )
    return 0 if report.outcome in {"compatible", "repaired"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
