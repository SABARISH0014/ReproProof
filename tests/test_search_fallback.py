import importlib
import json
import random
import re
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest
from test_cli import invoke_plain, plain_text
from test_repair import FAILED, IMAGE, MANIFEST, TARGET, FakeDocker, FakeIndex
from test_search_loop import ORACLE, TimedDocker, repair

from reproproof import search_fallback
from reproproof.classifier import classify
from reproproof.environment import CommandResult
from reproproof.execution import STEP_OUTPUT_LIMIT
from reproproof.job_output import ARCHIVE, LIMITED_NOTE, JobReport
from reproproof.jobs import JobRequest, JobService
from reproproof.repair import RepairReport, repair_project
from reproproof.requirements_files import (
    decode_as_pip,
    requirements_includes,
    unsafe_include,
)
from reproproof.search_control import Budget, Meter
from reproproof.search_fallback import FallbackReason, LineKind, find_fallback
from reproproof.search_loop import DEFAULT_LIMITS, SearchOutcome, read_log
from reproproof.search_structures import Termination
from scripts.report_schema import validate_report_schema

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "docs/reports/v1.schema.json"
PLAIN = b"sample-widget==2.0"
PINNED = re.compile(rb"^\xef?\xbb?\xbf?sample-widget[^=\r\n]*==([0-9.]+)", re.MULTILINE)


class FileDocker(FakeDocker):
    """Find the pin on any line, and keep the files that each install used."""

    def __init__(self, passing: str | None = "2.1", **options: Any) -> None:
        options.setdefault("oracle_results", [CommandResult(0)] * 4)
        super().__init__(passing, **options)
        self.files: list[dict[str, bytes]] = []

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] != "exec" or "pip" not in argv:
            return super().__call__(argv, timeout=timeout, output_limit=output_limit)
        assert tuple(argv[-2:]) == ("-r", MANIFEST)
        project = self.containers[argv[2]]
        self.workspaces.append(project)
        self.files.append(
            {path.name: path.read_bytes() for path in project.glob("*.txt")}
        )
        match = PINNED.search(self.files[-1][MANIFEST])
        pin = match[1].decode() if match else ""
        self.installs.append(pin)
        if pin == "2.0":
            return self.baseline
        if pin == self.passing:
            self.installed.add(argv[2])
            return CommandResult(0)
        return FAILED


def run_job(
    folder: Path,
    files: dict[str, bytes],
    docker: FakeDocker,
    index: FakeIndex | None = None,
) -> tuple[JobReport, Path]:
    project = folder / "source"
    project.mkdir(parents=True)
    for name, data in files.items():
        (project / name).write_bytes(data)
    output = folder / "output"
    service = JobService(executor=docker, index=index or FakeIndex())
    request = JobRequest(output, project=project, target="linux/arm64", image=IMAGE)
    report = service.run(service.submit(request))
    assert {path.name: path.read_bytes() for path in project.iterdir()} == files
    validate_report_schema((output / "report.json").read_bytes(), SCHEMA)
    return report, output


def everything(output: Path) -> bytes:
    return b"".join(
        path.read_bytes() for path in output.rglob("*") if path.suffix != ".zip"
    )


UNREADABLE = [
    (b"-r more.txt", LineKind.INCLUDE),
    (b"--requirement=more.txt", LineKind.INCLUDE),
    (b"-c limits.txt", LineKind.INCLUDE),
    (b"--prefer-binary", LineKind.OPTION),
    (b"--index-url https://packages.invalid/simple", LineKind.PACKAGE_INDEX),
    (b"--extra-index-url=https://packages.invalid/simple", LineKind.PACKAGE_INDEX),
    (b"-i https://packages.invalid/simple", LineKind.PACKAGE_INDEX),
    (b"--find-links wheels", LineKind.PACKAGE_INDEX),
    (b"other @ https://host.invalid/other-1.0.whl", LineKind.DIRECT_URL),
    (b"https://host.invalid/other-1.0.whl", LineKind.DIRECT_URL),
    (b"-e .", LineKind.EDITABLE),
    (b"--editable=./tool", LineKind.EDITABLE),
    (b"other==1.0 --config-settings x=y", LineKind.REQUIREMENT_OPTIONS),
    (b"./wheels/other.whl", LineKind.OTHER),
]


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
@pytest.mark.parametrize(("line", "kind"), UNREADABLE)
def test_one_plain_pin_is_repaired_beside_an_unreadable_line(
    tmp_path: Path, line: bytes, kind: LineKind, ending: bytes
) -> None:
    original = ending.join(
        (b"# note", line, b"  third==3  # kept", PLAIN, b"", b"z>=1")
    )
    files = {MANIFEST: original, "more.txt": b"other==1\n", "limits.txt": b"a<2\n"}
    docker = FileDocker()
    report, output = run_job(tmp_path, files, docker)
    assert report.outcome == "repaired" and report.repair_method == "single-pass"
    assert report.repair_validation == "limited"
    assert report.search is not None and not report.search.runs
    assert report.search.status is Termination.UNSUPPORTED
    assert report.fallback is not None
    assert report.fallback.model_dump(mode="json") == {
        "reasons": ["unrelated unreadable line"],
        "unreadable_lines": [{"line": 2, "kind": kind.value}],
        "unchecked_includes": [],
    }
    # Only the version changes. Every other byte stays, also the line endings.
    repaired = original.replace(PLAIN, b"sample-widget==2.1")
    with ZipFile(output / ARCHIVE) as archive:
        assert archive.read(MANIFEST) == repaired
        assert {name: archive.read(name) for name in files if name != MANIFEST} == {
            name: data for name, data in files.items() if name != MANIFEST
        }
    # Both clean runs installed the whole file.
    assert docker.installs == ["2.0", "2.1", "2.1"]
    assert docker.files[0] == files
    assert docker.files[1] == docker.files[2] == {**files, MANIFEST: repaired}


