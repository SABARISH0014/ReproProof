"""Create a virtual environment and install ReproProof for development."""

import argparse
import os
import subprocess
import sys
import venv
from pathlib import Path


def main(argv: list[str] | None = None) -> None:
    # Bootstrap may be launched before a supported Python is selected.
    if sys.version_info < (3, 12):  # noqa: UP036
        sys.exit("ReproProof requires Python 3.12 or newer.")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--locked", action="store_true", help="install from the CI dependency lock"
    )
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    environment = root / ".venv"
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if environment.is_dir() and Path(sys.prefix).resolve() == environment.resolve():
        python = Path(sys.executable)
    else:
        venv.create(environment, with_pip=True)
    install = [str(python), "-m", "pip", "install"]
    editable_options = []
    if args.locked:
        subprocess.run(
            [*install, "--require-hashes", "-r", "requirements-ci.txt"],
            cwd=root,
            check=True,
        )
        editable_options = ["--no-index", "--no-build-isolation", "--no-deps"]
    subprocess.run([*install, *editable_options, "-e", ".[dev]"], cwd=root, check=True)


if __name__ == "__main__":
    main()
