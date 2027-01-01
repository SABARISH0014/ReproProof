"""Work out the tables of the comparison from the saved runs.

`report.md` and `report.json` hold no group, and no result of a case that has no repair in
the public case files: one repair there would tell that a place from 9 to 18 works. All of
that is in `private-groups.md`. Everything goes only to the user's output folder.
"""

from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Any

from reproproof.contracts import JobState
from reproproof.job_output import JobReport
from reproproof.python_candidates import _version, select_versions
from scripts import measure_harder_cases as measuring
from scripts.comparison.cases import ComparisonCase, FixedLoader, pins
from scripts.comparison.freeze import Frozen, digest
from scripts.comparison.private import Stop, parse, save, write
from scripts.comparison.rounds import STRATEGIES, Round, Run, State
from scripts.comparison.verdict import TIME_EXPIRED, Verdict, _lost, _stopped

WITHIN = (1, 2, 4, 8)
STEPS = ("major", "minor", "patch")
# The endings of a job in the tables.
REPAIRED = "repaired"
BY_OLD_METHOD = "not repaired by search (older method)"
NOT_REPAIRED = "not repaired"
NO_INDEX_DATA = "not repaired, saved index data was missing"
LAST_OUTAGE = "not repaired, the last run had an outage or was stopped"
SERIOUS = "not repaired, serious stop"
FALSE_REPAIR = "false repair of the control"
COMPATIBLE = "compatible, as expected"
CONTROL_OTHER = "control without a clear result"
NOT_FINISHED = "not finished"
# What can happen to the oracle in a run.
TOO_LONG = "took too long"
STOPPED = "crashed or had too little memory"
COULD_NOT_RUN = "could not run"

TEXTS = (
    (
        "This is the pilot of Days 30 and 31. It tests the method with few cases and one "
        "round. It shows no winner. The final evaluation, with matched repeats, is on Days "
        "59 to 65."
    ),
    "Groups A and B mostly show differences in tries and time, not in the repair rate.",
    "The two easy cases were used during development.",
    "The hybrid search equals the rules for its first 3 tries.",
    (
        "The idea for the sentence in the prompt that prefers near versions came from a run "
        "on ormsgpack, and ormsgpack is one of the cases."
    ),
    "How the searches behave during outages was not part of the comparison.",
    (
        "Nothing is claimed about repairs that depend on conflicts between lines of the "
        "project."
    ),
    (
        "The seconds lost to dead IPv6 are a lower bound, because nothing is noted if IPv4 "
        "failed too."
    ),
)

# Always the same words, so that they do not tell which cases are left out, or how many.
LEFT_OUT = (
    "**This file leaves out some cases, with everything about their jobs.** It does not "
    "say which ones or how many. So the numbers here are not for all jobs. The private "
    "file has the full numbers, all rates and the written reasons."
)


@dataclass(frozen=True)
class Change:
    package: str
    before: str
    after: str
    # Places from the pin in the list of installable versions. The nearest one is 1.
    place: int | None
    step: str


@dataclass(frozen=True)
class Result:
    """One finished job, as the tables need it."""

    number: int
    case: str
    kind: str
    strategy: str
    place: int
    ending: str
    # Why the repair needs a remark. An empty tuple means a normal result.
    marks: tuple[str, ...] = ()
    # Whether tries and time may be compared. Not after an outage in the last run.
    comparable: bool = True
    suggested_by: str | None = None
    tries: int = 0
    second_checks: int = 0
    seconds: float = 0.0
    waiting_seconds: float = 0.0
    request_seconds: float = 0.0
    requests: int = 0
    failed_requests: int = 0
    tokens: int = 0
    tokens_estimated: bool = False
    changes: tuple[Change, ...] = ()
    limit_conflicts: int = 0

    @property
    def repaired(self) -> bool:
        return self.ending == REPAIRED

    @property
    def distance(self) -> int | None:
        """The largest distance counts for the repair."""
        places = [change.place for change in self.changes]
        if not places or None in places:
            return None
        return max(place for place in places if place is not None)


