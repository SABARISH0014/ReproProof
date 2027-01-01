"""The private side of the comparison: settings, lock and new result folders.

Everything here is outside the repository. The settings hold only paths, so that every
command fits into one short line. No message repeats a path or another value.
"""

import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts import measure_harder_cases as measuring

# One fixed place, so that no other setting can start a second count of requests.
HOME = Path.home() / "reproproof-comparison"
SETTINGS = "settings.txt"
NAMES = {
    "key_file": "the file with your API keys",
    "fixed_versions": "the folder with the limits and the index data",
    "output": "a folder for all private results of the comparison",
    "first_results": "the first measuring of the harder cases",
    "later_results": "the measuring of the positions 9 to 18",
    "repeated_first_results": "the repeated first measuring",
    "repeated_later_results": "the repeated measuring of the positions 9 to 18",
}
# Only read. The output may not be inside them.
INPUTS = tuple(name for name in NAMES if name not in ("key_file", "output"))


class Stop(RuntimeError):
    """The command cannot go on. Its text may stand on the screen."""


@dataclass(frozen=True)
class Settings:
    values: dict[str, str]

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<{len(self.values)} settings>)"

    def _absolute(self, name: str) -> Path:
        value = self.values.get(name, "")
        if not value:
            raise Stop(f"The setting {name} is empty")
        path = Path(value)
        if not path.is_absolute():
            raise Stop(f"The setting {name} is not a full path")
        return path

    def key_file(self) -> Path:
        """Only passed on to the code that loads keys. It has checks of its own."""
        return self._absolute("key_file")

    def folder(self, name: str) -> Path:
        path = self._outside(name)
        if not path.is_dir():
            raise Stop(f"The folder of the setting {name} does not exist")
        return path

    def _outside(self, name: str) -> Path:
        try:
            return measuring.outside_repository(self._absolute(name))
        except measuring.MeasuringStopped:
            raise Stop(f"The setting {name} must be outside the repository") from None

    def output(self) -> Path:
        path = self._outside("output")
        for name in INPUTS:
            if self.values.get(name) and path.is_relative_to(self._outside(name)):
                raise Stop(f"The output is inside the folder of the setting {name}")
        path.mkdir(parents=True, exist_ok=True)
        return path


def write_template(home: Path) -> bool:
    """Write an empty settings file. An existing one is never changed."""
    home.mkdir(parents=True, exist_ok=True)
    lines = ["# Write one full path after each =. Keep every other line as it is."]
    for name, meaning in NAMES.items():
        lines += ["", f"# {meaning}", f"{name} = "]
    try:
        with (home / SETTINGS).open("x", encoding="utf-8") as stream:
            stream.write("\n".join(lines) + "\n")
    except FileExistsError:
        return False
    return True


def load_settings(home: Path) -> Settings:
    try:
        text = (home / SETTINGS).read_bytes().decode("utf-8-sig")
    except FileNotFoundError:
        raise Stop(
            "There are no settings yet. Run: python scripts/run_comparison.py settings"
        ) from None
    except (OSError, UnicodeError):
        raise Stop("The settings file cannot be read as text") from None
    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.strip().startswith("#"):
            continue
        name, equals, value = line.partition("=")
        name = name.strip()
        if not equals or name not in NAMES or name in values:
            raise Stop(f"Line {number} of the settings file is not understood")
        values[name] = value.strip().strip('"').strip()
    return Settings(values)


@contextmanager
def only_one(home: Path) -> Iterator[None]:
    """Let one command run at a time. The system frees the lock, also after a crash."""
    home.mkdir(parents=True, exist_ok=True)
    with (home / "lock").open("a+b") as stream:
        stream.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Stop("Another command of the comparison is running") from None
        yield


def new_folder(output: Path, kind: str) -> Path:
    """Make a folder with the date and time as its name. No old one is used again."""
    parent = output / kind
    parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for number in range(1, 1_000):
        # Zeros, so that the names stay in the order of time.
        path = parent / f"{stamp}-{number:03}"
        try:
            path.mkdir()
        except FileExistsError:
            continue
        return path
    raise Stop("No new result folder could be made")


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("A name occurs twice")
    return value


def parse(data: bytes) -> Any:
    """Read JSON. A name that occurs twice is an error, because one would be lost."""
    return json.loads(data, object_pairs_hook=_unique)


def save(path: Path, value: object) -> None:
    write(path, (json.dumps(value, indent=2) + "\n").encode())


def keep(path: Path) -> None:
    """Wait until a file of the product is on the disk, before its hash is saved."""
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())


def write(path: Path, data: bytes) -> None:
    """Replace the file in one step and wait until it is on the disk."""
    temporary = path.with_name(path.name + ".tmp")
    for item in (path, temporary):
        measuring.outside_repository(item)
    path.parent.mkdir(parents=True, exist_ok=True)
    # An old temporary file may be a link to a file of another folder.
    temporary.unlink(missing_ok=True)
    with temporary.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