@pytest.mark.parametrize(
    ("line", "reasons"),
    [
        (b"sample-widget[extra]==2.0", ["extras"]),
        (b"sample-widget==2.0 ; python_version > '3'", ["marker"]),
        (b"sample-widget==2.0  # pinned", ["comment"]),
        (
            b"sample-widget[extra]==2.0; python_version > '3' # x",
            ["extras", "marker", "comment"],
        ),
        (b"\xef\xbb\xbfsample-widget==2.0", ["byte order mark"]),
        (b"\xef\xbb\xbfsample-widget[extra]==2.0", ["extras", "byte order mark"]),
        (
            b"\xef\xbb\xbfsample-widget==2.0\n--pre",
            ["unrelated unreadable line", "byte order mark"],
        ),
    ],
)
def test_lines_the_search_cannot_edit_use_one_pass(
    tmp_path: Path, line: bytes, reasons: list[str]
) -> None:
    original = line + b"\r\nother==3\n"
    report, output = repair(tmp_path, FileDocker(), manifest=original)
    assert report.outcome == "repaired" and report.method == "single-pass"
    assert report.repair_validation == "full"
    assert report.fallback is not None
    assert [reason.value for reason in report.fallback.reasons] == reasons
    published = (output / "project" / MANIFEST).read_bytes()
    assert published == original.replace(b"2.0", b"2.1", 1)


def test_a_job_does_not_publish_a_diff_with_a_byte_order_mark(tmp_path: Path) -> None:
    # The report never allowed this mark in a diff, before the search as well.
    files = {MANIFEST: b"\xef\xbb\xbf" + PLAIN + b"\n"}
    report, output = run_job(tmp_path, files, FileDocker())
    assert report.outcome == "unavailable" and not (output / ARCHIVE).exists()
    assert report.reason == "The dependency diff contains unsafe text"
    assert report.repair_validation is None


def conflict() -> CommandResult:
    return CommandResult(
        1,
        stderr=(
            b"ERROR: Cannot install other==1.0 and sample-widget==2.0 because these "
            b"package versions have conflicting dependencies.\n\n"
            b"The conflict is caused by:\n"
            b"    The user requested sample-widget==2.0\n"
            b"    other 1.0 depends on sample-widget>=3\n\n"
            b"ERROR: ResolutionImpossible: for help visit https://pip.pypa.io/en/"
            b"latest/topics/dependency-resolution/#dealing-with-dependency-conflicts\n"
        ),
    )


