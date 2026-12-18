"""Try a bounded Python dependency repair using a locally available pinned image."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from reproproof.adapters.python import ManifestParseError
from reproproof.classifier import sanitized_log
from reproproof.contracts import TargetSpec
from reproproof.environment import CommandExecutor, subprocess_executor
from reproproof.python_index import IndexClient, PyPIClient
from reproproof.repair import repair_project


def main(
    argv: list[str] | None = None,
    *,
    executor: CommandExecutor | None = None,
    index: IndexClient | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument(
        "--platform", required=True, help="Linux platform for the Python 3.12 target"
    )
    parser.add_argument(
        "--image", required=True, help="Locally cached name@sha256:digest"
    )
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
    args = parser.parse_args(argv)
    os_name, _, cpu = args.platform.partition("/")
    try:
        target = TargetSpec(os=os_name, cpu=cpu, runtime="python 3.12", abi="any")
        report = repair_project(
            args.project,
            target,
            args.image,
            tuple(args.allow),
            args.output_dir,
            executor=subprocess_executor if executor is None else executor,
            index=PyPIClient() if index is None else index,
        )
    except ManifestParseError as error:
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
                "result": report.result.model_dump(mode="json"),
                "attempts": [asdict(attempt) for attempt in report.attempts],
            },
            separators=(",", ":"),
        )
    )
    return 0 if report.outcome in {"compatible", "repaired"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
