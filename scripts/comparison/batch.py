"""Run the jobs of a round, one at a time. It can stop and go on at any job.

It holds no repair logic: every job goes to the shared job service. The screen shows only
the number of a job, its case, its strategy and one word.
"""

from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep, time
from typing import Any

from reproproof.ai_failover import AiJob, Breaker, Ending, Mode
from reproproof.ai_provider import MAX_REQUESTS, KeyRing, Reply, Request
from reproproof.ai_settings import ProviderSettings
from reproproof.job_output import JobReport
from reproproof.jobs import JobInputError, JobRequest, JobService
from scripts import measure_harder_cases as measuring
from scripts.comparison.check import Computer, Line, SleepWatch
from scripts.comparison.counter import RequestCounter
from scripts.comparison.model_test import _Hold, provider
from scripts.comparison.private import Stop, keep, save
from scripts.comparison.rounds import END, SERIOUS, Job, Round, State, digest
from scripts.comparison.verdict import (
    OWN_KEY_FOUND,
    End,
    Reading,
    Verdict,
    problems,
    problems_of,
    serious_kinds,
)

# While waiting for free requests, the time is looked at again after this long.
PAUSE_STEP = 60.0
OUTAGES_IN_A_ROW = 2
FINISHED, TO_REPEAT, STOPPED = "finished", "to repeat", "stopped"
# The trial: at most this many requests, for all of its sessions together.
TRIAL_REQUESTS = 32


