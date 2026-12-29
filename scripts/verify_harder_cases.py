"""Verify all harder cases one after another and end with a short table.

All options go to verify_case.py unchanged. Only that script knows the fixes.
The table and the result files must not reach a session that works on the searches.
"""

import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "benchmarks" / "harder-cases"
VERIFIER = ROOT / "scripts" / "verify_case.py"


def verify_one(case: str, options: Sequence[str]) -> str:
    """Return "passed" or the name of the problem."""
    done = subprocess.run(
        [sys.executable, str(VERIFIER), case, *options],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    try:
        result = str(json.loads(done.stdout)["result"])
    except (ValueError, KeyError, TypeError):
        return "NoAnswer"
    if (result == "passed") is not (done.returncode == 0):
        return "NoAnswer"
    return result


def main(
    argv: list[str] | None = None,
    verify: Callable[[str, Sequence[str]], str] = verify_one,
) -> int:
    options = sys.argv[1:] if argv is None else argv
    cases = sorted(path.name for path in CASES.iterdir() if path.is_dir())
    rows = []
    try:
        for number, case in enumerate(cases, start=1):
            print(f"{number} of {len(cases)}: {case}", flush=True)
            started = perf_counter()
            result = verify(case, options)
            rows.append((case, result, f"{perf_counter() - started:.0f} s"))
    except KeyboardInterrupt:
        print("Stopped by you.")
    width = max(map(len, cases), default=0)
    print()
    for case, result, seconds in rows:
        print(f"{case:<{width}}  {seconds:>6}  {result}")
    passed = sum(result == "passed" for _, result, _ in rows)
    print(f"\n{passed} of {len(cases)} cases passed")
    return 0 if cases and passed == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
