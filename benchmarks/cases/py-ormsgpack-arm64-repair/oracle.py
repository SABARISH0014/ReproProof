"""Install binary dependencies and check the expected application output."""

import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

EXPECTED = '{"answer":42}'
PIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*==[0-9][A-Za-z0-9.+!_-]*")


def main() -> int:
    requirements = Path("requirements.txt").read_text(encoding="utf-8")
    for line in requirements.splitlines():
        requirement = line.partition("#")[0].strip()
        if requirement and not PIN.fullmatch(requirement):
            print("REPROPROOF_FAILURE_CLASS=InvalidRequirement")
            return 2

    with TemporaryDirectory() as directory:
        precheck = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "download",
                "--only-binary=:all:",
                "--no-deps",
                "--no-cache-dir",
                "--dest",
                directory,
                "packaging==26.4",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    if precheck.returncode:
        print("INFRASTRUCTURE_ERROR")
        return 75

    install = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--only-binary=:all:",
            "-r",
            "requirements.txt",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if install.returncode:
        diagnostics = install.stdout + install.stderr
        if any(
            line.startswith("ERROR: No matching distribution found for ")
            for line in diagnostics.splitlines()
        ):
            print("REPROPROOF_FAILURE_CLASS=NoMatchingDistribution")
        return 1

    app = subprocess.run(
        [sys.executable, "-I", "-B", "app.py"],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    if app.returncode or app.stdout.strip() != EXPECTED:
        return 1
    print(EXPECTED)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