REFUSED: dict[str, tuple[dict[str, bytes], CommandResult]] = {
    # pip ends a line at more characters than the manifest reader does.
    **{
        f"hidden after {name}": (
            {MANIFEST: PLAIN + f"\n--pre\n# note{mark}sample-widget>=1\n".encode()},
            FAILED,
        )
        for name, mark in {
            "a form feed": "\x0c",
            "a vertical tab": "\x0b",
            "a carriage return": "\r",
            "a file separator": "\x1c",
            "a next line mark": "\x85",
            "a line separator": "\u2028",
        }.items()
    },
    **{
        f"include hidden after {name}": (
            {
                MANIFEST: PLAIN + before + b"-r more.txt\n",
                "more.txt": b"sample-widget\n",
            },
            FAILED,
        )
        for name, before in {
            "a form feed": b"\n--pre\n# note\x0c",
            "a carriage return": b"\n--pre\n# note\r",
            "a comment beside a requirement": b"\n--pre\nother==1 # n\x0c",
            "the pin's own comment": b" # why\x0c",
        }.items()
    },
    # Such a line could not be recorded.
    "an option that only pip sees": (
        {MANIFEST: PLAIN + b"\n--pre\n# note\x0c--no-index\n"},
        FAILED,
    ),
    "a missing include that only pip sees": (
        {MANIFEST: PLAIN + b"\n--pre\n# note\x0c-r gone.txt\n"},
        FAILED,
    ),
    **{
        f"other include for pip, {name}": (
            {
                MANIFEST: data,
                "named.txt": b"sample-widget>=1\n",
                "na": b"sample-widget\n",
            },
            FAILED,
        )
        for name, data in {
            "backslash first": PLAIN + b"\n\\-r named.txt\\\n\n",
            "indented": PLAIN + b"\n-r na\\\n med2.txt\n",
            "carriage return first": PLAIN + b"\n\r-r named.txt\n",
            "separator first": PLAIN + b"\n\xe2\x80\xa8--requirement=gone.txt\n",
            "two backslashes": PLAIN + b"\n\\\\\n-r named.txt",
            "missing file": b"\\\\\n-r gone.txt\n" + PLAIN + b"\n\n ",
        }.items()
    },
    # pip reads the word after an option as its value, even `--`.
    "option that takes the marker": (
        {
            MANIFEST: PLAIN + b"\n--find-links -- -r pins.txt\n",
            "pins.txt": b"sample-widget>=1\n",
        },
        FAILED,
    ),
    "the same in an included file": (
        {
            MANIFEST: PLAIN + b"\n-r outer.txt\n",
            "outer.txt": b"--find-links -- -r pins.txt\n",
            "pins.txt": b"sample-widget>=1\n",
        },
        FAILED,
    ),
    "comment after a continued include": (
        {
            MANIFEST: PLAIN + b"\n-r outer.txt\n",
            "outer.txt": b"-r pins.txt\\\n# explanatory comment\n",
            "pins.txt": b"sample-widget>=1\n",
        },
        FAILED,
    ),
    **{
        f"unclear option {number}": (
            {MANIFEST: PLAIN + b"\n" + line + b"\n", "ok.txt": b"x\n"},
            FAILED,
        )
        for number, line in enumerate(
            (
                b"--req ok.txt",
                b"-r 'ok.txt'",
                b'--find-links "a b"',
                b"-f -r ok.txt",
                b"--find-links",
                b"--pre=yes",
                b"--unknown",
                b"--",
                b"-r ok\\.txt",
                b"--find-links https://host.invalid/${NAME}",
                b"${NAME}",
            )
        )
    },
    **{
        f"other encoding, {name}": (
            {MANIFEST: first + PLAIN + b"\n--pre\n" + last + b"\n"},
            FAILED,
        )
        for name, first, last in (
            ("escapes", b"# coding: unicode_escape\n", b"# \\x0asample-widget>=1"),
            ("second line", b"# x\n# -*- coding: utf-7 -*-\n", b"# +AAo-"),
            ("unknown", b"# coding=nothing\n", b""),
            ("not text", b"# coding: rot13\n", b""),
            ("slow", b"# coding: punycode\n", b""),
            ("latin", b"# coding: latin-1 \xc3\xa9\n", b""),
        )
    },
    **{
        f"named again in {name}": (
            {MANIFEST: PLAIN + b"\n-r pins.txt\n", "pins.txt": data},
            FAILED,
        )
        for name, data in {
            "utf-16": "sample-widget>=1\n".encode("utf-16"),
            "utf-16-be": b"\xfe\xff" + "sample-widget>=1\n".encode("utf-16-be"),
            "utf-32": "sample-widget>=1\n".encode("utf-32"),
            "cp1252": b"# coding: cp1252\n# caf\xe9\nsample-widget>=1\n",
            "utf-7": b"# coding: utf-7\nsample+AC0-widget>=1\n",
            "an unread codec": b"# coding: punycode\nx\n",
            "no known encoding": b"other==1 # caf\xe9\n",
        }.items()
    },
    "utf-16 credential over two lines": (
        {
            MANIFEST: PLAIN + b"\n-r pins.txt\n",
            "pins.txt": (
                "--index-url https://me:\\\nhunter2syn@host.invalid/simple\n"
            ).encode("utf-16"),
        },
        FAILED,
    ),
    "split name in an included file": (
        {
            MANIFEST: PLAIN + b"\n-r more.txt\n",
            "more.txt": b"sample-\\\nwidget>=1\n",
        },
        FAILED,
    ),
    "hidden after an include": (
        {MANIFEST: PLAIN + b"\n-r more.txt\x0csample-widget>=1\n", "more.txt": b"x\n"},
        FAILED,
    ),
    "hidden in an included file": (
        {
            MANIFEST: PLAIN + b"\n-r more.txt\n",
            "more.txt": b"# note\x0csample-widget>=1\n",
        },
        FAILED,
    ),
    "open last line": (
        {MANIFEST: PLAIN + b"\n--pre\nsample-\\\nwidget>=1\\\n"},
        FAILED,
    ),
    "include and editable": (
        {
            MANIFEST: PLAIN
            + b"\n-r more.txt -e git+https://host.invalid/sample-widget.git\n",
            "more.txt": b"x\n",
        },
        FAILED,
    ),
    "url query": (
        {MANIFEST: PLAIN + b"\nother @ https://host.invalid/a.whl?api_key=synthetic\n"},
        FAILED,
    ),
    # The package appears a second time.
    "included": (
        {MANIFEST: PLAIN + b"\n-r more.txt\n", "more.txt": b"Sample.Widget>=1\n"},
        FAILED,
    ),
    "constrained": (
        {MANIFEST: b"-c limits.txt\n" + PLAIN, "limits.txt": b"sample_widget<3\n"},
        FAILED,
    ),
    "included twice": (
        {
            MANIFEST: PLAIN + b"\n-r a.txt\n",
            "a.txt": b"x==1\n-c b.txt\n",
            "b.txt": b"sample-widget\n",
        },
        FAILED,
    ),
    "url in an included file": (
        {
            MANIFEST: PLAIN + b"\n-r more.txt\n",
            "more.txt": b"https://host.invalid/sample_widget-2.0-py3-none-any.whl\n",
        },
        FAILED,
    ),
    "direct url": (
        {MANIFEST: PLAIN + b"\nSample_Widget @ https://host.invalid/a.whl\n"},
        FAILED,
    ),
    "encoded url": (
        {MANIFEST: PLAIN + b"\nhttps://host.invalid/Sample%2DWidget-2.whl\n"},
        FAILED,
    ),
    "editable": (
        {MANIFEST: PLAIN + b"\n-e git+https://host.invalid/sample-widget.git\n"},
        FAILED,
    ),
    "duplicate": ({MANIFEST: PLAIN + b"\n--pre\n" + PLAIN + b"\n"}, FAILED),
    # Not a plain line, beside a line nobody could read.
    "extras": ({MANIFEST: b"sample-widget[x]==2.0\n--pre\n"}, FAILED),
    "marker": ({MANIFEST: PLAIN + b"; python_version > '3'\n--pre\n"}, FAILED),
    "comment": ({MANIFEST: PLAIN + b" # x\n-r more.txt\n"}, FAILED),
    "range": ({MANIFEST: b"sample-widget>=2.0\n--pre\n"}, FAILED),
    # The log is not good enough.
    "conflict": ({MANIFEST: PLAIN + b"\nother==1.0\n--pre\n"}, conflict()),
    "conflict with extras": (
        {MANIFEST: b"sample-widget[x]==2.0\nother==1.0\n"},
        conflict(),
    ),
    "another request": (
        {MANIFEST: PLAIN + b"\n--pre\n"},
        CommandResult(
            1,
            stderr=FAILED.stderr.replace(b"sample-widget==2.0", b"sample-widget>=2.5"),
        ),
    ),
    **{
        f"cut log, {name}": (
            {MANIFEST: line},
            CommandResult(1, stdout=b"\n" * STEP_OUTPUT_LIMIT, stderr=FAILED.stderr),
        )
        for name, line in {
            "option": PLAIN + b"\n--pre\n",
            "extras": b"sample-widget[x]==2.0\n",
            "mark": b"\xef\xbb\xbf" + PLAIN,
        }.items()
    },
}


@pytest.mark.parametrize("name", REFUSED)
def test_the_fallback_makes_no_edit(tmp_path: Path, name: str) -> None:
    files, baseline = REFUSED[name]
    docker, index = FileDocker(baseline=baseline), FakeIndex()
    report, output = run_job(tmp_path, files, docker, index)
    assert report.outcome == "not_repaired" and report.repair_method == "search"
    assert report.fallback is None and report.repair_validation is None
    assert len(docker.installs) == 1 and not index.calls
    assert not (output / ARCHIVE).exists()


SECRET = "hunter2-synthetic"
CREDENTIALS = {
    "direct url": f"other @ https://me:{SECRET}@host.invalid/a.whl",
    "index": f"--extra-index-url https://me:{SECRET}@host.invalid/simple",
    "query": f"other @ https://host.invalid/a.whl?token={SECRET}",
    "editable": f"-e git+https://me:{SECRET}@host.invalid/x.git#egg=x",
}


