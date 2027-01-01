"""Tests for the script behind the private list. Every result here is made up.

Only the names of the cases are real, because they are public. The summaries come from
the functions of the measuring script, so their form is the real one.
"""

import dataclasses
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from time import sleep
from typing import Any

import pytest
from packaging.utils import canonicalize_name
from test_fixed_versions import index_json

from reproproof.environment import CommandResult
from scripts import measure_harder_cases as measuring
from scripts import name_repairable_cases as naming
from scripts.comparison import private

CASES, WITHOUT, _ = measuring.load_frozen(measuring.CASES)
FIRST, SECOND, THIRD = sorted(WITHOUT)
REPAIRED = next(case.id for case in CASES if case.id not in WITHOUT)
SECRET = "7.7.7"
Json = dict[str, Any]


def version(name: str, outcome: str, seconds: float = 10.0) -> Json:
    return {
        "version": name,
        "outcome": outcome,
        "outcomes": [outcome] * 2,
        "seconds": [seconds] * 2,
        "installed": outcome != "install_failed",
        "names_the_pin": outcome == "install_failed",
    }


def first_summary(seconds: float = 10.0) -> Json:
    done = [
        measuring.conclude(
            case,
            version("1.0", "install_failed", seconds),
            [version("1.1", "install_failed" if case.id in WITHOUT else "works")],
        )
        for case in CASES
    ]
    groups = {
        group: [item["case"] for item in done if item["group"] == group]
        for group in measuring.WANTED
    }
    return {"finished_utc": str(seconds), "groups": groups, "cases": done}


class Private:
    def __init__(self, tmp_path: Path) -> None:
        self.home, self.output = tmp_path / "home", tmp_path / "output"
        self.folders = {name: tmp_path / name for name in naming.FOLDERS}
        self.home.mkdir()
        for folder in self.folders.values():
            folder.mkdir()
        lines = [f"{name} = {path}" for name, path in self.folders.items()]
        lines.append(f"output = {self.output}")
        (self.home / private.SETTINGS).write_text("\n".join(lines), "utf-8")
        # The repeated measuring took another time, which is no difference.
        self.write("first_results", first_summary())
        self.write("repeated_first_results", first_summary(20.0))
        for name in ("first_results", "repeated_first_results"):
            (self.folders[name] / "settings.json").write_text("{}")
        self.later({FIRST: 100.0})
        freeze = (measuring.CASES / "freeze.json").read_bytes()
        for name in ("later_results", "repeated_later_results"):
            settings = {
                "freeze_sha256": naming.hashlib.sha256(freeze).hexdigest(),
                "pin_seconds": {case.id: 10.0 for case in CASES},
            }
            (self.folders[name] / "settings.json").write_text(json.dumps(settings))

    def write(self, name: str, value: Json) -> None:
        """Write a summary and the files of its runs, each with a time of its own."""
        folder = self.folders[name]
        value = value | {"finished_utc": self.time()}
        (folder / "summary.json").write_text(json.dumps(value))
        for item in value["cases"]:
            for tried in [*([item["pin"]] if "pin" in item else []), *item["tried"]]:
                runs = folder / "runs" / item["case"] / tried["version"]
                runs.mkdir(parents=True, exist_ok=True)
                both = zip(tried["outcomes"], tried["seconds"], strict=True)
                for number, (outcome, seconds) in enumerate(both, 1):
                    run = {
                        "case": item["case"],
                        "version": tried["version"],
                        "outcome": outcome,
                        "seconds": seconds,
                        "measured_utc": self.time(),
                    }
                    (runs / f"run-{number}.json").write_text(json.dumps(run))

    def time(self) -> str:
        self.number = getattr(self, "number", 0) + 1
        return f"2026-12-31T00:00:00.{self.number:06}+00:00"

    def edit(self, name: str) -> Json:
        value: Json = json.loads((self.folders[name] / "summary.json").read_bytes())
        return value

    def later(self, working: dict[str, float], repeated: Any = None) -> None:
        """Let the last place of these cases work, each run with these seconds."""
        for name, found in (
            ("later_results", working),
            ("repeated_later_results", working if repeated is None else repeated),
        ):
            measured = [
                [
                    *(version(f"2.{place}", "test_failed") for place in range(3)),
                    version(SECRET, "works", found[case.id])
                    if case.id in found
                    else version(SECRET, "timeout"),
                ]
                for case in CASES
            ]
            pins = {case.id: 10.0 for case in CASES}
            self.write(
                name,
                measuring.later_summary(CASES, WITHOUT, pins, measured),  # type: ignore[arg-type]
            )

    def __call__(self) -> int:
        return naming.main([], home=self.home)

    @property
    def names(self) -> Json | None:
        path = self.output / naming.LIST
        return json.loads(path.read_bytes()) if path.exists() else None

    @property
    def slow(self) -> Path:
        """The newest file with questions."""
        found = self.output.glob("slow-cases-*.txt")
        return max(found, key=lambda path: path.stat().st_mtime_ns)

    def answer(self, **replies: str) -> None:
        path = self.slow
        text = path.read_text("utf-8")
        for number, reply in enumerate(replies.values()):
            case = (FIRST, SECOND, THIRD)[number]
            text = text.replace(f"{case} = \n", f"{case} = {reply}\n")
        path.write_text(text, "utf-8")


