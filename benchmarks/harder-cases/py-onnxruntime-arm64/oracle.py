"""Install the pinned packages and run the program with inputs of its own."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

PIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*==[0-9][A-Za-z0-9.+!_-]*")
PIP = [sys.executable, "-m", "pip"]
INSTALL = [*PIP, "install", "--only-binary=:all:", "-r", "requirements.txt"]
MISSING = "ERROR: No matching distribution found for "
INDEX_TROUBLE = re.compile(
    r"Retrying \(Retry\(|Could not fetch URL (?!\S+ 404 )|Temporary failure in name resolution|"
    r"Failed to establish a new connection|ReadTimeoutError|ConnectionResetError|"
    r"HTTP error [45]\d\d|5\d\d Server Error|IncompleteRead|ProtocolError"
)


def run(
    command: list[str], text: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        input=text,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )


def missing(result: subprocess.CompletedProcess[str]) -> set[str]:
    lines = (result.stdout + result.stderr).splitlines()
    return {line for line in lines if line.startswith(MISSING)}


def main() -> int:
    check = json.loads(Path(__file__).with_name("check.json").read_text("utf-8"))
    requirements = Path("requirements.txt").read_text(encoding="utf-8")
    for line in requirements.splitlines():
        requirement = line.partition("#")[0].strip()
        if requirement and not PIN.fullmatch(requirement):
            print("REPROPROOF_FAILURE_CLASS=InvalidRequirement")
            return 2

    # Tell an unreachable package index from a missing version.
    with TemporaryDirectory() as directory:
        options = ["--only-binary=:all:", "--no-deps", "--no-cache-dir"]
        precheck = run(
            [*PIP, "download", *options, "--dest", directory, "packaging==26.4"]
        )
    if precheck.returncode:
        print("INFRASTRUCTURE_ERROR")
        return 75

    install = run(INSTALL)
    if install.returncode:
        # pip shows an error page of the index only with -vv.
        again = run([*INSTALL, "--dry-run", "-vv"])
        output = install.stdout + install.stderr + again.stdout + again.stderr
        if (
            again.returncode != 1
            or missing(again) != missing(install)
            or INDEX_TROUBLE.search(output)
        ):
            print("INFRASTRUCTURE_ERROR")
            return 75
        if missing(install):
            print("REPROPROOF_FAILURE_CLASS=NoMatchingDistribution")
        return 1

    program = run([sys.executable, "-I", "-B", "app.py"], json.dumps(check["input"]))
    if program.returncode:
        return 1
    try:
        output = json.loads(program.stdout)
    except ValueError:
        return 1
    return 0 if output == check["expected"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
