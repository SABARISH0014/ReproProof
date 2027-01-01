"""Name the cases that only a version at the places 9 to 18 repairs.

Only the user runs this, after the searches are final and before the freeze:

    python scripts/name_repairable_cases.py

The folders come from the private settings (`python scripts/run_comparison.py settings`).
First the repeated measuring is compared with the first one. The screen shows only "same"
or "different", and "different" writes no list. The list holds only the names of cases.
If a repair needs more time than a job has, the user must say in a private file whether
the version really worked. No case, version or number appears on the screen.
"""

import argparse
import hashlib
import sys
import traceback
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import measure_harder_cases as measuring
from scripts.comparison import private
from scripts.comparison.private import Settings, Stop, parse, save, write
from scripts.make_fixed_versions import Parser

LIST = "repairable-only-at-9-to-18.json"
COMPARED = "measuring-compared.json"
REASON = "name-repairable-cases-reason.txt"
FOLDERS = (
    "first_results",
    "later_results",
    "repeated_first_results",
    "repeated_later_results",
)
LATER = ("later_results", "repeated_later_results")
EXPLAINED = """\
# These cases need more time than one job has. Look at the measuring of each case.
# Write yes after the = if the version really worked under the rules of the measuring.
# Write no if it did not. Being slow is no reason for a no.
"""


class Problem(RuntimeError):
    """The input is not usable. The text goes only into the private file."""


@dataclass(frozen=True)
class Results:
    """One results folder. Each file is read once, so the hash is of what was compared."""

    summary: dict[str, Any]
    settings: dict[str, Any]
    sha256: str


def load(folder: Path) -> Results:
    path = folder / "summary.json"
    try:
        data = path.read_bytes()
    except OSError as error:
        raise Problem(f"{path} cannot be read") from error
    return Results(
        read(path, data),
        read(folder / "settings.json"),
        hashlib.sha256(data).hexdigest(),
    )


def read(path: Path, data: bytes | None = None) -> dict[str, Any]:
    try:
        value = parse(path.read_bytes() if data is None else data)
    except (OSError, ValueError) as error:
        raise Problem(f"{path} cannot be read") from error
    if not isinstance(value, dict):
        raise Problem(f"{path} has another form")
    return value