def result_of(state: State, case: ComparisonCase, fixed: FixedLoader) -> Result:
    job, last = state.job, state.last
    about = (job.number, job.case, case.kind, job.strategy, job.place)
    if last is None:
        return Result(*about, NOT_FINISHED, comparable=False)
    report, reading = last.report, last.reading
    outage = reading.verdict is not Verdict.COUNTED
    marks = []
    if reading.repaired and outage and reading.verdict is Verdict.OUTAGE:
        marks.append("outage in the last run")
    if reading.repaired and reading.wrong_answer:
        marks.append("wrong answer of the model")
    ending = _ending(state, case)
    if report is None:
        return Result(*about, ending, comparable=False)
    search, ai = report.search, report.ai
    used = search.used if search is not None else {}
    return Result(
        *about,
        ending,
        tuple(marks) if ending == REPAIRED else (),
        not outage,
        _suggested_by(report) if ending == REPAIRED else None,
        used.get("normal", 0) + used.get("extra", 0),
        used.get("second check", 0),
        report.elapsed_seconds,
        (ai.pause_seconds or 0.0) if ai is not None else 0.0,
        (ai.request_seconds or 0.0) if ai is not None else 0.0,
        ai.requests if ai is not None else 0,
        ai.requests - ai.usable_answers if ai is not None else 0,
        ai.tokens if ai is not None else 0,
        ai is not None and ai.requests > 0 and ai.tokens_estimated,
        _changes(report, case, fixed) if ending == REPAIRED else (),
        report.fixed_versions.limit_conflicts if report.fixed_versions else 0,
    )


def _ending(state: State, case: ComparisonCase) -> str:
    last = state.last
    assert last is not None
    reading, report = last.reading, last.report
    if not state.final:
        return NOT_FINISHED
    if reading.verdict in (Verdict.FINAL, Verdict.STOP):
        return SERIOUS
    if case.kind == "control":
        if reading.repaired or reading.single_pass:
            return FALSE_REPAIR
        good = report is not None and report.outcome == "compatible"
        return COMPATIBLE if good and not reading.causes else CONTROL_OTHER
    if reading.repaired and reading.verdict in (Verdict.COUNTED, Verdict.OUTAGE):
        return REPAIRED
    if reading.verdict is not Verdict.COUNTED:
        return LAST_OUTAGE
    if reading.single_pass:
        return BY_OLD_METHOD
    return NO_INDEX_DATA if reading.missing_index else NOT_REPAIRED


def _suggested_by(report: JobReport) -> str:
    if report.strategy != "hybrid":
        return "rules" if report.strategy == "rule" else "AI"
    assert report.hybrid is not None
    sources = {
        origin.source
        for change in report.hybrid.final_changes
        for origin in change.origins
    }
    return {
        frozenset({"rule"}): "rules",
        frozenset({"ai"}): "AI",
        frozenset({"rule", "ai"}): "rules and AI",
    }.get(frozenset(sources), "unknown")


def _changes(
    report: JobReport, case: ComparisonCase, fixed: FixedLoader
) -> tuple[Change, ...]:
    """Compare the new versions with the pins of the project."""
    assert report.search is not None and report.search.candidate is not None
    before = case.pins()
    return tuple(
        Change(
            name,
            before[name],
            version,
            _place(report, case, fixed, name, before[name], version),
            _step(before[name], version),
        )
        for name, version in pins(report.search.candidate).items()
    )


def _place(
    report: JobReport,
    case: ComparisonCase,
    fixed: FixedLoader,
    name: str,
    pin: str,
    version: str,
) -> int | None:
    """Use the sorting of the product and the saved index data of the job."""
    assert report.result is not None and report.fixed_versions is not None
    try:
        saved = fixed(case.id)
    except Stop:
        return None
    if dict(saved.index_sha256) != dict(report.fixed_versions.index_sha256):
        # The index data of an earlier round. Its places cannot be counted any more.
        return None
    listed = select_versions(
        saved.index.releases(name),
        pin,
        case.target,
        profile=report.result.execution.environment,
        wheel_only=True,
        limit=None,
    )
    return listed.index(version) + 1 if version in listed else None


