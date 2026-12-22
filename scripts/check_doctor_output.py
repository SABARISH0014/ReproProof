"""Run the CI doctor smoke check and validate its public JSON output."""

import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.report_schema import load_json, validate_report_schema

SCHEMA = Path(__file__).resolve().parents[1] / "docs/reports/doctor-v1.schema.json"


def invoke(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(args, capture_output=True, timeout=360, check=False)


def check_doctor_output(
    run: Callable[[Sequence[str]], subprocess.CompletedProcess[bytes]] = invoke,
) -> None:
    result = run(("reproproof", "doctor", "--json"))
    if result.returncode not in (0, 1):
        raise ValueError("Unexpected doctor exit status")
    # Decode explicitly so JSON's byte encoding detection cannot accept UTF-16.
    text = result.stdout.decode("utf-8")
    validate_report_schema(text, SCHEMA)
    if load_json(text)["ready"] != (result.returncode == 0):
        raise ValueError("Doctor readiness disagrees with exit status")


if __name__ == "__main__":
    try:
        check_doctor_output()
    except (ValueError, OSError, subprocess.TimeoutExpired):
        # Never print raw doctor output or an exception carrying it.
        raise SystemExit("Doctor smoke check failed.") from None
    print("Doctor JSON matches its published schema.")
