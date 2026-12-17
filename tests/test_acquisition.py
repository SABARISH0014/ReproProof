import os
import stat
from pathlib import Path

import pytest

from reproproof import acquisition
from reproproof.acquisition import (
    AcquisitionError,
    AcquisitionLimits,
    SourceChanged,
    SourceLimitExceeded,
    UnsafeSource,
    acquire_local,
)
from scripts.verify_case import snapshot, tree_hash


@pytest.fixture
def source(tmp_path: Path) -> Path:
    directory = tmp_path / "source"
    directory.mkdir()
    return directory


def test_acquisition_matches_verifier_hash_and_preserves_the_source(
    source: Path,
) -> None:
    (source / "sub").mkdir()
    (source / "sub" / "empty").mkdir()
    (source / "z.txt").write_bytes(b"last")
    script = source / "sub" / "run.py"
    script.write_bytes(b"first")
    if os.name != "nt":
        script.chmod(0o755)
    before = snapshot(source)
    executable = (
        []
        if os.name == "nt"
        else [name for name, (_, mode) in before.items() if mode == 0o755]
    )
    first = acquire_local(source, workspace_parent=source.parent)
    second = acquire_local(source, workspace_parent=source.parent)
    try:
        assert first.workspace != second.workspace
        assert first.file_count == second.file_count == 2
        assert (
            first.source_tree_sha256
            == second.source_tree_sha256
            == tree_hash(before, executable)
        )
        assert (first.workspace / "sub" / "empty").is_dir()
        (first.workspace / "z.txt").write_bytes(b"edited")
        assert snapshot(source) == snapshot(second.workspace) == before
    finally:
        first.cleanup()
        second.cleanup()


def test_acquisition_skips_caches_and_reports_sorted_paths(source: Path) -> None:
    for relative in ("b/__pycache__", ".git", "a/__pycache__"):
        path = source / relative
        path.mkdir(parents=True)
        (path / "ignored").write_bytes(b"outside the file budget")
    (source / "keep").write_bytes(b"ok")
    result = acquire_local(
        source, limits=AcquisitionLimits(max_file_bytes=2, max_files=1)
    )
    try:
        assert result.skipped == (".git", "a/__pycache__", "b/__pycache__")
        assert result.file_count == 1
        assert sorted(
            path.relative_to(result.workspace).as_posix()
            for path in result.workspace.rglob("*")
        ) == ["a", "b", "keep"]
    finally:
        result.cleanup()


@pytest.mark.parametrize(
    "limits, message",
    [
        (AcquisitionLimits(max_file_bytes=2), "File size"),
        (AcquisitionLimits(max_files=1), "file count"),
        (AcquisitionLimits(max_total_bytes=5), "total size"),
    ],
)
def test_acquisition_refuses_limits(
    source: Path,
    limits: AcquisitionLimits,
    message: str,
) -> None:
    (source / "a").write_bytes(b"123")
    (source / "b").write_bytes(b"456")
    with pytest.raises(SourceLimitExceeded, match=message):
        acquire_local(source, workspace_parent=source.parent, limits=limits)
    assert list(source.parent.iterdir()) == [source]


@pytest.mark.parametrize(
    "name",
    [
        "CON",
        "prn.txt",
        "COM\u00b9",
        "lpt\u00b2.txt",
        "LPT\u00b3",
        "COM0",
        "lpt0.txt",
        "x.",
        "x ",
        "x:y",
        "CON .txt",
    ],
)
def test_rejects_unsafe_windows_components(name: str) -> None:
    assert not acquisition._safe_name(name)


@pytest.mark.skipif(
    os.name == "nt", reason="Windows already restricts creation of these paths"
)
def test_acquisition_rejects_nonportable_entry(source: Path) -> None:
    (source / "con.txt").write_bytes(b"x")
    with pytest.raises(UnsafeSource, match="Unsafe"):
        acquire_local(source)


def test_acquisition_rejects_special_files(source: Path) -> None:
    make_fifo = getattr(os, "mkfifo", None)
    if make_fifo is None:
        pytest.skip("POSIX FIFO fixture")
    make_fifo(source / "fifo")
    with pytest.raises(UnsafeSource, match="Non-regular"):
        acquire_local(source)