def _step(before: str, after: str) -> str:
    old, new = (
        [*(_version(item) or ()), 0, 0, 0, 0][1 : 1 + len(STEPS)]
        for item in (before, after)
    )
    for name, first, second in zip(STEPS, old, new, strict=True):
        if first != second:
            return name
    return STEPS[-1]


# Tables


def count(number: int, of: int) -> str:
    return f"{number} of {of}"


def middle(values: Sequence[float]) -> float | None:
    return round(median(values), 1) if values else None


def _own(results: Iterable[Result], strategy: str) -> list[Result]:
    return [item for item in results if item.strategy == strategy]


def rates(results: Sequence[Result], repairable: Collection[str]) -> list[list[object]]:
    """The repair rate, with and without the marked repairs, and the number of tries."""
    names = (
        "Repaired",
        "Repaired, without marked repairs",
        *(f"Repaired within {most} tries" for most in WITHIN),
    )
    rows: list[list[object]] = [[name] for name in names]
    for strategy in STRATEGIES:
        own = [item for item in _own(results, strategy) if item.case in repairable]
        good = [item for item in own if item.repaired]
        fair = [item for item in good if item.comparable]
        numbers = [
            len(good),
            sum(not item.marks for item in good),
            *(sum(item.tries <= most for item in fair) for most in WITHIN),
        ]
        for row, number in zip(rows, numbers, strict=True):
            row.append(count(number, len(own)))
    return rows


def costs(results: Sequence[Result]) -> list[list[object]]:
    """Tries, time, requests and distance. An outage in the last run is left out."""
    names = (
        "Jobs that are compared",
        "Tries, all",
        "Second checks, all",
        "Time, median (s)",
        "Time, all (s)",
        "Waiting for the AI service, all (s)",
        "AI requests, time of all (s)",
        "AI requests",
        "AI requests without a usable answer",
        "Tokens",
        "Largest distance of each repair, median (places)",
        "Repairs with a major / minor / patch change",
        "Repairs with 1 / more changed packages",
    )
    rows: list[list[object]] = [[name] for name in names]
    for strategy in STRATEGIES:
        own = [item for item in _own(results, strategy) if item.comparable]
        good = [item for item in own if item.repaired]
        steps = Counter(
            min((change.step for change in item.changes), key=STEPS.index)
            for item in good
        )
        one = sum(len(item.changes) == 1 for item in good)
        distances = [item.distance for item in good if item.distance is not None]
        guess = " (some estimated)" if any(i.tokens_estimated for i in own) else ""
        values = (
            len(own),
            sum(item.tries for item in own),
            sum(item.second_checks for item in own),
            middle([item.seconds for item in own]),
            round(sum(item.seconds for item in own), 1),
            round(sum(item.waiting_seconds for item in own), 1),
            round(sum(item.request_seconds for item in own), 1),
            sum(item.requests for item in own),
            sum(item.failed_requests for item in own),
            f"{sum(item.tokens for item in own)}{guess}",
            middle(distances),
            " / ".join(str(steps[name]) for name in STEPS),
            f"{one} / {len(good) - one}",
        )
        for row, value in zip(rows, values, strict=True):
            row.append("-" if value is None else value)
    return rows


def repaired_by_all(results: Sequence[Result]) -> list[Result]:
    """Return the jobs of the cases that all three strategies repaired."""
    good = {
        case
        for case in {item.case for item in results}
        if {
            i.strategy
            for i in results
            if i.case == case and i.repaired and i.comparable
        }
        == set(STRATEGIES)
    }
    return [item for item in results if item.case in good]