@pytest.mark.parametrize("included", [False, True])
@pytest.mark.parametrize("line", CREDENTIALS.values(), ids=CREDENTIALS)
def test_a_credential_gets_no_edit_and_is_never_shown(
    tmp_path: Path, line: str, included: bool
) -> None:
    text = PLAIN + b"\n" + line.encode() + b"\n"
    files = {MANIFEST: text}
    if included:
        files = {MANIFEST: PLAIN + b"\n-r more.txt\n", "more.txt": line.encode()}
    docker, index = FileDocker(), FakeIndex()
    report, output = run_job(tmp_path / "job", files, docker, index)
    assert report.outcome == "unavailable" and not docker.installs and not index.calls
    assert SECRET.encode() not in everything(output)
    # The job refuses the file first. The repair itself must be safe as well, also
    # if pip prints the address.
    project = tmp_path / "direct"
    project.mkdir()
    for name, data in files.items():
        (project / name).write_bytes(data)
    loud = CommandResult(
        1, f"Looking in links: {line}\n".encode(), line.encode() + b"\n" + FAILED.stderr
    )
    docker = FileDocker(baseline=loud)
    direct = repair_project(
        project,
        TARGET,
        IMAGE,
        (MANIFEST,),
        tmp_path / "result",
        executor=docker,
        index=index,
        search=DEFAULT_LIMITS,
    )
    assert direct.outcome == "not_repaired" and direct.fallback is None
    assert docker.installs == ["2.0"] and not index.calls
    assert SECRET not in repr(direct)


def test_an_unchecked_include_is_recorded(tmp_path: Path) -> None:
    files = {MANIFEST: b"--pre\n" + PLAIN + b"\n-r missing.txt\n-r ok.txt\n"}
    files["ok.txt"] = b"other==1\n"
    report, _ = run_job(tmp_path, files, FileDocker())
    assert report.outcome == "repaired" and report.fallback is not None
    assert report.fallback.unchecked_includes == (3,)
    assert [item.line for item in report.fallback.unreadable_lines] == [1, 3, 4]


@pytest.mark.parametrize(
    "value",
    ["../out.txt", "https://host.invalid/a.txt", "C:/a.txt", "/a.txt"],
)
def test_an_include_outside_the_project_is_not_read(tmp_path: Path, value: str) -> None:
    (tmp_path / "out.txt").write_bytes(PLAIN)
    manifest = f"sample-widget==2.0\n-r {value}\n"
    fallback = look(tmp_path, manifest)
    assert fallback is not None and fallback.unchecked_includes == (2,)


def test_includes_that_never_end_are_not_followed_forever(tmp_path: Path) -> None:
    project = tmp_path / "source"
    project.mkdir()
    (project / "loop.txt").write_bytes(b"-r loop.txt\n-r requirements.txt\nother==1\n")
    # The file includes itself, so the package is named a second time.
    assert look(tmp_path, "sample-widget==2.0\n-r loop.txt\n") is None
    (project / "loop.txt").write_bytes(b"-r loop.txt\nother==1\n")
    fallback = look(tmp_path, "sample-widget==2.0\n-r loop.txt\n")
    assert fallback is not None and not fallback.unchecked_includes
    for number in range(12):
        (project / f"d{number}.txt").write_text(f"-r d{number + 1}.txt\n")
    (project / "d12.txt").write_bytes(b"x\n")
    fallback = look(tmp_path, "sample-widget==2.0\n-r d0.txt\n")
    assert fallback is not None and fallback.unchecked_includes == (2,)
    many = "".join(f"-r m{number}.txt\n" for number in range(70))
    for number in range(70):
        (project / f"m{number}.txt").write_bytes(b"x\n")
    (project / "many.txt").write_text(many)
    fallback = look(tmp_path, "sample-widget==2.0\n-r many.txt\n")
    assert fallback is not None and fallback.unchecked_includes == (2,)


def ended(tmp_path: Path, manifest: str) -> SearchOutcome:
    docker = FileDocker(baseline=FAILED)
    folder = tmp_path / "ended"
    (folder / "source").mkdir(parents=True, exist_ok=True)
    report, _ = repair(folder, docker, manifest=b"sample-widget\n")
    assert report.search is not None and report.fallback is None
    assert report.search.result.status is Termination.UNSUPPORTED
    return report.search


def look(tmp_path: Path, manifest: str, **changes: Any) -> Any:
    project = tmp_path / "source"
    project.mkdir(exist_ok=True)
    (project / MANIFEST).write_text(manifest, encoding="utf-8", newline="")
    log = read_log(classify(FAILED.stderr, "python"), FAILED.stderr)
    outcome = replace(ended(tmp_path, manifest), **changes)
    return find_fallback(project, manifest, log, outcome)


@pytest.mark.parametrize(
    "manifest", ["sample-widget[x]==2.0\n", "sample-widget==2.0\n--pre\n"]
)
def test_the_fallback_never_follows_a_candidate(tmp_path: Path, manifest: str) -> None:
    assert look(tmp_path, manifest) is not None
    searched, _ = repair(
        tmp_path / "other", FakeDocker("2.2"), supplied_validation=None
    )
    assert searched.search is not None
    first = searched.search.runs[:1]
    assert look(tmp_path, manifest, runs=first) is None
    assert look(tmp_path, manifest, generated=1) is None
    result = ended(tmp_path, manifest).result
    meter = Meter(Budget(1, 1, 1, 1))
    asked = replace(result, meter=meter, expanded=1)
    assert look(tmp_path, manifest, result=asked) is None
    for status in Termination:
        if status in (Termination.UNSUPPORTED, Termination.VERIFIED):
            continue
        assert (
            look(tmp_path, manifest, result=replace(result, meter=meter, status=status))
            is None
        )


@pytest.mark.parametrize(
    "line",
    [b"sample-widget[x]==2.0\n", b"\xef\xbb\xbf" + PLAIN, PLAIN + b"\n--pre\n"],
)
def test_no_candidate_run_is_followed_by_the_other_method(
    tmp_path: Path, line: bytes
) -> None:
    # A plain package was tried first, and failed. The second one has extras.
    docker = FileDocker("9.9")
    report, _ = repair(tmp_path, docker, manifest=PLAIN + b"\nother[x]==1.0\n")
    assert report.search is not None and report.search.runs
    assert report.method == "search" and report.fallback is None
    labels = [attempt.label for attempt in report.attempts]
    assert not any(label.startswith("pin-") for label in labels)
    docker = FileDocker("9.9")
    single, _ = repair(tmp_path / "single", docker, manifest=line)
    assert single.method == "single-pass" and single.search is not None
    assert not single.search.runs and single.outcome == "not_repaired"
    assert single.repair_validation is None


def test_the_fallback_shares_the_time_limit(tmp_path: Path) -> None:
    class SlowDocker(FileDocker, TimedDocker):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
            if "pip" in argv:
                self.clock += 250
            return result

    docker = SlowDocker()
    report, output = repair(
        tmp_path, docker, manifest=PLAIN + b"\n--pre\n", clock=lambda: docker.clock
    )
    # The confirmation ends after the limit, so nothing is published.
    assert report.method == "single-pass" and not output.exists()
    assert report.outcome != "repaired" and docker.clock <= 750


