"""Create a virtual environment and install ReproProof for development."""

import os
import subprocess
import sys
import venv
from pathlib import Path


def main() -> None:
    # Bootstrap may be launched before a supported Python is selected.
    if sys.version_info < (3, 12):  # noqa: UP036
        sys.exit("ReproProof requires Python 3.12 or newer.")

    root = Path(__file__).resolve().parents[1]
    environment = root / ".venv"
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if environment.is_dir() and Path(sys.prefix).resolve() == environment.resolve():
        python = Path(sys.executable)
    else:
        venv.create(environment, with_pip=True)
    subprocess.run(
        [str(python), "-m", "pip", "install", "-e", ".[dev]"],
        cwd=root,
        check=True,
    )


if __name__ == "__main__":
    main()
