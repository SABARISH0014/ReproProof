import json
import random
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest
from test_repair import IMAGE, OBSERVATION, TARGET, FakeDocker

from reproproof import python_index
from reproproof.environment import probe_target
from reproproof.python_candidates import select_versions
from reproproof.python_index import (
    Distribution,
    IndexErrorResponse,
    Release,
    parse_simple_index,
)

FIXTURE = Path(__file__).parent / "fixtures/index/docs-example-excerpt.json"
PACKAGE = "sample-widget"
WHEEL = "sample_widget-{}-py3-none-any.whl"
SECRET = "raw-content-marker"


def record(filename: str, **fields: object) -> dict[str, object]:
    return {"filename": filename, "yanked": False, **fields}


def body(*files: object, **fields: object) -> dict[str, Any]:
    return {
        "meta": {"api-version": "1.4"},
        "name": PACKAGE,
        "files": list(files),
        **fields,
    }


def parse(obj: object) -> tuple[Release, ...]:
    return parse_simple_index(json.dumps(obj).encode(), package=PACKAGE)


def refused(obj: object, match: str) -> None:
    with pytest.raises(IndexErrorResponse, match=match) as caught:
        parse(obj)
    assert SECRET not in str(caught.value)


def test_documentation_excerpt() -> None:
    releases = parse_simple_index(FIXTURE.read_bytes(), package="beautifulsoup4")
    stem = "beautifulsoup4-"
    python = ">=3.6.0"
    assert releases == (
        Release("4.0.1", (Distribution(f"{stem}4.0.1.tar.gz"),)),
        Release(
            "4.12.3",
            (
                Distribution(f"{stem}4.12.3-py3-none-any.whl", False, python),
                Distribution(f"{stem}4.12.3.tar.gz", False, python),
            ),
        ),
        Release(
            "4.13.0b2",
            (
                Distribution(f"{stem}4.13.0b2-py3-none-any.whl", False, python),
                Distribution(f"{stem}4.13.0b2.tar.gz", False, python),
            ),
        ),
    )
    # The prerelease is never offered as a repair.
    assert select_versions(releases, "4.0.1", TARGET) == ("4.12.3",)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"{",
        b"\xff",
        b'{"name": "raw-content-marker", "name": "sample-widget", "files": []}',
        b'{"name": "sample-widget", "files": [{"filename": "a", "filename": "b"}]}',
        b'{"name": "sample-widget", "files": [], "size": NaN}',
        b'{"name": "sample-widget", "files": [], "size": -Infinity}',
        b"[" * 200_000,
    ],
)
def test_strict_json(data: bytes) -> None:
    with pytest.raises(IndexErrorResponse) as caught:
        parse_simple_index(data, package=PACKAGE)
    assert str(caught.value) == "Invalid package index JSON"


def test_size_limit_applies_to_recorded_data(monkeypatch: pytest.MonkeyPatch) -> None:
    assert python_index.MAX_INDEX_BYTES == 16 * 1024 * 1024
    data = json.dumps(body()).encode()
    monkeypatch.setattr(python_index, "MAX_INDEX_BYTES", len(data))
    assert parse_simple_index(data, package=PACKAGE) == ()
    with pytest.raises(IndexErrorResponse, match="exceeded 16 MiB"):
        parse_simple_index(data + b" ", package=PACKAGE)


@pytest.mark.parametrize("obj", [None, [], "text", 1])
def test_top_level_must_be_an_object(obj: object) -> None:
    refused(obj, "not an object")


@pytest.mark.parametrize("name", [None, 1, "", SECRET, "sample-widget-extra"])
def test_top_level_name_must_match(name: object) -> None:
    refused(body(name=name), "another project")


def test_requested_package_is_normalized() -> None:
    data = json.dumps(body()).encode()
    assert parse_simple_index(data, package="Sample_Widget") == ()


def test_top_level_name_with_a_lookalike_letter_is_refused() -> None:
    # The Kelvin sign lowercases to an ASCII "k".
    data = json.dumps({"name": "sample-\u212ait", "files": []}).encode()
    with pytest.raises(IndexErrorResponse, match="another project"):
        parse_simple_index(data, package="sample-kit")


def test_top_level_name_is_required_and_compared_normalized() -> None:
    missing = body()
    del missing["name"]
    refused(missing, "another project")
    assert parse(body(name="Sample_.Widget")) == ()


@pytest.mark.parametrize(
    "version", ["1.0", "1.1", "1.4", "1.99", "1.100", "1." + "9" * 40]
)
def test_any_minor_api_version_is_accepted(version: str) -> None:
    assert parse(body(meta={"api-version": version})) == ()