POOL = [
    *(line.decode() for line, _ in UNREADABLE),
    "other==1.0",
    "tool[x]>=2",
    "# comment",
    "",
    "Sample_Widget @ https://host.invalid/a.whl",
    "-r named.txt",
    "-r missing.txt",
    "sample-widget<9",
]
PINS = [
    "sample-widget==2.0",
    "sample-widget == 2.0",
    "sample-widget[x]==2.0",
    "sample-widget==2.0 ; python_version > '3'",
    "sample-widget==2.0 # why",
]


def same_as_today(seed: int, folder: Path) -> str:
    """The fallback edits what the present method edits, or nothing."""
    pick = random.Random(seed)
    lines = [pick.choice(POOL) for _ in range(pick.randint(0, 4))]
    pin = pick.choice(PINS)
    place = pick.randint(0, len(lines))
    lines.insert(place, pin)
    endings = [pick.choice(["\n", "\n", "\n", "\r\n"]) for _ in lines]
    if pick.random() < 0.5:
        endings = [endings[0]] * len(lines)
    text = "".join(line + end for line, end in zip(lines, endings, strict=True))
    if pick.random() < 0.2:
        text = "\ufeff" + text
    manifest = text.encode()
    reports: list[tuple[RepairReport, FileDocker, bytes | None]] = []
    for search in (DEFAULT_LIMITS, None):
        project = folder / str(search is None) / "source"
        project.mkdir(parents=True)
        (project / "more.txt").write_bytes(b"other==1\n")
        (project / "limits.txt").write_bytes(b"other<2\n")
        (project / "named.txt").write_bytes(b"sample-widget\n")
        docker = FileDocker(pick.choice(["2.1", "2.1", "2.2"]) if search else "2.1")
        docker.passing = "2.1"
        report, output = repair(
            project.parent,
            docker,
            manifest=manifest,
            search=search,
            supplied_validation=ORACLE if seed % 2 else None,
        )
        path = output / "project" / MANIFEST
        reports.append((report, docker, path.read_bytes() if path.exists() else None))
    (new, runs, published), (_, today, today_published) = reports
    named_again = any(
        "ample" in line or line == "-r named.txt"
        for number, line in enumerate(lines)
        if number != place
    )
    assert (new.fallback is not None) is (new.method == "single-pass")
    if new.fallback is None:
        assert new.method == "search"
        return "search" if new.outcome == "repaired" else "none"
    assert new.search is not None and not new.search.runs
    # Nothing the present method could not do, and the same edit if it edits.
    assert runs.installs == today.installs and published == today_published
    assert not named_again
    assert new.fallback.reasons
    if FallbackReason.UNREADABLE_LINE in new.fallback.reasons:
        assert pin in PINS[:2] and new.fallback.unreadable_lines
        assert new.fallback.unchecked_includes == tuple(
            number for number, line in enumerate(lines, 1) if line == "-r missing.txt"
        )
    else:
        assert not new.fallback.unreadable_lines
    if published is not None:
        before, after = manifest.split(b"\n"), published.split(b"\n")
        assert len(before) == len(after)
        changed = [
            number for number, line in enumerate(before) if line != after[number]
        ]
        assert changed == [place]
        assert after[place] == before[place].replace(b"2.0", b"2.1", 1)
    text = json.dumps(new.fallback.record())
    assert "invalid" not in text and "more.txt" not in text
    return "fallback"


@pytest.mark.parametrize("block", range(4))
def test_the_fallback_never_does_more_than_today(tmp_path: Path, block: int) -> None:
    seen = set()
    for seed in range(block * 60, block * 60 + 60):
        try:
            seen.add(same_as_today(seed, tmp_path / str(seed)))
        except BaseException as error:
            error.add_note(f"seed {seed}")
            raise
    assert seen == {"search", "fallback", "none"}


@pytest.mark.parametrize("line", [PLAIN + b"\n", b"sample-widget[x]==2.0\n"])
@pytest.mark.parametrize("declared", [False, True])
def test_a_repair_without_an_oracle_is_labelled_everywhere(
    tmp_path: Path, line: bytes, declared: bool
) -> None:
    project = tmp_path / "source"
    project.mkdir()
    (project / MANIFEST).write_bytes(line)
    if declared:
        (project / "pytest.ini").write_bytes(b"[pytest]\n")
    output = tmp_path / "output"
    result = invoke_plain(
        [
            "repair",
            "--project",
            str(project),
            "--target",
            "linux/arm64",
            "--image",
            IMAGE,
            "--output-dir",
            str(output),
            "--json",
        ],
        JobService(executor=FileDocker(), index=FakeIndex()),
    )
    assert result.exit_code == 0
    report = JobReport.model_validate_json(result.stdout)
    assert report.outcome == "repaired" and report.repair_validation == "limited"
    assert LIMITED_NOTE in plain_text(result.stderr).replace("\n", " ")
    assert report.reason.startswith(LIMITED_NOTE)
    for name in ("report.json", "report.html", "logs.txt", "RUN.txt"):
        assert LIMITED_NOTE in (output / name).read_text(encoding="utf-8")
    page = (output / "report.html").read_text(encoding="utf-8")
    assert f"<p>{LIMITED_NOTE}</p>" in page
    assert report.search is not None
    if report.repair_method == "search":
        assert report.search.status is Termination.LIMITED_VALIDATION
        assert "Single-pass" not in result.stderr
    else:
        assert "Single-pass method used instead of the search: extras." in result.stderr


def test_the_schema_rejects_a_wrong_repair_validation(tmp_path: Path) -> None:
    report, _ = run_job(tmp_path, {MANIFEST: PLAIN + b"\n"}, FileDocker())
    document = report.model_dump(mode="json")
    validate_report_schema(json.dumps(document), SCHEMA)
    document["repair_validation"] = "full"
    with pytest.raises(ValueError, match="published JSON Schema"):
        validate_report_schema(json.dumps(document), SCHEMA)
    document |= {
        "outcome": "not_repaired",
        "state": "failure",
        "archive_sha256": None,
        "repair_validation": "limited",
    }
    document["result"]["verified"] = False
    with pytest.raises(ValueError, match="published JSON Schema"):
        validate_report_schema(json.dumps(document), SCHEMA)
    with pytest.raises(ValueError, match="Only a repaired report"):
        JobReport.model_validate_json(json.dumps(document))
    # Reports written before version 0.2.0 have none of the four fields.
    for name in ("repair_method", "repair_validation", "search", "fallback"):
        del document[name]
    JobReport.model_validate_json(json.dumps(document))
    validate_report_schema(json.dumps(document), SCHEMA)