@pytest.fixture
def folders(tmp_path: Path) -> Private:
    return Private(tmp_path)


def hidden(capsys: pytest.CaptureFixture[str], folders: Private) -> list[str]:
    """Return the lines on the screen, after a check that nothing private is there."""
    screen = capsys.readouterr()
    assert not screen.err
    for text in (*(case.id for case in CASES), SECRET, str(folders.output.parent)):
        assert text not in screen.out
    return screen.out.splitlines()


def test_the_list_holds_only_names(
    folders: Private, capsys: pytest.CaptureFixture[str]
) -> None:
    # A case that had a repair before is not listed.
    folders.later({FIRST: 100.0, SECOND: 100.0, REPAIRED: 100.0})
    before = {path: path.read_bytes() for path in folders.home.parent.rglob("*.json")}
    assert folders() == 0
    assert hidden(capsys, folders) == [
        "The repeated measuring: same",
        "Finished. The list is in your output folder.",
    ]
    assert folders.names == {"cases": [FIRST, SECOND]}
    assert all(path.read_bytes() == data for path, data in before.items())
    assert folders() == 0 and folders.names == {"cases": [FIRST, SECOND]}


def test_an_empty_list_is_written_too(folders: Private) -> None:
    folders.later({})
    assert folders() == 0 and folders.names == {"cases": []}


def test_a_slow_case_waits_for_the_user(
    folders: Private, capsys: pytest.CaptureFixture[str]
) -> None:
    folders.later({FIRST: 400.0, SECOND: 400.0, THIRD: 10.0})
    assert folders() == 1 and folders.names is None
    said = hidden(capsys, folders)
    assert folders.slow.name in said[-1]
    folders.answer(first="Yes")
    assert folders() == 1 and folders.names is None
    folders.answer(first="", second="no")
    assert folders() == 0
    hidden(capsys, folders)
    # "No" says that the version did not really work, so the case does not count.
    assert folders.names == {"cases": sorted([FIRST, THIRD])}