def events(states: Sequence[State]) -> list[list[object]]:
    """Count what happened in all runs, also in those that were repeated."""
    found: dict[str, Counter[str]] = {name: Counter() for name in STRATEGIES}
    for state in states:
        own = found[state.job.strategy]
        for run in state.runs:
            own["Runs, all"] += 1
            if run.verdict is not Verdict.COUNTED:
                own[f"Runs that ended as: {run.verdict.value}"] += 1
            for cause in run.reading.causes:
                own[f"Cause: {cause}"] += 1
            for note, number in run.reading.notes.items():
                own[f"Happened: {note}"] += number
            report = run.report
            if report is None:
                continue
            if report.ai is not None:
                own[f"AI record: {report.ai.details['ai']['comparison']}"] += 1
                own["AI requests, all runs"] += report.ai.requests
                own["Tokens, all runs"] += report.ai.tokens
                own["Runs with some estimated tokens"] += (
                    report.ai.requests > 0 and report.ai.tokens_estimated
                )
                for step in report.ai.details["ai"]["steps"]:
                    if step["problem"] is not None and step["request"] is not None:
                        own[f"Single AI request: {step['problem']}"] += 1
            if report.fixed_versions is not None:
                own["Runs under the rule for pip conflicts"] += (
                    report.fixed_versions.limit_conflicts
                )
            own["IPv4 replaced IPv6"] += len(report.ipv4_fallbacks or ())
    names = sorted({name for own in found.values() for name in own})
    rows: list[list[object]] = [
        [name, *(found[strategy][name] for strategy in STRATEGIES)] for name in names
    ]
    lost: list[object] = ["Seconds lost to dead IPv6, at least"]
    for strategy in STRATEGIES:
        lost.append(
            round(
                sum(
                    item.lost_seconds
                    for state in states
                    if state.job.strategy == strategy
                    for run in state.runs
                    if run.report is not None
                    for item in run.report.ipv4_fallbacks or ()
                ),
                1,
            )
        )
    return [*rows, lost]


def runs_part(states: Sequence[State]) -> str:
    """Show what the saved files say about every run, whatever the run counts as.

    It only reads. No verdict and no other table depends on it.
    """
    own = {
        name: [
            run for state in states if state.job.strategy == name for run in state.runs
        ]
        for name in STRATEGIES
    }
    models = {
        name: [_models(run) for run in runs] if name != "rule" else []
        for name, runs in own.items()
    }
    started = {name: [_started(run) for run in runs] for name, runs in own.items()}
    rows: list[Sequence[object]] = [
        ["Runs", *(len(own[name]) for name in STRATEGIES)],
        [
            "Runs in which the computer slept",
            *(
                _count(
                    [None if run.end is None else run.end.slept for run in own[name]]
                )
                for name in STRATEGIES
            ),
        ],
        *(
            [
                f"Runs in which an oracle {what}",
                *(
                    _count([_oracle(run, what) for run in runs])
                    for runs in own.values()
                ),
            ]
            for what in (TOO_LONG, STOPPED, COULD_NOT_RUN)
        ),
        ["Returned names of the model", *map(_names, models.values())],
        [
            "Runs with an AI request without a returned name",
            *(
                _count([None if seen is None else None in seen for seen in found])
                for found in models.values()
            ),
        ],
        ["First run started (UTC)", *(_date(found, min) for found in started.values())],
        ["Last run started (UTC)", *(_date(found, max) for found in started.values())],
    ]
    return (
        table("Saved facts about the runs", rows)
        + "\nThese numbers count runs, not jobs: one job can have more than one run. "
        'A 0 means that the runs saved this, and it did not happen. "unknown" counts runs '
        'that did not save it. "-" means that there was no run, or that the search asks '
        "no AI.\n"
    )


def _oracle(run: Run, what: str) -> bool | None:
    """Say whether this happened to an oracle of a run. None means that nobody knows."""
    if run.report is None:
        return None
    found = set()
    for attempt in run.report.attempts:
        if (
            attempt.step != "oracle"
            or attempt.state is not JobState.UNAVAILABLE
            # The time of the whole job was over. That says nothing about the oracle.
            or attempt.interruption == TIME_EXPIRED
        ):
            continue
        lost = _lost(attempt)
        if lost == "the oracle could not run":
            found.add(COULD_NOT_RUN)
        elif lost is None:
            slow = _stopped(attempt) == "oracle over its time limit"
            found.add(TOO_LONG if slow else STOPPED)
    if what not in found and run.report.outcome == "cancelled":
        # The step that was running at Ctrl-C is not saved. It can have been an oracle.
        return None
    return what in found


def _models(run: Run) -> set[str | None] | None:
    """Return the names in the answers. None inside the set is a request without one."""
    if run.report is None:
        return None
    if run.report.ai is None:
        return set()
    calls = run.report.ai.details["ai"]["usage"]["calls"]
    return {call["answered_model"] for call in calls}