@pytest.mark.parametrize(
    "manifest", ["sample-widget[x]==2.0\n", "sample-widget==2.0\n--pre\n"]
)
def test_each_doubt_about_the_log_stops_the_fallback_alone(
    tmp_path: Path, manifest: str
) -> None:
    project = tmp_path / "source"
    project.mkdir()
    log = read_log(classify(FAILED.stderr, "python"), FAILED.stderr)
    outcome = ended(tmp_path, manifest)
    assert find_fallback(project, manifest, log, outcome) is not None
    failure = log.failure
    wanted = failure.requirements[0]
    other = replace(wanted, package="other")
    for doubtful in (
        replace(log, capped=True),
        *(
            replace(log, failure=replace(failure, **change))
            for change in (
                {"category": "conflict"},
                {"precision": "inferred"},
                {"fully_named": False},
                {"requirements": ()},
                {"requirements": (wanted, other)},
                {"requirements": (other,)},
            )
        ),
    ):
        assert find_fallback(project, manifest, doubtful, outcome) is None


@pytest.mark.parametrize(
    "value",
    ["https://host.invalid/a.txt", "a.txt:hidden", "C:a.txt", "/a.txt", "a\0.txt"],
)
def test_an_include_that_is_no_plain_path_is_unsafe(value: str) -> None:
    assert unsafe_include(value)
    assert not unsafe_include("folder/a.txt") and not unsafe_include("../a.txt")


@pytest.mark.parametrize("space", ["", "  "])
@pytest.mark.parametrize("ending", ["\n", "\r\n"])
@pytest.mark.parametrize("included", [False, True])
@pytest.mark.parametrize(
    "line",
    [
        "--extra-index-url https://me:hun|ter2syn@host.invalid/simple",
        "other @ https://host.invalid/a.whl?tok|en=ter2syn",
        "-r ok.txt --index-url https://me:hun|ter2syn@host.invalid/simple",
    ],
)
def test_a_credential_split_over_two_lines_gets_no_edit(
    tmp_path: Path, line: str, included: bool, ending: str, space: str
) -> None:
    secret = line.replace("|", f"\\{ending}{space}") + ending
    pin = f"sample-widget==2.0{ending}"
    files = {MANIFEST: (pin + secret).encode(), "ok.txt": b"x\n"}
    if included:
        files = {
            MANIFEST: f"{pin}-r more.txt{ending}".encode(),
            "more.txt": secret.encode(),
            "ok.txt": b"x\n",
        }
    docker, index = FileDocker(), FakeIndex()
    report, output = run_job(tmp_path, files, docker, index)
    assert report.outcome == "not_repaired" and report.fallback is None
    assert docker.installs == ["2.0"] and not index.calls
    assert b"ter2syn" not in everything(output)


def test_included_files_are_read_once_and_within_the_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "source"
    project.mkdir()
    for number in range(40):
        (project / f"m{number}.txt").write_bytes(b"other==1\n")
    (project / "a.txt").write_text("".join(f"-r m{n}.txt\n" for n in range(40)))
    read: list[str] = []
    real = search_fallback.read_regular_file

    def count(path: Path, limit: int) -> bytes:
        read.append(path.name)
        return real(path, limit)

    monkeypatch.setattr(search_fallback, "read_regular_file", count)
    lines = "".join(f"-r a.txt\n-c m{number}.txt\n" for number in range(40))
    manifest = "sample-widget==2.0\n" + lines
    log = read_log(classify(FAILED.stderr, "python"), FAILED.stderr)
    outcome = ended(tmp_path, manifest)
    fallback = find_fallback(project, manifest, log, outcome)
    assert fallback is not None and not fallback.unchecked_includes
    assert len(fallback.unreadable_lines) == 80
    assert len(read) == len(set(read)) == 41
    read.clear()
    late = find_fallback(project, manifest, log, outcome, lambda: len(read) > 5)
    assert late is None and len(read) == 6
    monkeypatch.setattr(search_fallback, "READ_LIMIT", 20)
    small = find_fallback(
        project, "sample-widget==2.0\n-r m1.txt\n-r m2.txt\n-r m3.txt\n", log, outcome
    )
    assert small is not None and small.unchecked_includes == (4,)


@pytest.mark.parametrize("end", ["\n", "\r\n", "\f", "\r"])
def test_a_credential_split_in_an_included_file_is_found(
    tmp_path: Path, end: str
) -> None:
    project = tmp_path / "source"
    project.mkdir()
    text = f"--index-url https://me:hun\\{end}ter2syn@host.invalid/simple\n"
    (project / "more.txt").write_bytes(text.encode())
    assert look(tmp_path, "sample-widget==2.0\n-r more.txt\n") is None


def test_an_included_comment_may_name_the_package(tmp_path: Path) -> None:
    project = tmp_path / "source"
    project.mkdir()
    text = b"# sample-widget is pinned elsewhere\nother==1 # not sample-widget\n"
    (project / "more.txt").write_bytes(text)
    assert look(tmp_path, "sample-widget==2.0\n-r more.txt\n") is not None


def test_a_long_address_is_checked_quickly(tmp_path: Path) -> None:
    project = tmp_path / "source"
    project.mkdir()
    (project / "more.txt").write_bytes(b"--find-links " + b"://" * 50_000 + b"\n")
    manifest = "sample-widget==2.0\n-r more.txt\n"
    log = read_log(classify(FAILED.stderr, "python"), FAILED.stderr)
    outcome = ended(tmp_path, manifest)
    # A check that grows with the square of the length needs about 30 seconds.
    started = time.perf_counter()
    assert find_fallback(project, manifest, log, outcome) is not None
    assert time.perf_counter() - started < 10


