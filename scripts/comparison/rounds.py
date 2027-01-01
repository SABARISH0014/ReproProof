"""The jobs of one round, their fixed order, and what is saved about each run.

    <round>/jobs/<number>-<case>-<strategy>/run-<number>/
        start.json     saved before the job starts
        job/           the report and the logs of the product
        serious.json   only after a serious answer to an AI request, saved at once
        end.json       saved after the job and the check that may follow it. It repeats a
                       serious answer, in case the two files before could not be saved
        decision.json  what the user wrote after a stop

A run is never overwritten or deleted. The state of a job is always read from these files.
"""

import hashlib
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from random import Random
from typing import Any

from reproproof.job_output import JobReport
from reproproof.jobs import AI_STRATEGIES
from scripts.comparison.cases import ComparisonCase
from scripts.comparison.private import Stop, parse, save
from scripts.comparison.verdict import (
    NEEDS_REASON,
    REPEATED,
    End,
    Expected,
    Reading,
    Verdict,
    problems,
    read_run,
    serious_kinds,
)

STRATEGIES = ("rule", "ai", "hybrid")
# All six orders in turn, so that no strategy always follows the same other one. In three
# cases that follow each other, each strategy is first once.
ORDERS = (
    ("rule", "ai", "hybrid"),
    ("ai", "hybrid", "rule"),
    ("hybrid", "rule", "ai"),
    ("rule", "hybrid", "ai"),
    ("ai", "rule", "hybrid"),
    ("hybrid", "ai", "rule"),
)
# The first run and at most two repeats, for all reasons together.
RUNS = 3
START, SERIOUS, END, DECISION, LOOKED = (
    "start.json",
    "serious.json",
    "end.json",
    "decision.json",
    "provider-page-seen.json",
)
UNREADABLE = "a saved file could not be read"
UNREADABLE_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)

Order = Sequence[tuple[str, Sequence[str]]]


@dataclass(frozen=True)
class Job:
    number: int
    case: str
    strategy: str
    # Its place among the three jobs of the case, from 1.
    place: int

    @property
    def folder(self) -> str:
        return f"{self.number:02}-{self.case}-{self.strategy}"

    @property
    def uses_ai(self) -> bool:
        return self.strategy in AI_STRATEGIES


def random_order(cases: Sequence[ComparisonCase], seed: int) -> Order:
    """Mix the cases. The harder ones get the first orders, so that they are balanced."""
    mixed = sorted(cases, key=lambda case: case.id)
    Random(seed).shuffle(mixed)
    by_kind = sorted(mixed, key=lambda case: case.kind != "harder")
    orders = {
        case.id: ORDERS[place % len(ORDERS)] for place, case in enumerate(by_kind)
    }
    return [(case.id, orders[case.id]) for case in mixed]


def jobs_of(order: Order) -> list[Job]:
    pairs = [
        (case, strategy, place)
        for case, strategies in order
        for place, strategy in enumerate(strategies, 1)
    ]
    return [Job(number, *pair) for number, pair in enumerate(pairs, 1)]


@dataclass(frozen=True)
class Run:
    folder: Path
    start: Mapping[str, Any]
    report: JobReport | None
    end: End | None
    reading: Reading
    decision: str | None

    @property
    def verdict(self) -> Verdict:
        return self.reading.verdict

    @property
    def needs_reason(self) -> bool:
        return self.verdict in NEEDS_REASON and self.decision is None


@dataclass(frozen=True)
class State:
    """What the saved runs of one job say."""

    job: Job
    runs: tuple[Run, ...]
    allowed: int

    @property
    def used(self) -> list[Run]:
        """The runs that count towards the limit. A pause at the daily limit does not."""
        return [run for run in self.runs if run.verdict is not Verdict.PAUSED]

    @property
    def last(self) -> Run | None:
        """The run that decides. It is the last one, never the best one."""
        return self.used[-1] if self.used else None

    @property
    def new(self) -> bool:
        return self.last is None

    @property
    def to_repeat(self) -> bool:
        return (
            self.last is not None
            and self.last.verdict in REPEATED
            and len(self.used) < self.allowed
        )

    @property
    def final(self) -> bool:
        return not (self.new or self.to_repeat)


@dataclass(frozen=True)
class Round:
    folder: Path
    jobs: Sequence[Job]
    cases: Mapping[str, ComparisonCase]
    expected: Expected
    # Older rounds whose rule jobs stay valid, because only the model has changed.
    older: Sequence[Path] = ()
    allowed: int = RUNS

    def state(self, job: Job) -> State:
        parents = [self.folder] if job.uses_ai else [*self.older, self.folder]
        folders = [
            path for parent in parents for path in _runs(parent / "jobs" / job.folder)
        ]
        return State(
            job, tuple(self._read(job, path) for path in folders), self.allowed
        )

    def states(self) -> list[State]:
        return [self.state(job) for job in self.jobs]

    def _read(self, job: Job, folder: Path) -> Run:
        try:
            return self._one(job, folder)
        except (OSError, ValueError, KeyError, TypeError):
            raise Stop(
                f"A saved run of job {job.number} cannot be read or was changed"
            ) from None

    def _one(self, job: Job, folder: Path) -> Run:
        start = _optional(folder / START)
        if start is None:
            # The program ended between the new folder and this file.
            start = {}
        elif (start["case"], start["strategy"]) != (job.case, job.strategy):
            raise ValueError("Another job")
        report, end, noted, unreadable = _saved_answers(folder)
        if unreadable and not noted:
            # Nobody knows what the file said, so it is no outage and no result.
            raise ValueError("A saved file cannot be read")
        reading = self.reading(job, report, end, noted)
        if unreadable:
            reading.causes += (UNREADABLE,)
        decision = _optional(folder / DECISION)
        return Run(
            folder,
            start,
            report,
            end,
            reading,
            None if decision is None else str(decision["text"]),
        )

    def reading(
        self,
        job: Job,
        report: JobReport | None,
        end: End | None,
        noted: Collection[str] = (),
    ) -> Reading:
        return read_run(
            report,
            end,
            case=job.case,
            strategy=job.strategy,
            image=self.cases[job.case].image,
            expected=self.expected,
            noted=noted,
        )

    def new_run(self, job: Job, start: Mapping[str, object]) -> Path:
        """Save the start in a new folder. Older runs also give the number."""
        number = len(self.state(job).runs) + 1
        folder = self.folder / "jobs" / job.folder / f"run-{number}"
        folder.mkdir(parents=True)
        save(
            folder / START,
            {
                "job": job.number,
                "case": job.case,
                "strategy": job.strategy,
                "place": job.place,
                "run": number,
                **start,
            },
        )
        return folder