def _started(run: Run) -> datetime | None:
    try:
        return datetime.fromisoformat(run.start["started_utc"]).astimezone(UTC)
    except (KeyError, TypeError, ValueError):
        return None


def _with_unknown(text: str, unknown: int, runs: int) -> str:
    if not runs:
        return "-"
    if unknown == runs:
        return f"unknown in {runs}"
    return f"{text}, unknown in {unknown}" if unknown else text


def _count(answers: Sequence[bool | None]) -> str:
    """Count every yes. A run that saved nothing about it is never a no."""
    return _with_unknown(
        str(sum(item is True for item in answers)),
        sum(item is None for item in answers),
        len(answers),
    )


def _names(found: Sequence[set[str | None] | None]) -> str:
    names = Counter(
        name for seen in found if seen is not None for name in seen if name is not None
    )
    text = ", ".join(f"{name} in {number}" for name, number in sorted(names.items()))
    return _with_unknown(
        text or "none", sum(seen is None for seen in found), len(found)
    )


def _date(
    found: Sequence[datetime | None], choose: Callable[[list[datetime]], datetime]
) -> str:
    known = [item for item in found if item is not None]
    text = choose(known).strftime("%Y-%m-%d %H:%M") if known else ""
    return _with_unknown(text, len(found) - len(known), len(found))


def by_place(results: Sequence[Result]) -> list[list[object]]:
    """Show whether the place inside a case changes the time."""
    rows: list[list[object]] = []
    for place in (1, 2, 3):
        row: list[object] = [f"Time of the jobs at place {place}, median (s)"]
        for strategy in STRATEGIES:
            value = middle(
                [
                    item.seconds
                    for item in _own(results, strategy)
                    if item.place == place and item.comparable
                ]
            )
            row.append("-" if value is None else value)
        rows.append(row)
    return rows


def endings(results: Sequence[Result]) -> list[list[object]]:
    names = sorted({item.ending for item in results})
    return [
        [
            name,
            *(
                sum(item.ending == name for item in _own(results, strategy))
                for strategy in STRATEGIES
            ),
        ]
        for name in names
    ]


def table(
    title: str, rows: Iterable[Sequence[object]], head: Sequence[str] = ()
) -> str:
    columns = head or ("", *STRATEGIES)
    lines = [f"## {title}", "", _row(columns), _row(["---"] * len(columns))]
    return "\n".join([*lines, *map(_row, rows), ""])


def _row(cells: Iterable[object]) -> str:
    return "| " + " | ".join(str(cell).replace("|", "/") for cell in cells) + " |"


def jobs_table(states: Sequence[State], results: Sequence[Result]) -> str:
    """List every job, with every remark and every changed package."""
    rows = []
    for state, item in zip(states, results, strict=True):
        changes = ", ".join(
            f"{change.package} {change.before} -> {change.after} "
            f"(place {change.place or 'unknown'}, {change.step})"
            for change in item.changes
        )
        rows.append(
            (
                item.number,
                item.case,
                item.strategy,
                item.ending,
                "; ".join(item.marks) or "-",
                item.suggested_by or "-",
                item.tries,
                round(item.seconds, 1),
                changes or "-",
                len(state.runs),
            )
        )
    head = ("Job", "Case", "Strategy", "Ending", "Marked", "Suggested by")
    return table("All jobs", rows, (*head, "Tries", "Seconds", "Changes", "Runs"))


def failures_table(states: Sequence[State], *, private: bool = False) -> str:
    """List every run that did not end normally, also the ones that are final.

    The user's words can hold anything, so only the private file shows them.
    """
    rows = [
        (
            state.job.number,
            state.job.case,
            state.job.strategy,
            run.folder.name,
            run.verdict.value,
            "; ".join(run.reading.causes) or "-",
            "found, not counted"
            if run.reading.repaired and run is not state.last
            else "found"
            if run.reading.repaired
            else "-",
            "-" if run.decision is None else run.decision if private else "written",
        )
        for state in states
        for run in state.runs
        if run.verdict is not Verdict.COUNTED
    ]
    head = ("Job", "Case", "Strategy", "Run", "Ending", "Cause", "Repair", "Reason")
    return table("Runs with an outage, a stop or a pause", rows, head)