def test_no_include_that_pip_reads_is_missed(tmp_path: Path) -> None:
    """Random joins, comments and spaces, compared with the way pip reads them."""
    project = tmp_path / "source"
    project.mkdir()
    (project / "named.txt").write_bytes(b"sample-widget>=1\n")
    (project / "ok.txt").write_bytes(b"other==1\n")
    log = read_log(classify(FAILED.stderr, "python"), FAILED.stderr)
    outcome = ended(tmp_path, "")
    pick = random.Random(18)
    pieces = ["-r ", "-c ", "named.txt", "ok.txt", "gone.txt", "\\", "\\\n", "\n"]
    pieces += [" ", "#", " # ", "--pre", "other==1", "\r\n", "\\\\\n", "\t"]
    allowed = 0
    for _ in range(6000):
        parts = ["\nsample-widget==2.0\n"]
        for _ in range(pick.randint(1, 6)):
            parts.insert(pick.randint(0, len(parts)), pick.choice(pieces))
        text = "".join(parts)
        fallback = find_fallback(project, text, log, outcome)
        if fallback is None:
            continue
        allowed += 1
        includes = list(requirements_includes(text.encode()))
        assert "named.txt" not in includes, text
        kinds = [item.kind for item in fallback.unreadable_lines]
        assert bool(includes) is (LineKind.INCLUDE in kinds), text
        # Every file but the harmless one is missing, so it must be recorded.
        assert bool(set(includes) - {"ok.txt"}) is bool(fallback.unchecked_includes)
    assert allowed > 500


@pytest.mark.parametrize("plain", [False, True])
def test_a_credential_in_another_encoding_is_never_shown(
    tmp_path: Path, plain: bool
) -> None:
    address = r"https\x3a\x2f\x2fme:hunter2syn\x40host.invalid/simple"
    option = f"--index-url {address}"
    # Without an unreadable line the search itself must refuse the file.
    last = rf"# \x0a{option}" if plain else option
    text = f"# coding: unicode_escape\nsample-widget==2.0\n{last}\n"
    docker, index = FileDocker(), FakeIndex()
    report, output = run_job(tmp_path, {MANIFEST: text.encode()}, docker, index)
    assert report.outcome == "not_repaired" and report.fallback is None
    assert report.search is not None
    assert report.search.status is Termination.UNSUPPORTED
    assert docker.installs == ["2.0"] and not index.calls
    assert b"hunter2syn" not in everything(output)


@pytest.mark.parametrize(
    "first",
    [
        "# -*- coding: utf-8 -*-",
        "# -*- coding: utf-8-sig -*-",
        "# coding: UTF8 \u00e9",
        "# coding: latin-1",
        "# coding: utf-7",
        "# x",
    ],
)
def test_a_harmless_encoding_line_is_accepted(tmp_path: Path, first: str) -> None:
    text = f"{first}\nsample-widget==2.0\n--pre\n# coding: utf-7\n"
    report, _ = run_job(tmp_path, {MANIFEST: text.encode()}, FileDocker())
    assert report.outcome == "repaired" and report.fallback is not None


def test_ordinary_files_are_still_repaired(tmp_path: Path) -> None:
    lines = (
        "# Main requirements, see https://host.invalid/?page=1",
        "--index-url https://packages.invalid/simple --trusted-host packages.invalid",
        "--extra-index-url=https://other.invalid/simple",
        "-r more.txt -c limits.txt",
        "-rmore.txt",
        "sample-widget==2.0",
        "other==1.0 --hash=sha256:" + "0" * 64,
        "# Written by Zo\u00eb, \u4f60\u597d",
        "third[extra]>=2 ; python_version > '3'  # why",
        "-e ./tool",
        "--no-binary :all:",
    )
    files = {
        MANIFEST: "\r\n".join(lines).encode(),
        "more.txt": "fourth==1 # not sample-widget, caf\u00e9\n--pre\n".encode(),
        "limits.txt": b"fourth<2\n",
    }
    report, _ = run_job(tmp_path, files, FileDocker())
    assert report.outcome == "repaired" and report.fallback is not None
    assert [item.line for item in report.fallback.unreadable_lines] == [
        2, 3, 4, 5, 7, 10, 11,
    ]  # fmt: skip
    assert not report.fallback.unchecked_includes


def test_a_comment_never_joins_the_line_before_it() -> None:
    text = b"-r pins.txt\\\n# why\n-c a.txt\\\n  # why\n"
    assert list(requirements_includes(text)) == ["pins.txt", "a.txt"]


@pytest.mark.parametrize("first", ["utf-8-sig", "latin-1", "UTF8"])
def test_the_search_accepts_a_harmless_encoding_line(
    tmp_path: Path, first: str
) -> None:
    text = f"# -*- coding: {first} -*-\nsample-widget==2.0\n"
    report, _ = run_job(tmp_path, {MANIFEST: text.encode()}, FileDocker())
    assert report.outcome == "repaired" and report.repair_method == "search"


