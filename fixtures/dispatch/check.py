"""Run the approved dispatch fixture and write its two-file checksum manifest."""

import hashlib
import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter


def main() -> int:
    requirement = Path(__file__).with_name("requirements.txt")
    check = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "import idna; assert idna.encode('bücher.example') == b'xn--bcher-kva.example'"
    )
    with TemporaryDirectory() as target:
        started = perf_counter()
        install = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--require-hashes",
                "--no-deps",
                "--only-binary=:all:",
                "--no-cache-dir",
                "--target",
                target,
                "-r",
                str(requirement),
            ],
            check=False,
        )
        install_seconds = perf_counter() - started
        exit_status = install.returncode
        check_seconds = None
        if exit_status == 0:
            started = perf_counter()
            exit_status = subprocess.run(
                [sys.executable, "-I", "-c", check, target], check=False
            ).returncode
            check_seconds = perf_counter() - started

    result = {
        "requested_label": os.environ["S3_TARGET_OS"],
        "os": platform.system(),
        "architecture": platform.machine(),
        "python_version": platform.python_version(),
        "exit_status": exit_status,
        "timings": {"install_seconds": install_seconds, "check_seconds": check_seconds},
    }
    Path("result.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8"
    )
    lines = [
        f"{hashlib.sha256(Path(name).read_bytes()).hexdigest()}  {name}\n"
        for name in ("env.json", "result.json")
    ]
    Path("checksums.txt").write_text("".join(lines), encoding="utf-8")
    return exit_status


if __name__ == "__main__":
    raise SystemExit(main())