def unnoticed_key(states: Sequence[State]) -> str:
    """Name the runs in which an own key in an install output could be unnoticed.

    `rule` is left out, because it sends nothing and searches no output.
    """
    names = [
        f"job {state.job.number} ({state.job.case}, {state.job.strategy}), "
        f"{run.folder.name}"
        for state in states
        if state.job.uses_ai
        for run in state.runs
        if run.verdict not in (Verdict.COUNTED, Verdict.FINAL)
        and (
            run.verdict is Verdict.CANCELLED
            or run.report is None
            or not _whole_logs(run.folder)
        )
    ]
    if not names:
        return ""
    return (
        "**An own key in the output of an install could have stayed unnoticed in: "
        f"{'; '.join(names)}.** The run was stopped by hand, or its files are missing. "
        "The protocol says what the user checks then.\n"
    )


def _whole_logs(folder: Path) -> bool:
    try:
        # The product always ends this file with a new line.
        return (folder / "job" / "logs.txt").read_bytes().endswith(b"\n")
    except OSError:
        return False


def body(
    states: Sequence[State],
    results: Sequence[Result],
    repairable: Collection[str],
    *,
    private: bool = False,
) -> list[str]:
    failing = [item for item in results if item.kind != "control"]
    parts = [table("How the jobs ended", endings(results))]
    for title, kinds in (
        ("harder and easy cases", ("harder", "easy")),
        ("harder cases", ("harder",)),
        ("easy cases", ("easy",)),
    ):
        own = [item for item in failing if item.kind in kinds]
        if own:
            parts.append(table(f"Repairs, {title}", rates(own, repairable)))
            parts.append(table(f"Effort, {title}", costs(own)))
    parts += [
        table(
            "Effort, only cases that all three strategies repaired",
            costs(repaired_by_all(failing)),
        ),
        table("Time by the place inside a case", by_place(results)),
        table("What happened in all runs", events(states)),
        runs_part(states),
        failures_table(states, private=private),
        unnoticed_key(states),
        jobs_table(states, results),
    ]
    return parts


def read_groups(folder: Path, private: Mapping[str, Any]) -> dict[str, list[str]]:
    """Read the groups of the first measuring, if it is the one of the freeze."""
    try:
        data = (folder / "summary.json").read_bytes()
        if digest(data) != private["summaries_sha256"]["first_results"]:
            raise ValueError("Another file")
        groups = parse(data)["groups"]
        return {name: list(map(str, groups[name])) for name in measuring.WANTED}
    except (OSError, ValueError, KeyError, TypeError):
        raise Stop("The groups cannot be read, or they are of other results") from None


def older_rounds(
    older: Sequence[Frozen], fixed: FixedLoader, frozen: Frozen, *, private: bool
) -> list[str]:
    """Report the rounds before the last restart. Their results count for nothing.

    Each one is read with the cases as they were at its own freeze.
    """
    parts = []
    hidden = set(frozen.cases) - frozen.open_cases
    for item in older:
        shown = set(item.cases) if private else item.open_cases - hidden
        # The rule jobs of a round can still count, if later only the model has changed.
        states = [
            replace(state, runs=own)
            for state in item.round().states()
            if (own := tuple(r for r in state.runs if item.folder in r.folder.parents))
            and (state.job.uses_ai or item.id not in frozen.record["rule_jobs_from"])
            and state.job.case in shown
        ]
        if not states:
            continue
        results = [
            result_of(state, item.cases[state.job.case], fixed) for state in states
        ]
        parts += [
            (
                f"Round {item.id}, frozen {item.record['frozen_utc']}, "
                f"model {item.model}, {len(states)} jobs with a run."
            ),
            "",
            table("How its jobs ended", endings(results)),
            table("What happened in it", events(states)),
            runs_part(states),
            failures_table(states, private=private),
            unnoticed_key(states),
            jobs_table(states, results),
        ]
    return parts or ["None."]