def test_missing_api_version_means_first_version() -> None:
    assert parse(body(meta={})) == ()
    without_meta = body()
    del without_meta["meta"]
    assert parse(without_meta) == ()


@pytest.mark.parametrize(
    "meta",
    [
        None,
        [],
        "1.0",
        *(
            {"api-version": version}
            for version in (
                None,
                1,
                1.0,
                "",
                "1",
                "1.",
                "1.0.0",
                "1.x",
                " 1.0",
                "1.0\n",
                "1.\u0661",
                "0.9",
                "2.0",
                "10.0",
                SECRET,
            )
        ),
    ],
)
def test_other_api_versions_are_refused(meta: object) -> None:
    refused(body(meta=meta), "API version")


@pytest.mark.parametrize("files", [None, {}, "text"])
def test_files_must_be_a_list(files: object) -> None:
    refused(body() | {"files": files}, "no file list")


def test_files_are_required() -> None:
    missing = body()
    del missing["files"]
    refused(missing, "no file list")


@pytest.mark.parametrize("versions", [None, {}, "1.0", [1], ["1.0", None]])
def test_versions_must_be_a_list_of_strings(versions: object) -> None:
    refused(body(versions=versions), "version list")


@pytest.mark.parametrize(
    "filename",
    [
        None,
        1,
        "",
        "x" * 256,
        "../sample_widget-1.0.tar.gz",
        "dir\\sample_widget-1.0.tar.gz",
        "C:sample_widget-1.0.tar.gz",
        "sample_widget-1.0\n.tar.gz",
        "sample_widget-1.0\x00.tar.gz",
        "sample_widg\u00e9t-1.0.tar.gz",
        SECRET + "/",
    ],
)
def test_unsafe_filenames_fail_the_response(filename: object) -> None:
    good = record(WHEEL.format("1.0"))
    refused(body(good, {"filename": filename}), "file metadata")


@pytest.mark.parametrize("entry", [None, "text", [], {}])
def test_file_records_must_be_objects_with_a_filename(entry: object) -> None:
    refused(body(entry), "file metadata")


@pytest.mark.parametrize("yanked", [None, "", 0, 1, [], {}])
def test_wrong_yanked_values_fail_the_response(yanked: object) -> None:
    refused(body(record(WHEEL.format("1.0"), yanked=yanked)), "file metadata")


def test_yanked_values() -> None:
    absent = {"filename": WHEEL.format("1.0")}
    releases = parse(
        body(
            absent,
            record(WHEEL.format("1.1"), yanked=False),
            record(WHEEL.format("1.2"), yanked=True),
            record(WHEEL.format("1.3"), yanked=SECRET),
        )
    )
    flags = [file.yanked for release in releases for file in release.files]
    assert flags == [False, False, True, True]
    assert all(type(flag) is bool for flag in flags)
    assert SECRET not in repr(releases)


@pytest.mark.parametrize("value", [1, True, [], {}, "x" * 257, " " * 257])
def test_wrong_requires_python_fails_the_response(value: object) -> None:
    refused(
        body(record(WHEEL.format("1.0"), **{"requires-python": value})),
        "file metadata",
    )


def test_requires_python_values() -> None:
    longest = ">=3." + "0" * 252
    releases = parse(
        body(
            record(WHEEL.format("1.0")),
            record(WHEEL.format("1.1"), **{"requires-python": None}),
            record(WHEEL.format("1.2"), **{"requires-python": ">=3.12"}),
            record(WHEEL.format("1.3"), **{"requires-python": longest}),
        )
    )
    assert [file.requires_python for item in releases for file in item.files] == [
        None,
        None,
        ">=3.12",
        longest,
    ]


@pytest.mark.parametrize("value", ["", " ", "\t\n"])
def test_empty_requires_python_skips_only_that_file(value: str) -> None:
    files = (
        record(WHEEL.format("1.0"), **{"requires-python": value}),
        record("sample_widget-1.0.tar.gz"),
        record(WHEEL.format("1.1"), **{"requires-python": value}),
    )
    kept = Release("1.0", (Distribution("sample_widget-1.0.tar.gz"),))
    assert parse(body(*files)) == (kept,)
    # An advertised release stays visible but offers nothing to select.
    releases = parse(body(*files, versions=["1.0", "1.1"]))
    assert releases == (kept, Release("1.1", ()))
    assert select_versions(releases, "0.9", TARGET) == ("1.0",)


