"""Manually run every Python case for G2 using Docker images already cached locally."""

import argparse
import subprocess
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.check_g1_signoff import ROOT, GateError, Report
from scripts.check_g2_signoff import EVIDENCE, case_specs, check_gate
from scripts.run_g1_acceptance import Client, run_acceptance, run_cli


def check(root: Path, receipts: Path) -> Report:
    summary = check_gate(root, receipts)
    return Report(
        passed=summary["passed"],
        pending=summary["pending"],
        cases_checked=len(summary["search_seconds"]),
        errors=summary["errors"],
    )


def run_gate(root: Path, output: Path, *, cli: Client = run_cli) -> None:
    run_acceptance(root, output, cli=cli, select=case_specs, check=check)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=EVIDENCE,
        help="New directory for the G2 receipts",
    )
    options = parser.parse_args()
    try:
        run_gate(ROOT, options.output)
    except GateError as error:
        print(f"G2 acceptance stopped. {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.TimeoutExpired):
        print(
            "G2 acceptance could not complete. Check the toolchain and output directory.",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print("G2 acceptance cancelled.", file=sys.stderr)
        return 130
    print("G2 receipts written. Run scripts/check_g2_signoff.py to verify them.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