def write_reports(
    folder: Path,
    found: Round,
    fixed: FixedLoader,
    groups: Mapping[str, Sequence[str]],
    frozen: Frozen,
    older: Sequence[Frozen],
    changed: str | None,
    similar: int,
) -> None:
    states, cases, shown = found.states(), frozen.cases, frozen.open_cases
    results = [result_of(state, cases[state.job.case], fixed) for state in states]
    known = {name for name in shown if cases[name].kind != "control"}
    chosen = [state for state in states if state.job.case in shown]
    open_results = [item for item in results if item.case in shown]
    rounds = [*older, frozen]
    parts = [
        "# Comparison of the three searches: pilot",
        "",
        *(f"- {text}" for text in TEXTS),
        "",
        f"Model: {frozen.model}. Freeze: {frozen.id}.",
        "Files and versions are the frozen ones."
        if changed is None
        else f"**Not all files and versions are the frozen ones.** {changed}.",
        "",
        LEFT_OUT,
        "",
        *body(chosen, open_results, known),
        "## Earlier rounds, not counted",
        "",
        *older_rounds(older, fixed, frozen, private=False),
        "",
        *(
            f"Round {item.id} started because this had changed: "
            f"{', '.join(item.record['changed'])}."
            for item in rounds
            if item.record["changed"]
        ),
    ]
    write(folder / "report.md", ("\n".join(parts) + "\n").encode())
    save(folder / "report.json", {"jobs": [asdict(item) for item in open_results]})
    private = [
        private_part(results, known, groups, frozen.private, similar),
        *(
            f"Why round {item.id} started: {item.private['reason']}"
            for item in rounds
            if item.private.get("reason")
        ),
        "",
        "# All jobs",
        "",
        *body(
            states,
            results,
            known | set(frozen.private["repairable_only_later"]),
            private=True,
        ),
        "## Earlier rounds, not counted",
        "",
        *older_rounds(older, fixed, frozen, private=True),
    ]
    write(folder / "private-groups.md", ("\n".join(private) + "\n").encode())


def private_part(
    results: Sequence[Result],
    known: Collection[str],
    groups: Mapping[str, Sequence[str]],
    private: Mapping[str, Any],
    similar: int,
) -> str:
    """The tables that could tell the group of a case, or what the places 9 to 18 hold."""
    later = set(private["repairable_only_later"])
    failing = [item for item in results if item.kind != "control"]
    everything = {*known, *later}
    names = ", ".join(sorted(later)) or "none"
    slow = private["slow_cases"]
    unlisted = sorted(
        {item.case for item in failing if item.repaired and item.case not in everything}
    )
    parts = [
        "# Private: do not publish before the final evaluation",
        "",
        f"Cases that only a version of the places 9 to 18 repairs: {names}.",
        f"Cases of group B with a similar cause: {similar} of {len(groups['B'])}.",
        f"Cases that were slow in the measuring: {', '.join(slow) or 'none'}.",
        (
            "Repaired, although neither the case files nor the measuring knew a repair. "
            f"They are in no repair rate: {', '.join(unlisted) or 'none'}."
        ),
        "",
        table("Repairs, with these cases", rates(failing, everything)),
        table("Repairs, without these cases", rates(failing, set(known) - later)),
        table(
            "How the jobs of the slow cases ended",
            endings([item for item in failing if item.case in slow]),
        ),
    ]
    for name, chosen in groups.items():
        own = [item for item in failing if item.case in chosen]
        parts += [
            table(f"Group {name}: repairs", rates(own, everything)),
            table(f"Group {name}: effort", costs(own)),
            table(f"Group {name}: how the jobs ended", endings(own)),
        ]
    return "\n".join(parts) + "\n"


def write_trial(folder: Path, found: Round, fixed: FixedLoader) -> None:
    states = found.states()
    results = [result_of(state, found.cases[state.job.case], fixed) for state in states]
    parts = [
        "# Trial of the script. Never counted",
        "",
        *body(states, results, {i.case for i in results if i.kind != "control"}),
    ]
    write(folder / "report.md", ("\n".join(parts) + "\n").encode())
    save(folder / "report.json", {"jobs": [asdict(item) for item in results]})