def _saved_answers(
    folder: Path,
) -> tuple[JobReport | None, End | None, tuple[str, ...], bool]:
    """Read the three places that can hold a serious answer, each one on its own.

    Return the report, the end, every serious answer of all places, and whether one of
    the files cannot be read. Such a file never hides what another one says.
    """
    noted: list[str | None] = []
    report, end, saved, unreadable = None, None, None, False
    try:
        early = _optional(folder / SERIOUS)
        if early is not None:
            noted += _known(early["kinds"], at_least_one=True)
    except UNREADABLE_ERRORS:
        unreadable = True
    has_end = True
    try:
        has_end = (folder / END).exists()
        saved = _optional(folder / END)
        if saved is not None:
            end = _end(saved)
            noted += end.serious
    except UNREADABLE_ERRORS:
        saved, unreadable = None, True
    path = folder / "job" / "report.json"
    try:
        if path.is_file():
            data = path.read_bytes()
            # Only report version 2 is accepted here.
            report = JobReport.model_validate_json(data)
            noted += problems(report)
            if saved is not None and saved["report_sha256"] != digest(data):
                raise ValueError("Another report")
        elif saved is not None and saved["report_sha256"] is not None:
            raise ValueError("The report is missing")
    except UNREADABLE_ERRORS as error:
        report = None
        # After a power failure the file can be empty. Then there is no end.
        if has_end or not isinstance(error, ValueError):
            unreadable = True
    return report, end, serious_kinds(noted), unreadable


def _end(saved: Mapping[str, Any]) -> End:
    after = saved["after"]
    answers = [saved["slept"], saved["ctrl_c"]]
    if after is not None:
        answers.append(after["passed"])
    # 0 is no answer. As "no" it would turn a real result into an outage.
    if not all(type(item) is bool for item in answers):
        raise ValueError("Not a yes or no")
    return End(
        error=saved["error"],
        slept=saved["slept"],
        ctrl_c=saved["ctrl_c"],
        after=None if after is None else after["passed"],
        serious=tuple(_known(saved["serious"])),
    )


def _known(kinds: Any, *, at_least_one: bool = False) -> tuple[str, ...]:
    if (
        not isinstance(kinds, list)
        or (at_least_one and not kinds)
        or len(serious_kinds(kinds)) != len(kinds)
    ):
        raise ValueError("Another form")
    return tuple(kinds)


def _runs(parent: Path) -> list[Path]:
    return sorted(parent.glob("run-*"), key=lambda path: int(path.name[4:]))


def _optional(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    value = parse(path.read_bytes())
    if not isinstance(value, dict):
        raise TypeError("Another form")
    return value


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ask_decisions(
    round_: Round, ask: Callable[[str], str], say: Callable[[str], None]
) -> None:
    """Ask for every missing reason. Without an answer nothing goes on."""
    for state in round_.states():
        for run in state.runs:
            name = f"Job {state.job.number} ({state.job.case}, {state.job.strategy})"
            if run.end is None and state.job.uses_ai:
                _look_at_provider(name, run.folder, ask, say)
            if not run.needs_reason:
                continue
            if run.verdict is Verdict.CANCELLED:
                question = f"{name} was stopped by hand. Why? "
            else:
                say(f"{name} ended with a serious problem: {_causes(run)}.")
                say("Its report is in the folder of this round beside your settings.")
                if run.verdict is Verdict.FINAL:
                    say("This job never counts as repaired, and it is not repeated.")
                else:
                    say("If nothing was changed, it runs again and uses up a repeat.")
                question = "What did you decide? Press only Enter to decide later: "
            text = ask(question).strip()
            if not text:
                raise Stop("Nothing was started. A written reason is missing")
            save(run.folder / DECISION, {"text": text})


def _causes(run: Run) -> str:
    return ", ".join(run.reading.causes) or run.verdict.value


def _look_at_provider(
    name: str, folder: Path, ask: Callable[[str], str], say: Callable[[str], None]
) -> None:
    """A request can be open, so nobody knows what the provider answered."""
    if (folder / LOOKED).exists():
        return
    say(f"{name} has no saved end. Look at the page of the provider first:")
    say("- Is the plan still free, without a demand for payment?")
    say("- Is your key still valid, without a warning?")
    if ask("Is everything in order? Type yes: ").strip().lower() != "yes":
        raise Stop("Nothing was started. Decide first")
    save(folder / LOOKED, {"everything_in_order": True})