@pytest.mark.parametrize("text", ["maybe", "yes yes"])
def test_another_answer_stops(
    folders: Private, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    folders.later({FIRST: 400.0})
    folders()
    folders.answer(first=text)
    assert folders() == 1 and folders.names is None
    hidden(capsys, folders)
    assert text in (folders.output / naming.REASON).read_text("utf-8")


def test_a_different_later_measuring_writes_no_list(
    folders: Private, capsys: pytest.CaptureFixture[str]
) -> None:
    folders.later({FIRST: 100.0}, {})
    assert folders() == 1 and folders.names is None
    assert hidden(capsys, folders)[0] == "The repeated measuring: different"
    saved = json.loads((folders.output / naming.COMPARED).read_bytes())
    assert saved["result"] == "different"


@pytest.mark.parametrize(
    "change",
    [
        {"outcome": "test_failed"},
        {"version": "1.9"},
        {"installed": False},
        {"names_the_pin": True},
    ],
)
def test_a_different_first_measuring_writes_no_list(
    folders: Private, change: Json
) -> None:
    changed = folders.edit("repeated_first_results")
    case = next(item for item in changed["cases"] if item["case"] == REPAIRED)
    if "outcome" in change:
        case.update(working_positions=[], first_working_position=None)
        change = change | {"outcomes": [change["outcome"]] * 2}
    case["tried"][0].update(change)
    folders.write("repeated_first_results", changed)
    assert folders() == 1 and folders.names is None


def test_only_time_and_cases_that_were_not_taken_may_differ(folders: Private) -> None:
    folders.write("repeated_first_results", first_summary(700.0))
    old = folders.edit("first_results")
    assert folders.edit("repeated_first_results")["groups"] != old["groups"]
    old["cases"].append(old["cases"][0] | {"case": "not-taken", "group": None})
    folders.write("first_results", old)
    assert folders() == 0


def test_slow_in_one_of_the_two_measurings_is_enough_to_ask(folders: Private) -> None:
    folders.later({FIRST: 290.0}, {FIRST: 310.0})
    assert folders() == 1 and folders.names is None
    folders.answer(first="yes")
    assert folders() == 0 and folders.names == {"cases": [FIRST]}
    saved = json.loads((folders.output / naming.COMPARED).read_bytes())
    assert saved["slow_cases"] == [FIRST]


@pytest.mark.parametrize(
    "change", [{"version": "8.8.8"}, {"installed": False}, {"names_the_pin": True}]
)
def test_one_other_value_in_the_later_repeat_is_different(
    folders: Private, change: Json
) -> None:
    value = folders.edit("repeated_later_results")
    value["cases"][0]["tried"][3].update(change)
    folders.write("repeated_later_results", value)
    assert folders() == 1 and folders.names is None
    saved = json.loads((folders.output / naming.COMPARED).read_bytes())
    assert saved["result"] == "different"


def test_an_old_yes_does_not_count_if_only_the_repeat_is_new(
    folders: Private,
) -> None:
    folders.later({FIRST: 400.0})
    assert folders() == 1
    folders.answer(first="yes")
    folders.write("repeated_later_results", folders.edit("repeated_later_results"))
    assert folders() == 1 and folders.names is None


def _copy_run(folders: Private, name: str, case: str, count: int = 1) -> None:
    old, new = folders.folders[name], folders.folders[f"repeated_{name}"]
    paths = sorted((old / "runs" / case).rglob("run-*.json"))[:count]
    for path in paths:
        (new / path.relative_to(old)).write_bytes(path.read_bytes())


def copied_folders(folders: Private) -> None:
    for name in naming.FOLDERS[:2]:
        shutil.copytree(
            folders.folders[name],
            folders.folders[f"repeated_{name}"],
            dirs_exist_ok=True,
        )


def copied_summary(folders: Private) -> None:
    old, new = (folders.folders[name] / "summary.json" for name in naming.LATER)
    new.write_bytes(old.read_bytes())


@pytest.mark.parametrize(
    "copy",
    [
        copied_folders,
        copied_summary,
        lambda folders: _copy_run(folders, "later_results", REPAIRED),
        lambda folders: _copy_run(folders, "later_results", FIRST, 3),
    ],
)
def test_copied_results_are_no_repeat(
    folders: Private, capsys: pytest.CaptureFixture[str], copy: Any
) -> None:
    copy(folders)
    assert folders() == 1 and folders.names is None
    assert not (folders.output / naming.COMPARED).exists()
    assert "are copies" in hidden(capsys, folders)[-1]


def test_a_copied_run_of_the_first_measuring_is_refused(folders: Private) -> None:
    # Equal times in the summary, so only the time of the run can show the copy.
    folders.write("repeated_first_results", first_summary())
    assert folders() == 0
    (folders.output / naming.LIST).unlink()
    _copy_run(folders, "first_results", FIRST)
    assert folders() == 1 and folders.names is None


def test_equal_times_inside_one_measuring_are_no_copy(folders: Private) -> None:
    """The clock of Windows moves in steps, and the summary comes right after a run."""
    for number, name in enumerate(naming.FOLDERS):
        folder, time = folders.folders[name], f"2026-12-31T00:00:0{number}+00:00"
        paths = [folder / "summary.json", *folder.glob("runs/*/*/run-*.json")]
        assert len(paths) > 30
        for path in paths:
            value = json.loads(path.read_bytes())
            key = "finished_utc" if path.name == "summary.json" else "measured_utc"
            path.write_text(json.dumps(value | {key: time}))
    assert folders() == 0


def test_only_an_equal_end_and_equal_seconds_are_a_copy(folders: Private) -> None:
    old, new = (
        min(folders.folders[name].glob(f"runs/{FIRST}/*/run-1.json"))
        for name in ("first_results", "repeated_first_results")
    )
    time = json.loads(old.read_bytes())["measured_utc"]
    value = json.loads(new.read_bytes()) | {"measured_utc": time}
    new.write_text(json.dumps(value))
    assert value["seconds"] != json.loads(old.read_bytes())["seconds"]
    assert folders() == 0


@pytest.mark.parametrize("attempt", range(5))
def test_a_real_repeat_with_the_real_clock_is_no_copy(
    folders: Private, monkeypatch: pytest.MonkeyPatch, attempt: int
) -> None:
    """The real script measures all four folders. Only the containers are replaced."""
    versions = ["1.0", *(f"1.{number}" for number in range(1, 12))]
    places = {version: place for place, version in enumerate(versions)}
    frozen = [dataclasses.replace(case, pin="1.0") for case in CASES]
    names = [canonicalize_name(case.package) for case in CASES]
    data = {name: index_json(name, versions) for name in names}
    hashes = {
        name: naming.hashlib.sha256(value).hexdigest() for name, value in data.items()
    }

    def run_once(
        case: measuring.Case, version: str, executor: Any, index: Any, folder: Any
    ) -> Json:
        if version == "1.0":
            outcome = "install_failed"
        elif case.id == FIRST:
            outcome = "works" if places[version] == 9 else "test_failed"
        else:
            outcome = "test_failed" if case.id in WITHOUT else "works"
        return {
            "case": case.id,
            "version": version,
            "outcome": outcome,
            "seconds": 10.0,
            "installed": outcome != "install_failed",
            "names_the_pin": outcome == "install_failed",
            "steps": [{"output": "x" * 20_000}],
            "measured_utc": datetime.now(UTC).isoformat(),
        }

    def no_docker(*arguments: object, **options: object) -> CommandResult:
        return CommandResult(0, b"arm64")

    monkeypatch.setattr(measuring, "load_frozen", lambda _: (frozen, WITHOUT, hashes))
    monkeypatch.setattr(measuring, "load_cases", lambda *_: frozen)
    monkeypatch.setattr(measuring, "measure_once", run_once)
    monkeypatch.setattr(measuring, "check_files", lambda *_: None)
    for folder in folders.folders.values():
        shutil.rmtree(folder)
    for prefix in ("", "repeated_"):
        first = folders.folders[f"{prefix}first_results"]
        options: Any = {"fetch": data.__getitem__, "say": lambda text: None}
        measuring.measure(first, first, no_docker, **options)
        measuring.measure_later(
            folders.folders[f"{prefix}later_results"], first, no_docker, **options
        )
        # A real repeat comes hours later, and never in the same step of the clock.
        sleep(0.05)
    assert folders() == 0 and folders.names == {"cases": [FIRST]}


def test_the_same_index_data_is_no_copy(folders: Private) -> None:
    for folder in folders.folders.values():
        (folder / "index").mkdir()
        (folder / "index" / "kit.json").write_text("the same")
        (folder / "index.json").write_text("the same")
    assert folders() == 0


@pytest.mark.parametrize("change", [{"seconds": 1.0}, {"outcome": "x"}, None])
def test_the_summary_must_fit_the_files_of_the_runs(
    folders: Private, change: Json | None
) -> None:
    folder = folders.folders["repeated_later_results"] / "runs" / FIRST
    path = min(folder.rglob("run-1.json"))
    if change is None:
        path.unlink()
    else:
        path.write_text(json.dumps(json.loads(path.read_bytes()) | change))
    assert folders() == 1 and folders.names is None


ERRORS = [
    PermissionError(13, "denied"),
    FileNotFoundError(2, "missing"),
    OSError(28, "disk full"),
    measuring.MeasuringStopped("private"),
    ValueError("private"),
    RuntimeError("private"),
    KeyboardInterrupt(),
]


@pytest.mark.parametrize("error", ERRORS, ids=lambda error: type(error).__name__)
@pytest.mark.parametrize("reason_too", [False, True])
@pytest.mark.parametrize("target", [naming.COMPARED, naming.LIST, "slow-cases-"])
def test_no_error_while_saving_shows_a_path(
    folders: Private,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    reason_too: bool,
    target: str,
) -> None:
    if target == "slow-cases-":
        folders.later({FIRST: 400.0})
    real, failed = private.write, []

    def fail(path: Path, data: bytes) -> None:
        if path.name.startswith(target) or (reason_too and path.name == naming.REASON):
            failed.append(path.name)
            if isinstance(error, OSError):
                raise type(error)(error.errno, error.strerror, str(path))
            raise type(error)(str(path))
        real(path, data)

    monkeypatch.setattr(private, "write", fail)
    monkeypatch.setattr(naming, "write", fail)
    assert folders() == 1 and failed
    # This also looks for the folder that holds every folder of the settings.
    said = hidden(capsys, folders)
    if not isinstance(error, KeyboardInterrupt):
        assert ("could not be saved" in said[-1]) == reason_too


def test_an_old_yes_does_not_count_for_new_results(folders: Private) -> None:
    folders.later({FIRST: 400.0})
    assert folders() == 1
    folders.answer(first="yes")
    folders.later({FIRST: 401.0})
    assert folders() == 1 and folders.names is None
    folders.answer(first="no")
    assert folders() == 0 and folders.names == {"cases": []}


def test_the_saved_hash_is_of_what_was_compared(
    folders: Private, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = folders.folders["repeated_later_results"] / "summary.json"
    compared = naming.hashlib.sha256(path.read_bytes()).hexdigest()
    real = naming.later_view

    def replaced(summary: Json) -> Json:
        path.write_text("{}")
        return real(summary)

    monkeypatch.setattr(naming, "later_view", replaced)
    assert folders() == 0
    saved = json.loads((folders.output / naming.COMPARED).read_bytes())
    assert saved["summaries_sha256"]["repeated_later_results"] == compared


def test_a_wrong_option_is_not_repeated(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        naming.main(["C:/private-folder"])
    screen = capsys.readouterr()
    assert "private-folder" not in screen.out + screen.err


def test_an_old_list_is_never_replaced(folders: Private) -> None:
    assert folders() == 0
    folders.later({SECOND: 100.0})
    assert folders() == 1
    assert folders.names == {"cases": [FIRST]}


def other_freeze(folders: Private, name: str) -> None:
    """Change only the hash of the freeze, so that nothing else can stop the script."""
    path = folders.folders[name] / "settings.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"freeze_sha256": "0"}))


def freeze(folders: Private) -> None:
    other_freeze(folders, "later_results")


def unfinished(folders: Private) -> None:
    (folders.folders["later_results"] / "summary.json").unlink()


def positions(folders: Private) -> None:
    folders.write(
        "later_results", folders.edit("later_results") | {"positions": [1, 8]}
    )


def repeated(folders: Private) -> None:
    other_freeze(folders, "repeated_later_results")


def first_missing(folders: Private) -> None:
    for name in ("first_results", "repeated_first_results"):
        changed = folders.edit(name)
        changed["cases"].pop()
        folders.write(name, changed)


def later_edit(folders: Private, change: Any) -> None:
    """Change both later summaries in the same way, so that they stay equal."""
    for name in naming.LATER:
        value = folders.edit(name)
        case = next(item for item in value["cases"] if item["case"] == FIRST)
        change(value, case)
        folders.write(name, value)


def another_place(folders: Private) -> None:
    later_edit(folders, lambda _, case: case["tried"][0].update(position=11))


def no_working_row(folders: Private) -> None:
    change = {"outcome": "timeout", "outcomes": ["timeout"] * 2}
    later_edit(folders, lambda _, case: case["tried"][-1].update(change))


def outcome_without_runs(folders: Private) -> None:
    # A version that does not work, so no other number depends on it.
    later_edit(folders, lambda _, case: case["tried"][0].update(outcomes=["works"] * 2))


def not_marked_as_slow(folders: Private) -> None:
    later_edit(folders, lambda _, case: case["tried"][-1].update(seconds=[400.0] * 2))


def first_places(folders: Private) -> None:
    for name in ("first_results", "repeated_first_results"):
        value = folders.edit(name)
        value["cases"][0]["working_positions"] = [7]
        folders.write(name, value)


def a_name_twice(folders: Private) -> None:
    path = folders.folders["later_results"] / "summary.json"
    path.write_text(path.read_text()[:-1] + ', "repairable_now": []}')


def missing(folders: Private) -> None:
    changed = folders.edit("later_results")
    changed["cases"].pop()
    folders.write("later_results", changed)


def not_listed(folders: Private) -> None:
    folders.write(
        "later_results", folders.edit("later_results") | {"repairable_now": []}
    )


def another_class(folders: Private) -> None:
    changed = folders.edit("later_results")
    for item in changed["cases"]:
        item["had_a_repair"] = False
    folders.write("later_results", changed)


@pytest.mark.parametrize(
    "defect",
    [
        freeze,
        repeated,
        unfinished,
        positions,
        missing,
        first_missing,
        not_listed,
        another_class,
        another_place,
        no_working_row,
        outcome_without_runs,
        not_marked_as_slow,
        first_places,
        a_name_twice,
    ],
)
def test_results_that_do_not_fit_stop_everything(
    folders: Private, capsys: pytest.CaptureFixture[str], defect: Any
) -> None:
    defect(folders)
    assert folders() == 1 and folders.names is None
    assert hidden(capsys, folders) == [
        f"Stopped. The reason is in {naming.REASON} in your output folder."
    ]


def test_the_same_folder_twice_is_no_repeat(folders: Private) -> None:
    path = folders.home / private.SETTINGS
    text = path.read_text("utf-8")
    old, new = (
        str(folders.folders[name])
        for name in ("repeated_first_results", "first_results")
    )
    path.write_text(text.replace(f"= {old}", f"= {new}"), "utf-8")
    assert folders() == 1 and folders.names is None
