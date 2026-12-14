"""Find ConanCenter recipe validation gaps for a fixed GCC 14 arm64 profile."""

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
INNER = ROOT / "scripts/conan_probe_inner.py"
REQUIREMENTS = ROOT / "fixtures/toolchains/cpp/requirements-tools.txt"
DEFAULT_IMAGE = "python:3.12.16-slim"
IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]*(?:@sha256:[0-9a-f]{64})?")
DEFAULT_PACKAGES = (
    "glaze",
    "boost-ext-ut",
    "ctre",
    "mp-units",
    "magic_enum",
    "tl-expected",
    "nlohmann_json",
    "etl",
    "outcome",
    "cli11",
    "cxxopts",
    "argparse",
    "unordered_dense",
    "frozen",
    "range-v3",
    "expected-lite",
    "reflect-cpp",
    "daw_header_libraries",
    "rapidjson",
    "eigen",
)
PROFILE = """[settings]
os=Linux
arch=armv8
compiler=gcc
compiler.version=14
compiler.libcxx=libstdc++11
compiler.cppstd=gnu17
build_type=Release
"""
BOOTSTRAP = """set -eu
seconds=$(python -c 'import json; print(int(json.load(open("/in/request.json"))["timeout"]))')
exec timeout -k 5s "$seconds" sh -e <<'BOOTSTRAP'
python -m venv /tmp/tools
/tmp/tools/bin/python -m pip install --require-hashes --only-binary=:all: -r /in/requirements-tools.txt >&2
exec /tmp/tools/bin/python /in/conan_probe_inner.py /in/request.json /in/profile
BOOTSTRAP
"""
Runner = Callable[[list[str], int], subprocess.CompletedProcess[str]]


def run_container(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    # Inherit stderr for live progress, and reserve stdout for the report.
    return subprocess.run(
        command,
        timeout=timeout,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def discover(
    packages: list[str],
    max_versions: int,
    include_prereleases: bool,
    image: str,
    timeout: int,
    runner: Runner,
) -> dict[str, Any]:
    if not IMAGE.fullmatch(image):
        raise ValueError("Invalid Docker image reference")
    with TemporaryDirectory(prefix="reproproof-conan-input-") as temporary:
        inputs = Path(temporary).resolve()
        shutil.copyfile(INNER, inputs / "conan_probe_inner.py")
        shutil.copyfile(REQUIREMENTS, inputs / "requirements-tools.txt")
        (inputs / "profile").write_text(PROFILE, encoding="utf-8", newline="\n")
        request = {
            "packages": packages,
            "max_versions": max_versions,
            "include_prereleases": include_prereleases,
            "timeout": timeout,
        }
        (inputs / "request.json").write_text(json.dumps(request), encoding="utf-8")
        command = [
            "docker",
            "run",
            "--rm",
            "--platform",
            "linux/arm64",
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
            "-v",
            f"{inputs}:/in:ro",
            image,
            "sh",
            "-c",
            BOOTSTRAP,
        ]
        result = runner(command, timeout)
        if result.stderr:
            print(
                result.stderr,
                file=sys.stderr,
                end="" if result.stderr.endswith("\n") else "\n",
            )
        if result.returncode == 124:
            raise subprocess.TimeoutExpired(command, timeout)
        if result.returncode:
            raise ValueError(f"Conan probe container exited {result.returncode}")
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            raise ValueError("Conan probe did not return valid JSON") from None
        if not isinstance(payload, dict):
            raise TypeError("Conan probe did not return a JSON object")
        return payload


def main(argv: list[str] | None = None, *, runner: Runner | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packages", nargs="*")
    parser.add_argument("--packages-file", type=Path)
    parser.add_argument("--max-versions", type=int, default=10)
    parser.add_argument("--include-prereleases", action="store_true")
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument(
        "--timeout",
        type=int,
        default=3600,
        help="overall timeout in seconds (default: 3600)",
    )
    args = parser.parse_intermixed_args(argv)
    if min(args.max_versions, args.timeout) < 1:
        parser.error("--max-versions and --timeout must be positive")
    names = args.packages
    if args.packages_file is not None:
        try:
            lines = args.packages_file.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError) as error:
            parser.error(str(error))
        names.extend(name for line in lines if (name := line.partition("#")[0].strip()))
        if not names:
            parser.error("The package list is empty.")
    if runner is None:
        if shutil.which("docker") is None:
            print("Docker is not on PATH.", file=sys.stderr)
            return 1
        runner = run_container
    try:
        report = discover(
            names or list(DEFAULT_PACKAGES),
            args.max_versions,
            args.include_prereleases,
            args.image,
            args.timeout,
            runner,
        )
    except subprocess.TimeoutExpired as error:
        if error.stderr:
            stderr = (
                error.stderr.decode("utf-8", errors="replace")
                if isinstance(error.stderr, bytes)
                else error.stderr
            )
            print(stderr.rstrip("\n"), file=sys.stderr)
        print(f"Conan probe timed out after {args.timeout} seconds.", file=sys.stderr)
        return 1
    except (OSError, TypeError, ValueError) as error:
        print(f"Conan probe failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