@pytest.mark.parametrize(
    "filename",
    [
        # Unsupported formats.
        "sample_widget-1.1.exe",
        "sample_widget-1.1-py3.12.egg",
        "sample_widget-1.1.tar.bz2",
        "sample_widget-1.1.WHL",
        "sample_widget-1.1.tar.gz.asc",
        "README",
        # Names that cannot be parsed.
        "sample_widget-1.1-py3-none.whl",
        "sample_widget-one-py3-none-any.whl",
        "sample_widget-one.tar.gz",
        "sample_widget.tar.gz",
        # Files that parse as another project.
        "other_widget-1.1-py3-none-any.whl",
        "other_widget-1.1.tar.gz",
        "sample-widget-1.1-2.tar.gz",
    ],
)
@pytest.mark.parametrize("advertised", [{}, {"versions": ["1.0"]}])
def test_unusable_files_are_skipped(
    filename: str, advertised: dict[str, object]
) -> None:
    good = record(WHEEL.format("1.0"))
    expected = (Release("1.0", (Distribution(WHEEL.format("1.0")),)),)
    assert parse(body(record(filename), good, **advertised)) == expected
    assert parse(body(good, record(filename), **advertised)) == expected


def test_another_projects_file_is_skipped_when_its_version_is_advertised() -> None:
    releases = parse(
        body(record("other_widget-1.1-py3-none-any.whl"), versions=["1.0", "1.1"])
    )
    assert releases == (Release("1.0", ()), Release("1.1", ()))


def test_file_with_an_unadvertised_version_is_skipped() -> None:
    files = (
        record("sample_widget-1.0.tar.gz"),
        record("sample_widget-1.0.post1.tar.gz"),
    )
    kept = Release("1.0", (Distribution("sample_widget-1.0.tar.gz"),))
    assert parse(body(*files, versions=["1.0"])) == (kept,)
    # An empty list advertises nothing. Only an absent list leaves files alone.
    assert parse(body(*files, versions=[])) == ()
    assert [item.version for item in parse(body(*files))] == ["1.0", "1.0.post1"]


def test_versions_are_grouped_by_equality_and_spelled_canonically() -> None:
    files = (
        record("sample_widget-1.0.0-py3-none-any.whl"),
        record("sample_widget-1.0.tar.gz"),
        record("sample_widget-2.0.post1.tar.gz"),
    )
    grouped = (
        Release(
            "1.0",
            (
                Distribution("sample_widget-1.0.0-py3-none-any.whl"),
                Distribution("sample_widget-1.0.tar.gz"),
            ),
        ),
        Release("2.0.post1", (Distribution("sample_widget-2.0.post1.tar.gz"),)),
    )
    for ordered in (files, files[::-1]):
        assert parse(body(*ordered)) == grouped
        for labels in (["1.0.0", "1.0", "2.0-1"], ["2.0-1", "1.0", "1.0.0"]):
            assert parse(body(*ordered, versions=labels)) == grouped
    # The advertised spelling wins over the one in a filename.
    assert [
        item.version for item in parse(body(*files, versions=["1.0.0", "2.0-1"]))
    ] == ["1.0.0", "2.0.post1"]


def test_advertised_releases_without_files_are_kept() -> None:
    assert parse(body(versions=["2.0", "1.0"])) == (
        Release("1.0", ()),
        Release("2.0", ()),
    )


@pytest.mark.parametrize("label", ["", "one", "1.0-extra-text", "9" * 5000, SECRET])
def test_unparseable_version_labels_are_not_selectable(label: str) -> None:
    assert parse(body(versions=[label, "1.0"])) == (Release("1.0", ()),)


def test_identical_duplicates_are_dropped() -> None:
    same = record(WHEEL.format("1.0"), yanked="first reason")
    other_reason = record(WHEEL.format("1.0"), yanked="second reason", size=1)
    assert parse(body(same, same, other_reason)) == (
        Release("1.0", (Distribution(WHEEL.format("1.0"), True),)),
    )


@pytest.mark.parametrize(
    "change",
    [{"yanked": True}, {"requires-python": ">=3.12"}, {"requires-python": ""}],
)
@pytest.mark.parametrize("filename", [WHEEL.format("1.0"), "sample_widget-1.0.exe"])
def test_conflicting_records_fail_in_any_order(
    filename: str, change: dict[str, object]
) -> None:
    first, second = record(filename), record(filename, **change)
    refused(body(first, second), "conflicting")
    refused(body(second, first), "conflicting")