def _versions(items: Sequence[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (item["version"], item["outcome"], item["installed"], item["names_the_pin"])
        for item in items
    ]


def _check_runs(items: Sequence[dict[str, Any]]) -> None:
    """The outcome of a version must follow from its runs."""
    for item in items:
        if item["outcome"] != (measuring.majority(item["outcomes"]) or "unstable"):
            raise Problem("The outcome of a version does not follow from its runs")


def first_view(summary: dict[str, Any]) -> dict[str, Any]:
    """Keep the results of the first measuring that must be equal. Times may differ.

    The group follows from these results and from the time, so it is left out. The first
    measuring can also hold cases that were not taken, and nobody measures them again.
    """
    frozen = {case.id for case in measuring.load_frozen(measuring.CASES)[0]}
    found = {
        item["case"]: (
            item["working_positions"],
            _versions([item["pin"], *item["tried"]]),
        )
        for item in summary["cases"]
        if item["case"] in frozen
    }
    if set(found) != frozen:
        raise Problem("A first measuring does not hold every frozen case")
    for item in summary["cases"]:
        _check_runs([item["pin"], *item["tried"]])
        working = [
            place
            for place, tried in enumerate(item["tried"], 1)
            if tried["outcome"] == "works"
        ]
        if item["working_positions"] != working:
            raise Problem("The working places of a first measuring do not fit its runs")
    return found


def later_view(summary: dict[str, Any]) -> dict[str, Any]:
    return {
        "positions": summary["positions"],
        "repairable": sorted(item["case"] for item in summary["repairable_now"]),
        "cases": {
            item["case"]: (
                item["had_a_repair"],
                item["working_positions"],
                [tried["position"] for tried in item["tried"]],
                _versions(item["tried"]),
            )
            for item in summary["cases"]
        },
    }


def check_later(results: Results) -> None:
    """The results must be of the frozen cases, and the summary must follow from them.

    The measuring script itself works the summary out again from the measured versions.
    """
    cases, without_repair, _ = measuring.load_frozen(measuring.CASES)
    freeze = hashlib.sha256((measuring.CASES / "freeze.json").read_bytes()).hexdigest()
    if results.settings.get("freeze_sha256") != freeze:
        raise Problem("The later measuring belongs to other cases")
    summary = results.summary
    listed = {item["case"]: item["tried"] for item in summary["cases"]}
    if set(listed) != {case.id for case in cases}:
        raise Problem("The later measuring does not hold every frozen case")
    measured = [
        [
            {key: value for key, value in item.items() if key != "position"}
            for item in tried
        ]
        for tried in (listed[case.id] for case in cases)
    ]
    for tried in measured:
        _check_runs(tried)
    again = measuring.later_summary(
        cases, without_repair, results.settings["pin_seconds"], measured
    )
    for name in ("positions", "repairable_now", "cases"):
        if summary[name] != again[name]:
            raise Problem(f"The later summary does not follow from its runs: {name}")


def check_copies(folders: dict[str, Path], results: dict[str, Results]) -> None:
    """Refuse a repeat with a run of the old measuring, because it measured nothing.

    Only a repeat is compared with its old measuring. Inside one measuring, two times can
    be equal, because the clock of Windows moves in steps. The index data may be the same.
    """
    for name in FOLDERS[:2]:
        again = f"repeated_{name}"
        old, new = results[name].summary, results[again].summary
        if old["finished_utc"] == new["finished_utc"] or not _runs(
            folders[name], old
        ).isdisjoint(_runs(folders[again], new)):
            raise Stop(
                "Some runs of the repeated measuring are copies, so nothing was "
                "compared. Repeat the measuring in new folders"
            )


def _runs(folder: Path, summary: dict[str, Any]) -> set[tuple[str, float]]:
    """Return the end and the seconds of each run. Its file must fit the summary."""
    frozen = {case.id: case for case in measuring.load_frozen(measuring.CASES)[0]}
    found = set()
    for item in summary["cases"]:
        if (case := frozen.get(item["case"])) is None:
            continue
        for tried in [*([item["pin"]] if "pin" in item else []), *item["tried"]]:
            version = tried["version"]
            listed = zip(tried["outcomes"], tried["seconds"], strict=True)
            for number, wanted in enumerate(listed, 1):
                path = folder / "runs" / case.id / version / f"run-{number}.json"
                run = measuring.saved_run(path, case, version)
                if (run["outcome"], run["seconds"]) != wanted:
                    raise Problem(f"{path} does not fit the summary")
                found.add((str(run["measured_utc"]), float(run["seconds"])))
    return found


def slow_answers(output: Path, slow: Sequence[str], evidence: str) -> dict[str, bool]:
    """Return the user's answers, or stop while one is missing.

    The name of the file belongs to the measured results, so an old yes never counts
    for new ones.
    """
    if not slow:
        return {}
    name = f"slow-cases-{evidence}.txt"
    path = output / name
    if not path.exists():
        lines = [f"{case} = " for case in sorted(slow)]
        write(path, (EXPLAINED + "\n".join(lines) + "\n").encode())
    answers: dict[str, bool] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        case, equals, answer = (part.strip() for part in line.partition("="))
        if not equals or case not in slow or case in answers:
            raise Problem(f"{name} has a line that is not understood: {line}")
        if answer.lower() in ("yes", "no"):
            answers[case] = answer.lower() == "yes"
        elif answer:
            raise Problem(f"{name}: write yes or no: {line}")
    if set(answers) != set(slow):
        raise Stop(
            f"An answer is missing. Open {name} in your output folder, write yes or no "
            "after each =, and start this script again"
        )
    return answers


def write_list(output: Path, names: list[str]) -> str:
    """Write the list, or keep an equal one, and return the hash of the file."""
    path = output / LIST
    if not path.exists():
        save(path, {"cases": names})
    elif read(path) != {"cases": names}:
        raise Problem(f"{LIST} exists and has other names. It was not changed")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(settings: Settings, output: Path, say: Callable[[str], None]) -> bool:
    folders = {name: settings.folder(name) for name in FOLDERS}
    if len(set(folders.values())) != len(folders):
        raise Problem("Two settings name the same folder")
    results = {name: load(folder) for name, folder in folders.items()}
    summaries = {name: item.summary for name, item in results.items()}
    for name in LATER:
        check_later(results[name])
    # Both are always looked at, so that a damaged summary is never only "different".
    views = {
        name: (later_view if name in LATER else first_view)(summary)
        for name, summary in summaries.items()
    }
    check_copies(folders, results)
    equal = all(views[name] == views[f"repeated_{name}"] for name in FOLDERS[:2])
    hashes = {name: item.sha256 for name, item in results.items()}
    compared = {"result": "same" if equal else "different", "summaries_sha256": hashes}
    save(output / COMPARED, compared)
    say(f"The repeated measuring: {'same' if equal else 'different'}")
    if not equal:
        say("Nothing may be frozen. Decide first. No old result was changed.")
        return False
    found = summaries["later_results"]["repairable_now"]
    # Slow in one of the two measurings is enough to ask.
    slow = sorted(
        {
            item["case"]
            for name in LATER
            for item in summaries[name]["repairable_now"]
            if item["over_job_seconds"]
        }
    )
    evidence = hashlib.sha256("".join(hashes[name] for name in LATER).encode())
    answers = slow_answers(output, slow, evidence.hexdigest()[:8])
    listed = write_list(
        output,
        sorted(item["case"] for item in found if answers.get(item["case"], True)),
    )
    # The freeze sees by this that the list belongs to these results.
    save(output / COMPARED, compared | {"list_sha256": listed, "slow_cases": slow})
    say("Finished. The list is in your output folder.")
    return True


def main(arguments: Sequence[str] | None = None, *, home: Path = private.HOME) -> int:
    parser = Parser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.parse_args(arguments)
    output: Path | None = None
    try:
        with private.only_one(home):
            settings = private.load_settings(home)
            output = settings.output()
            return 0 if run(settings, output, print) else 1
    except KeyboardInterrupt:
        print("Stopped by you. Nothing is finished.")
    except Stop as error:
        print(f"Stopped. {error}.")
    except Exception:  # noqa: BLE001 - the screen must not show any reason
        saved = False
        if output is not None:
            # An error here would show the first one with it, and so its paths.
            with suppress(Exception, KeyboardInterrupt):
                write(output / REASON, traceback.format_exc().encode())
                saved = True
        print(
            f"Stopped. The reason is in {REASON} in your output folder."
            if saved
            else "Stopped. The reason could not be saved."
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
