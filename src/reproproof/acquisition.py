"""Copy a bounded local source tree into a disposable workspace."""

import os
import shutil
import stat
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import gettempdir, mkdtemp

from reproproof.source_tree import (
    SourceMismatch,
    is_link,
    read_regular_file,
    snapshot,
    tree_hash,
)

SKIP_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".venv",
        "node_modules",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".env",
    }
)
WINDOWS_DEVICES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {
        f"{prefix}{digit}"
        for prefix in ("COM", "LPT")
        for digit in "0123456789\u00b9\u00b2\u00b3"
    }
)


def exclusion_category(name: str) -> str | None:
    key = name.casefold()
    if key in (".git", ".hg", ".svn"):
        return "version control"
    if key == ".env" or key.startswith(".env."):
        return "environment files"
    if key in SKIP_NAMES or key.endswith(".pyc"):
        return "caches and installed dependencies"
    return None


class AcquisitionError(ValueError):
    """The project could not be acquired safely."""


class UnsafeSource(AcquisitionError):
    """A project or destination path is unsafe."""


class SourceLimitExceeded(AcquisitionError):
    """A configured source limit was exceeded."""


class SourceChanged(AcquisitionError):
    """The source changed during acquisition."""


@dataclass(frozen=True)
class AcquisitionLimits:
    max_file_bytes: int = 8 * 1024 * 1024
    max_files: int = 10_000
    max_total_bytes: int = 128 * 1024 * 1024
    max_directories: int = 10_000
    max_depth: int = 64

    def __post_init__(self) -> None:
        if (
            min(
                self.max_file_bytes,
                self.max_files,
                self.max_total_bytes,
                self.max_directories,
                self.max_depth,
            )
            < 1
        ):
            raise SourceLimitExceeded("Acquisition limits must be positive")


@dataclass(frozen=True)
class AcquiredProject:
    workspace: Path
    source_tree_sha256: str
    file_count: int
    skipped: tuple[str, ...]

    def cleanup(self) -> None:
        try:
            _remove_workspace(self.workspace)
        except FileNotFoundError:
            return
        except OSError as error:
            raise AcquisitionError("Could not clean up the source workspace") from error


def _remove_workspace(workspace: Path) -> None:
    def retry(
        operation: Callable[[str], object], path: str, error: BaseException
    ) -> None:
        if not isinstance(error, PermissionError):
            raise error
        Path(path).chmod(stat.S_IREAD | stat.S_IWRITE)
        operation(path)

    shutil.rmtree(workspace, onexc=retry)


@dataclass(frozen=True)
class _Inventory:
    files: dict[Path, int]
    directories: tuple[Path, ...]
    skipped: tuple[str, ...]


def _safe_name(name: str) -> bool:
    return (
        name.partition(".")[0].rstrip(" ").upper() not in WINDOWS_DEVICES
        and not name.endswith((".", " "))
        and all(ord(char) >= 32 and char not in '<>:"/\\|?*' for char in name)
    )


def _inventory(source: Path, limits: AcquisitionLimits) -> _Inventory:
    info = source.lstat()
    if is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise UnsafeSource("The source must be a regular directory")
    pending = [(source, 0)]
    directories: list[Path] = []
    files: dict[Path, int] = {}
    skipped: list[str] = []
    total_bytes = 0
    while pending:
        directory, depth = pending.pop()
        if directory.resolve(strict=True) != directory:
            raise UnsafeSource("A source directory traverses a link")
        names: set[str] = set()
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                relative = path.relative_to(source).as_posix()
                key = unicodedata.normalize("NFC", path.name).casefold()
                if exclusion_category(key) is not None:
                    skipped.append(relative)
                    continue
                if not _safe_name(path.name) or key in names:
                    raise UnsafeSource(f"Unsafe or ambiguous source name: {relative}")
                names.add(key)
                info = path.lstat()
                if is_link(info):
                    raise UnsafeSource(f"Source link or junction: {relative}")
                if stat.S_ISDIR(info.st_mode):
                    if len(directories) >= limits.max_directories:
                        raise SourceLimitExceeded(
                            "Source directory count limit exceeded"
                        )
                    if depth >= limits.max_depth:
                        raise SourceLimitExceeded(
                            "Source directory depth limit exceeded"
                        )
                    directories.append(path)
                    pending.append((path, depth + 1))
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise UnsafeSource(f"Non-regular source entry: {relative}")
                if info.st_size > limits.max_file_bytes:
                    raise SourceLimitExceeded(f"File size limit exceeded: {relative}")
                files[path] = info.st_size
                total_bytes += info.st_size
                if len(files) > limits.max_files:
                    raise SourceLimitExceeded("Source file count limit exceeded")
                if total_bytes > limits.max_total_bytes:
                    raise SourceLimitExceeded("Source total size limit exceeded")
    return _Inventory(
        dict(sorted(files.items())), tuple(sorted(directories)), tuple(sorted(skipped))
    )


def acquire_local(
    project: Path,
    *,
    workspace_parent: Path | None = None,
    limits: AcquisitionLimits = AcquisitionLimits(),
) -> AcquiredProject:
    """Snapshot and copy the included source files, then verify both trees."""
    try:
        if is_link(project.lstat()):
            raise UnsafeSource("The source root cannot be a link or junction")
        source = project.resolve(strict=True)
        parent = (workspace_parent or Path(gettempdir())).resolve(strict=True)
        if parent.is_relative_to(source):
            raise UnsafeSource("The workspace must be outside the source tree")
        inventory = _inventory(source, limits)

        def read(path: Path) -> bytes:
            if path.parent.resolve(strict=True) != path.parent:
                raise UnsafeSource("A source path traverses a link")
            size = inventory.files[path]
            data = read_regular_file(path, size)
            if len(data) != size:
                raise SourceChanged("Source file size changed during acquisition")
            return data

        before = snapshot(source, paths=inventory.files, read_file=read)
        workspace = Path(mkdtemp(prefix="reproproof-source-", dir=parent))
        try:
            for directory in inventory.directories:
                (workspace / directory.relative_to(source)).mkdir()
            for path in inventory.files:
                relative = path.relative_to(source)
                data = read(path)
                destination = workspace / relative
                with destination.open("xb") as stream:
                    stream.write(data)
                destination.chmod(
                    0o644 if os.name == "nt" else before[relative.as_posix()][1]
                )

            if inventory != _inventory(source, limits) or before != snapshot(
                source, paths=inventory.files, read_file=read
            ):
                raise SourceChanged("Source changed during acquisition")
            copied = snapshot(workspace)
            executables = (
                []
                if os.name == "nt"
                else [name for name, (_, mode) in before.items() if mode == 0o755]
            )
            digest = tree_hash(before, executables)
            if tree_hash(copied, executables) != digest:
                raise SourceChanged("Workspace does not match the source snapshot")
            return AcquiredProject(workspace, digest, len(before), inventory.skipped)
        except BaseException as error:
            try:
                _remove_workspace(workspace)
            except OSError:
                error.add_note("The incomplete source workspace could not be removed")
            raise
    except SourceMismatch as error:
        raise SourceChanged("Source changed during acquisition") from error
    except AcquisitionError:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        raise AcquisitionError(
            "Could not acquire the local source directory"
        ) from error
