"""Source snapshots and the canonical golden-case tree digest."""

import hashlib
import os
import stat
from collections.abc import Callable, Iterable
from pathlib import Path


class SourceMismatch(ValueError):
    pass


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def read_regular_file(path: Path, limit: int) -> bytes:
    """Read a bounded regular file and detect replacement or modification during the read."""
    before = path.lstat()
    if is_link(before) or not stat.S_ISREG(before.st_mode) or before.st_size > limit:
        raise SourceMismatch("Expected a regular file within the size limit")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise SourceMismatch("The file changed before it was opened")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    current = path.lstat()
    if (
        len(data) > limit
        or len(data) != before.st_size
        or is_link(current)
        or not os.path.samestat(after, current)
        or (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
        != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        != (current.st_size, current.st_mtime_ns, current.st_ctime_ns)
    ):
        raise SourceMismatch("The file changed during the read")
    return data


def snapshot(
    project: Path,
    *,
    paths: Iterable[Path] | None = None,
    read_file: Callable[[Path], bytes] = Path.read_bytes,
) -> dict[str, tuple[str, int]]:
    if project.is_symlink() or project.is_junction() or not project.is_dir():
        raise SourceMismatch
    files = {}
    for path in sorted(project.rglob("*") if paths is None else paths):
        relative = path.relative_to(project).as_posix()
        if (
            path.is_symlink()
            or path.is_junction()
            or "\n" in relative
            or "\r" in relative
        ):
            raise SourceMismatch
        if path.is_file():
            files[relative] = (
                hashlib.sha256(read_file(path)).hexdigest(),
                0o755 if path.stat().st_mode & stat.S_IXUSR else 0o644,
            )
        elif not path.is_dir() or paths is not None:
            raise SourceMismatch
    return files


def tree_hash(files: dict[str, tuple[str, int]], executable_files: list[str]) -> str:
    executable = set(executable_files)
    if not executable.issubset(files):
        raise SourceMismatch
    manifest = "".join(
        f"{digest}  {'0755' if name in executable else '0644'}  {name}\n"
        for name, (digest, _) in sorted(files.items())
    )
    return hashlib.sha256(manifest.encode()).hexdigest()