@pytest.mark.parametrize(
    ("line", "read"),
    [
        ("-r ok.txt -c named.txt", True),
        ("-c named.txt -r ok.txt", True),
        ("-r ok.txt -r named.txt", True),
        ("-c ok.txt --constraint=named.txt", True),
        ("-e . -r named.txt", True),
        ("-r named.txt -r ok.txt", False),
        ("-c ok.txt -r named.txt", False),
        ("--pre -c named.txt", False),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
def test_only_the_file_that_pip_reads_counts(
    tmp_path: Path, line: str, read: bool, nested: bool
) -> None:
    project = tmp_path / "source"
    project.mkdir()
    (project / "named.txt").write_bytes(b"sample-widget>=1\n")
    (project / "ok.txt").write_bytes(b"other>=1\n")
    (project / "outer.txt").write_text(line + "\n")
    manifest = f"sample-widget==2.0\n{'-r outer.txt' if nested else line}\n"
    fallback = look(tmp_path, manifest)
    assert (fallback is not None) is read
    if fallback is not None:
        assert not fallback.unchecked_includes


@pytest.mark.parametrize("codec", ["punycode", "Punycode"])
def test_a_slow_codec_is_not_used(codec: str) -> None:
    data = f"# coding: {codec}\nother==1-".encode()
    # Its time grows with the square of the length, and a file may be large.
    assert data.decode(codec)
    assert decode_as_pip(data) is None


def pip_reads(path: Path) -> list[str]:
    """Return what the installed pip reads from a file and the files it includes."""
    # Imported by name because pip has no public way to do this.
    reader: Any = importlib.import_module("pip._internal.req.req_file")
    return [item.requirement for item in reader.parse_requirements(str(path), None)]


SPLITTERS = "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
# Lines that pip reads in another way than they look, and what it finds there.
TRICKS = {
    "no-break space": ("-r ok.txt\u00a0--find-links=/../named.txt", "sample-widget>=1"),
    "variable": ("-r ${WIDGET_LIST}", "sample-widget>=1"),
    "continuation": ("-r nam\\\ned.txt", "sample-widget>=1"),
    "crlf continuation": ("-r nam\\\r\ned.txt", "sample-widget>=1"),
    "quoted name": ('-r "named.txt"', "sample-widget>=1"),
    "single quotes": ("-r 'named.txt'", "sample-widget>=1"),
    "backslash in a name": ("-r nam\\ed.txt", "sample-widget>=1"),
    **{
        f"comment with {splitter!a}": (f"# note{splitter}third==1", "third==1")
        for splitter in SPLITTERS
    },
}


@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("name", TRICKS)
def test_a_line_that_pip_reads_differently_gets_no_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, depth: int
) -> None:
    monkeypatch.setenv("WIDGET_LIST", "named.txt")
    line, hidden = TRICKS[name]
    project = tmp_path / "source"
    # pip opens the odd path below through this folder.
    (project / "ok.txt\u00a0--find-links=").mkdir(parents=True)
    (project / "ok.txt").write_bytes(b"other==1\n")
    (project / "named.txt").write_bytes(b"sample-widget>=1\n")
    texts = ["sample-widget==2.0\n--pre\n", "other>=1\n", "other<9\n"]
    names = [MANIFEST, "first.txt", "second.txt"]
    for level in range(depth):
        texts[level] += f"-r {names[level + 1]}\n"
    before = texts[depth]
    texts[depth] += line + "\n"
    for file, text in zip(names, texts, strict=True):
        (project / file).write_text(text, encoding="utf-8", newline="")
    assert hidden in pip_reads(project / MANIFEST)
    assert look(tmp_path, texts[0]) is None
    # The same files without that line are repaired.
    texts[depth] = before
    (project / names[depth]).write_text(before, encoding="utf-8", newline="")
    assert hidden not in pip_reads(project / MANIFEST)
    assert look(tmp_path, texts[0]) is not None


def test_every_line_end_of_this_python_is_refused() -> None:
    """pip splits files with str.splitlines()."""
    ends = [
        chr(code) for code in range(0x110000) if len(f"a{chr(code)}b".splitlines()) > 1
    ]
    assert set(ends) == {*SPLITTERS, "\n"}


@pytest.mark.parametrize("place", ["other=={}1", "--pre {}", "{}--pre", "--pre {}# x"])
@pytest.mark.parametrize("nested", [False, True])
def test_only_printable_ascii_is_allowed_outside_comments(
    tmp_path: Path, place: str, nested: bool
) -> None:
    project = tmp_path / "source"
    project.mkdir()

    def allowed(text: str) -> bool:
        line = place.format(text) + "\n"
        (project / "more.txt").write_text(line, encoding="utf-8", newline="")
        manifest = "sample-widget==2.0\n--pre\n" + ("-r more.txt\n" if nested else line)
        return look(tmp_path, manifest) is not None

    assert allowed("") and (place == "other=={}1" or allowed(" \t"))
    odd = [*range(9), *range(11, 13), *range(14, 32), 127, 0x80, 0x85, 0xA0, 0xE9]
    odd += [0x1680, 0x2003, 0x200B, 0x202E, 0x2028, 0x3000, 0xFEFF, 0xFF0D, 0x1F600]
    # At the start of an included file, U+FEFF is an ordinary byte order mark.
    expected = [0xFEFF] if nested and place.startswith("{") else []
    assert [code for code in odd if allowed(chr(code))] == expected


@pytest.mark.parametrize("included", [False, True])
def test_a_comment_may_hold_other_letters(tmp_path: Path, included: bool) -> None:
    comment = "# caf\u00e9 \u00a0 \u4f60\u597d ${NAME} 'x'\r\n"
    project = tmp_path / "source"
    project.mkdir()
    text = f"{comment}--pre {comment}"
    (project / "more.txt").write_text(text, encoding="utf-8", newline="")
    line = "-r more.txt\r\n" if included else text
    manifest = "sample-widget==2.0\r\n" + line
    (project / MANIFEST).write_text(manifest, encoding="utf-8", newline="")
    assert pip_reads(project / MANIFEST) == ["sample-widget==2.0"]
    assert look(tmp_path, manifest) is not None


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_an_odd_space_cannot_hide_the_file_that_pip_reads(
    tmp_path: Path, encoding: str
) -> None:
    pins = "sample-widget>=1\n"
    if encoding == "utf-16":
        pins = "--index-url https://me:\\\nhunter2syn@host.invalid/simple\n"
    line = "-r clean.txt\u00a0--find-links=/../pins.txt"
    files = {
        MANIFEST: f"sample-widget==2.0\n{line}\n".encode(),
        "clean.txt": b"other>=1\n",
        "pins.txt": pins.encode(encoding),
    }
    docker = FileDocker()
    report, output = run_job(tmp_path, files, docker)
    assert report.outcome == "not_repaired" and report.fallback is None
    assert docker.installs == ["2.0"]
    assert not (output / ARCHIVE).exists() and b"hunter2syn" not in everything(output)


@pytest.mark.parametrize("form", ["pin==1 \\\n    --hash=sha256:{0}", "# x \\"])
def test_a_line_that_ends_in_a_backslash_gets_no_edit(
    tmp_path: Path, form: str
) -> None:
    line = form.format("0" * 64)
    assert look(tmp_path, f"sample-widget==2.0\n--pre\n{line}\n") is None


@pytest.mark.parametrize("end", SPLITTERS)
@pytest.mark.parametrize("pin", ["sample-widget==2.0", "sample-widget[x]==2.0"])
def test_a_comment_cannot_hide_a_line_from_the_search(
    tmp_path: Path, pin: str, end: str
) -> None:
    text = f"{pin}\n# note{end}sample-widget>=1\n"
    docker = FileDocker()
    report, output = run_job(tmp_path, {MANIFEST: text.encode()}, docker)
    assert pip_reads(tmp_path / "source" / MANIFEST) == [pin, "sample-widget>=1"]
    assert report.outcome == "not_repaired" and docker.installs == ["2.0"]
    assert report.fallback is None and not (output / ARCHIVE).exists()


@pytest.mark.parametrize("end", SPLITTERS)
@pytest.mark.parametrize("pin", ["sample-widget==2.0", "sample-widget[x]==2.0"])
def test_an_odd_line_end_between_comments_gets_no_edit(
    tmp_path: Path, pin: str, end: str
) -> None:
    # pip reads nothing new here, but the rule makes no exception.
    assert look(tmp_path, f"{pin}\n# a{end}# b\n") is None