def test_unknown_fields_are_ignored() -> None:
    assert parse(
        body(
            record(WHEEL.format("1.0"), size="unexpected", hashes=None, extra=[1]),
            alternate={"a": 1},
            **{"project-status": None},
        )
    ) == (Release("1.0", (Distribution(WHEEL.format("1.0")),)),)


def test_output_is_immutable_and_independent_of_input_order() -> None:
    versions = ["1.0", "1.0.0", "1.2", "1.10", "2.0rc1", "2.0", "3.0", "bad"]
    files = [
        record(name.format(version))
        for version in ("1.0", "1.0.0", "1.2", "1.10", "2.0rc1", "2.0")
        for name in (WHEEL, "sample_widget-{}.tar.gz", "sample_widget-{}.zip")
    ]
    expected = parse(body(*files, versions=versions))
    assert [item.version for item in expected] == [
        "1.0",
        "1.2",
        "1.10",
        "2.0rc1",
        "2.0",
        "3.0",
    ]
    for item in expected:
        names = [file.filename for file in item.files]
        assert names == sorted(names)
    shuffler = random.Random(13)
    for _ in range(20):
        shuffler.shuffle(files)
        shuffler.shuffle(versions)
        assert parse(body(*files, versions=versions)) == expected
        # Without a version list, only the release that has no files is lost.
        assert parse(body(*files)) == expected[:-1]
    hash(expected)
    with pytest.raises(FrozenInstanceError):
        expected[0].version = "9.9"  # type: ignore[misc]


def test_selector_uses_parsed_metadata() -> None:
    releases = parse(
        body(
            record(WHEEL.format("2.0")),
            record(WHEEL.format("2.1rc1")),
            record(WHEEL.format("2.1"), yanked="broken"),
            record(WHEEL.format("2.2"), **{"requires-python": ">=3.13"}),
            record(WHEEL.format("2.3"), **{"requires-python": "<3.13,>=3.8"}),
            record("sample_widget-2.4-cp312-cp312-win_arm64.whl"),
            record("sample_widget-2.5-cp313-cp313-linux_aarch64.whl"),
            record("sample_widget-2.6-cp312-cp312-linux_aarch64.whl"),
            record("sample_widget-2.7-cp310-abi3-linux_aarch64.whl"),
            record(WHEEL.format("2.8")),
            versions=[f"2.{minor}" for minor in range(9)] + ["2.1rc1"],
        )
    )
    assert len(releases) == 10
    assert select_versions(releases, "2.0", TARGET, wheel_only=True) == (
        "2.3",
        "2.6",
        "2.7",
    )


def test_selector_reads_compressed_libc_tags_and_source_files() -> None:
    releases = parse(
        body(
            record(
                "sample_widget-2.1-cp312-cp312-"
                "manylinux2014_aarch64.manylinux_2_17_aarch64.whl"
            ),
            record("sample_widget-2.2-cp312-cp312-musllinux_1_2_aarch64.whl"),
            record("sample_widget-2.3.tar.gz"),
            record("sample_widget-2.4-cp312-cp312-linux_aarch64.whl"),
        )
    )
    # No libc was observed, so neither libc-specific wheel is accepted.
    assert select_versions(releases, "2.0", TARGET) == ("2.3", "2.4")
    assert select_versions(releases, "2.0", TARGET, wheel_only=True) == ("2.4",)


@pytest.mark.parametrize(
    ("family", "level", "expected"),
    [
        ("glibc", "2.36", ("2.1", "2.2")),
        ("glibc", "2.17", ("2.1",)),
        ("musl", "1.2.4", ("2.3",)),
    ],
)
def test_selector_matches_the_observed_libc(
    family: str, level: str, expected: tuple[str, ...]
) -> None:
    observation = {**OBSERVATION, "libc": {"name": family, "version": level}}
    profile = probe_target(FakeDocker(observation=observation), IMAGE, TARGET)
    stem = "sample_widget-{}-cp312-cp312-{}.whl"
    legacy = "manylinux2014_aarch64.manylinux_2_17_aarch64"
    releases = parse(
        body(
            record(stem.format("2.1", legacy)),
            record(stem.format("2.2", "manylinux_2_36_aarch64")),
            record(stem.format("2.3", "musllinux_1_2_aarch64")),
            record(stem.format("2.4", "musllinux_1_3_aarch64")),
            record(stem.format("2.5", "manylinux_2_37_aarch64")),
        )
    )
    assert select_versions(releases, "2.0", TARGET, profile=profile) == expected