class _Serious:
    """The serious answers of one job, saved at once and also kept in memory.

    Otherwise a crash before the report would turn a final stop into an outage.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self.kinds: tuple[str, ...] = ()

    def note(self, kinds: Collection[str | None]) -> None:
        now = serious_kinds([*self.kinds, *kinds])
        if now == self.kinds:
            return
        self.kinds = now
        # A locked file may not replace the answer. The report and the end repeat it.
        with suppress(OSError):
            save(self._path, {"kinds": list(now)})

    @contextmanager
    def shown(self, say: Callable[[str], None]) -> Iterator[None]:
        """If anything fails, show the answer, because it may be saved nowhere."""
        try:
            yield
        except BaseException:
            if self.kinds:
                say(f"This job had a serious problem: {', '.join(self.kinds)}.")
                say("Write it down, because it may not be saved. Then look at the")
                say("page of the provider before you start anything again.")
            raise


class _NotingJob(AiJob):
    """The AI requests of one job. A serious answer is noted before anything goes on."""

    def __init__(self, serious: _Serious, *options: Any, **more: Any) -> None:
        super().__init__(*options, **more)
        self._serious = serious

    def ask(self, request: Request) -> Reply | Ending:
        try:
            return super().ask(request)
        finally:
            self._serious.note(problems_of(self.record()))


@dataclass
class Batch:
    round: Round
    settings: ProviderSettings
    keys: KeyRing
    counter: RequestCounter
    fixed_versions: Path
    computer: Computer
    # The full check before a batch, and the short one around a job.
    check: Callable[[], bool]
    short_check: Callable[[], Sequence[Line]]
    # Raises Stop if anything has changed since the freeze.
    unchanged: Callable[[], None]
    service: Callable[..., JobService] = JobService
    say: Callable[[str], None] = print
    clock: Callable[[], float] = time
    pause: Callable[[float], None] = sleep
    now: Callable[[], float] = monotonic
    # The trial repeats nothing and has its own limit of requests.
    trial: bool = False
    _outages: int = field(default=0, init=False)

    def run(self) -> bool:
        """Go on until every job is final. The caller has just made the full check."""
        self.say("Ctrl-C stops the running job. It then uses up one repeat")
        with _Hold() as hold:
            checked = True
            while True:
                states = self.round.states()
                waiting = [state for state in states if state.new]
                if not waiting:
                    waiting = [state for state in states if state.to_repeat]
                if not waiting:
                    return True
                if not checked and not self.check():
                    raise Stop("The check failed, so nothing more was started")
                checked = False
                for state in waiting:
                    if not self._until_done(state, states, hold):
                        return False

    def _until_done(self, state: State, states: list[State], hold: _Hold) -> bool:
        """Run one job. After an empty daily limit it starts again from the beginning."""
        while True:
            verdict = self._one(state, states, hold)
            if verdict is not Verdict.PAUSED:
                break
            # Our own count was too low. The provider has the last word.
            self.counter.raise_to(self.settings.limits.requests_per_day)
            if self.trial:
                raise Stop("The free requests of today are used up")
        self._outages = self._outages + 1 if verdict is Verdict.OUTAGE else 0
        if self._outages >= OUTAGES_IN_A_ROW:
            self.say("Two outages directly after each other. The batch ends here.")
            return False
        return True

    def _one(self, state: State, states: list[State], hold: _Hold) -> Verdict:
        job = state.job
        if job.uses_ai:
            self._wait_for_requests(state, states, hold)
        ready = [
            Line("Power supply is connected", self.computer.on_power()),
            *self.short_check(),
        ]
        if hold.pressed:
            raise KeyboardInterrupt
        if not all(line.ok for line in ready):
            for line in ready:
                if not line.ok:
                    self.say(line.text())
            raise Stop("The check before the job failed. It was not started or counted")
        # The last thing before the start, because the check takes some seconds.
        self.unchanged()
        if hold.pressed:
            raise KeyboardInterrupt
        reading = self._start(job, hold)
        after = self.round.state(job)
        word = (
            STOPPED
            if reading.verdict in (Verdict.CANCELLED, Verdict.STOP, Verdict.FINAL)
            else TO_REPEAT
            if reading.verdict is Verdict.PAUSED
            or reading.verdict is Verdict.OUTAGE
            and (after.to_repeat or self.trial)
            else FINISHED
        )
        self.say(
            f"Job {job.number} of {len(self.round.jobs)}, {job.case}, "
            f"{job.strategy}: {word}"
        )
        if reading.verdict in (Verdict.STOP, Verdict.FINAL):
            raise Stop(
                "The whole comparison stops here, because the job had a serious problem: "
                f"{', '.join(reading.causes)}. What was saved about it is beside your "
                "settings. Decide first"
            )
        if hold.pressed or reading.verdict is Verdict.CANCELLED:
            raise KeyboardInterrupt
        return reading.verdict

    def _start(self, job: Job, hold: _Hold) -> Reading:
        """Run one job in a service of its own, and save everything about it."""
        folder = self.round.new_run(
            job,
            {
                "started_utc": datetime.now(UTC).isoformat(),
                "started": self.clock(),
                "model": self.settings.model.name,
            },
        )
        serious = _Serious(folder / SERIOUS)
        with serious.shown(self.say):
            return self._work(job, hold, folder, serious)

    def _work(self, job: Job, hold: _Hold, folder: Path, serious: _Serious) -> Reading:
        case = self.round.cases[job.case]
        service: JobService = self.service(
            own_keys=self.keys,
            start_ai=lambda keys, seconds, now, wait: _NotingJob(
                serious,
                [provider(self.settings, keys, self.counter.counting(service.send))],
                Breaker(),
                mode=Mode.FIXED,
                model=self.settings.model,
                seconds=seconds,
                now=now,
                sleep=wait,
            ),
            more_cases=measuring.CASES,
        )
        _note_reports(service, serious)
        request = JobRequest(
            folder / "job",
            case=case.folder / "case.json",
            strategy=job.strategy,
            step_timeout=case.step_timeout,
            fixed_versions=self.fixed_versions,
        )
        error, begun = None, self.now()
        with SleepWatch(self.computer) as watch:
            try:
                name = service.submit(request)
                with hold.passing_on(_cancel(service)):
                    service.run(name)
            except KeyboardInterrupt:
                error = "KeyboardInterrupt"
            except Exception as problem:  # noqa: BLE001 - its text can be private
                error = type(problem).__name__
                if isinstance(problem, JobInputError) and (
                    OWN_KEY_FOUND in str(problem) or "API key is in" in str(problem)
                ):
                    error = "own_key"
                    serious.note([error])
        seconds = self.now() - begun
        end = End(error, watch.slept, hold.pressed, serious=serious.kinds)
        after, path = None, folder / "job" / "report.json"
        report, report_sha256 = None, None
        if path.is_file():
            # An error can still come after the report, so the file decides.
            try:
                keep(path)
                data = path.read_bytes()
                report = JobReport.model_validate_json(data)
                report_sha256 = digest(data)
            except (OSError, ValueError):
                # A locked report may not keep a serious answer out of the end.
                if not serious.kinds:
                    raise
        if not serious.kinds and self.round.reading(job, report, end).needs_check:
            lines = self.short_check()
            after = {
                "passed": all(line.ok for line in lines),
                "lines": [vars(line) for line in lines],
            }
            end = End(error, watch.slept, hold.pressed, bool(after["passed"]))
        save(
            folder / END,
            {
                "finished_utc": datetime.now(UTC).isoformat(),
                "seconds": round(seconds, 3),
                "error": error,
                "slept": end.slept,
                "slept_seconds": round(watch.seconds, 3),
                "ctrl_c": end.ctrl_c,
                "after": after,
                "report_sha256": report_sha256,
                "serious": list(serious.kinds),
            },
        )
        if self.counter.failed:
            raise Stop("A request could not be counted, so it was not sent")
        return self.round.state(job).runs[-1].reading

    def _wait_for_requests(
        self, state: State, states: list[State], hold: _Hold
    ) -> None:
        """Wait until enough requests are free. This is no outage and no repeat."""
        needed = MAX_REQUESTS
        if self.trial:
            sent = sum(map(_sent, self.round.states()))
            if sent + MAX_REQUESTS > TRIAL_REQUESTS:
                raise Stop(
                    f"The next job could go past the {TRIAL_REQUESTS} requests of the "
                    "trial, so it was not started"
                )
        elif state.new:
            # The jobs of a case run directly after each other, so all of them must fit.
            needed *= sum(
                other.new and other.job.uses_ai and other.job.number >= state.job.number
                for other in states
                if other.job.case == state.job.case
            )
        limits, told = self.settings.limits, False
        while True:
            wait = self.counter.seconds_until(
                needed,
                a_day=limits.requests_per_day,
                a_minute=limits.requests_per_minute,
                at_once=MAX_REQUESTS,
            )
            if wait <= 0:
                return
            if not told and wait > PAUSE_STEP:
                self.say(
                    f"Waiting for free requests, about {wait / 3600:.1f} hours. "
                    "No repeat is used up. Ctrl-C is safe now"
                )
            told = True
            with hold.open():
                self.pause(min(wait, PAUSE_STEP))


def _note_reports(service: JobService, serious: _Serious) -> None:
    """Note a serious ending also directly before the report is written.

    An own key in the output of an install is known only there.
    """
    commit = service._commit

    def noted(job: Any, staged: Path, output: Path, report: JobReport) -> None:
        serious.note(problems(report))
        commit(job, staged, output, report)

    service._commit = noted  # type: ignore[method-assign]


def _cancel(service: JobService) -> Callable[[], None]:
    """Return what the service itself does at Ctrl-C while its job runs."""
    job = service._job
    assert job is not None
    return job.cancelled.set


def _sent(state: State) -> int:
    """Count the requests of a job. Without a report it could have sent all of them."""
    return sum(
        (run.report.ai.requests if run.report.ai is not None else 0)
        if run.report is not None
        else MAX_REQUESTS
        for run in state.runs
        if state.job.uses_ai
    )