def test_acquisition_rejects_escaping_symlink(source: Path) -> None:
    outside = source.parent / "secret.txt"
    outside.write_bytes(b"outside")
    try:
        (source / "link").symlink_to(outside)
    except OSError as error:
        if getattr(error, "winerror", None) != 1314:
            raise
        pytest.skip("Windows symlink creation privilege is unavailable")
    with pytest.raises(UnsafeSource, match="link or junction"):
        acquire_local(source)
    assert outside.read_bytes() == b"outside"


def test_cleans_read_only_workspace_file(source: Path) -> None:
    (source / "file").write_bytes(b"x")
    result = acquire_local(source, workspace_parent=source.parent)
    (result.workspace / "file").chmod(stat.S_IREAD)
    result.cleanup()
    assert not result.workspace.exists()
    assert (source / "file").read_bytes() == b"x"


def test_directory_count_is_bounded_before_copy(source: Path) -> None:
    for index in range(3000):
        (source / f"empty-{index}").mkdir()
    with pytest.raises(SourceLimitExceeded, match="directory count"):
        acquire_local(
            source,
            workspace_parent=source.parent,
            limits=AcquisitionLimits(max_directories=10),
        )
    assert list(source.parent.iterdir()) == [source]


def test_directory_depth_is_bounded_before_copy(source: Path) -> None:
    (source / "a" / "b" / "c").mkdir(parents=True)
    with pytest.raises(SourceLimitExceeded, match="directory depth"):
        acquire_local(
            source,
            workspace_parent=source.parent,
            limits=AcquisitionLimits(max_depth=2),
        )
    assert list(source.parent.iterdir()) == [source]


@pytest.mark.parametrize(
    "names",
    [
        ("caf\u00e9.txt", "cafe\u0301.txt"),
        ("stra\u00dfe.txt", "strasse.txt"),
    ],
    ids=["nfc-equivalence", "casefold-expands-sharp-s"],
)
def test_acquisition_rejects_normalized_casefold_collisions(
    source: Path, names: tuple[str, str]
) -> None:
    first, second = names
    (source / first).touch()
    try:
        (source / second).touch(exist_ok=False)
    except FileExistsError:
        pytest.skip("The filesystem already treats these names as equivalent")
    with pytest.raises(UnsafeSource, match="ambiguous source name"):
        acquire_local(source, workspace_parent=source.parent)


@pytest.mark.skipif(os.name != "nt", reason="Windows digest mode policy")
def test_windows_digest_ignores_executable_metadata(
    source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (source / "file").write_bytes(b"x")
    original = snapshot(source)

    def reported_executables(
        *args: object, **kwargs: object
    ) -> dict[str, tuple[str, int]]:
        return {name: (digest, 0o755) for name, (digest, _) in original.items()}

    monkeypatch.setattr(acquisition, "snapshot", reported_executables)
    report = acquire_local(source, workspace_parent=source.parent)
    try:
        assert report.source_tree_sha256 == tree_hash(original, [])
        assert report.source_tree_sha256 != tree_hash(original, ["file"])
    finally:
        report.cleanup()


def test_acquisition_detects_changes_and_removes_incomplete_copy(
    source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = source / "file"
    path.write_bytes(b"before")
    real_snapshot = acquisition.snapshot

    def change_after_snapshot(
        *args: object, **kwargs: object
    ) -> dict[str, tuple[str, int]]:
        captured = real_snapshot(source, paths=[path])
        path.write_bytes(b"edited")
        return captured

    monkeypatch.setattr(acquisition, "snapshot", change_after_snapshot)
    with pytest.raises(SourceChanged):
        acquire_local(source, workspace_parent=source.parent)
    assert list(source.parent.iterdir()) == [source]


def test_acquisition_rejects_workspace_inside_source(source: Path) -> None:
    with pytest.raises(UnsafeSource, match="outside"):
        acquire_local(source, workspace_parent=source)
    with pytest.raises(AcquisitionError):
        acquire_local(source / "missing")
