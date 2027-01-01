"""Prepare the comparison of the three searches. Only the user runs this.

    python scripts/run_comparison.py settings      write an empty settings file once
    python scripts/run_comparison.py check         network, Docker, files and computer
    python scripts/run_comparison.py first-error   the first failure with and without limits
    python scripts/run_comparison.py model-test    20 requests with made-up tasks
    python scripts/run_comparison.py run --trial   9 jobs that are never counted
    python scripts/run_comparison.py freeze        save what may not change any more
    python scripts/run_comparison.py run           start the comparison, or go on with it
    python scripts/run_comparison.py report        after the last job. Also with --trial

It holds no repair logic. Paths are in a settings file outside the repository, so every
command stays short. The screen shows no version, no result of a case and no path from
the settings. `run` starts nothing without a freeze that is committed.
"""

import argparse
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import sleep, time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reproproof.ai_http import Answer, Sender, Target, noting_post
from reproproof.ai_keys import KeyFileError, load_keys
from reproproof.ai_notice import RECEIVERS, privacy_notice
from reproproof.ai_provider import ApiKey
from reproproof.ai_settings import GEMINI, ProviderSettings
from reproproof.connection import Ipv4Fallbacks
from reproproof.environment import CommandExecutor
from reproproof.execution import step_subprocess_executor
from reproproof.jobs import JobService
from scripts.comparison import first_error, freeze, model_test, private, report
from scripts.comparison.batch import Batch
from scripts.comparison.cases import fixed_loader, load_cases
from scripts.comparison.check import Checker, Computer, Line, awake
from scripts.comparison.counter import RequestCounter
from scripts.comparison.first_error import first_errors
from scripts.comparison.private import Settings, Stop, new_folder, parse, save
from scripts.comparison.rounds import Round, ask_decisions
from scripts.make_fixed_versions import Parser

COMMANDS = (
    "settings",
    "check",
    "first-error",
    "model-test",
    "freeze",
    "run",
    "report",
)
WITH_TRIAL = ("run", "report")
MOST_SHOWN = 100_000
# In the folder of the settings.
TESTS = "model-test"
GIVEN_UP = "given-up-models.json"


@dataclass
class Command:
    """One command, with everything from outside as a replaceable part."""

    home: Path = private.HOME
    executor: CommandExecutor = step_subprocess_executor
    computer: Computer = field(default_factory=Computer)
    checker: Checker | None = None
    ask: Callable[[str], str] = input
    say: Callable[[str], None] = print
    # Only for tests. Normally each test makes its own sender.
    sender: Sender | None = None
    clock: Callable[[], float] = time
    pause: Callable[[float], None] = sleep
    git: freeze.Git = freeze.git
    root: Path = freeze.ROOT
    service: Callable[..., JobService] = JobService

    def __post_init__(self) -> None:
        self.checks = self.checker or Checker(self.executor, self.computer)
        self.around = freeze.Surroundings(self.executor, self.git, self.root)

    def run(self, name: str, trial: bool = False) -> bool:
        if name == "settings":
            return self.settings()
        with private.only_one(self.home), awake(self.computer):
            settings = private.load_settings(self.home)
            output = settings.output()
            return {
                "check": self.check,
                "first-error": self.first_error,
                "model-test": self.model_test,
                "freeze": self.freeze,
                "run": self.trial if trial else self.compare,
                "report": self.trial_report if trial else self.report,
            }[name](settings, output)

    def settings(self) -> bool:
        made = private.write_template(self.home)
        place = self.home / private.SETTINGS
        self.say(
            f"Fill in this file: {place}"
            if made
            else f"The settings file exists and was not changed: {place}"
        )
        return True

    # The checks

    def _show(self, lines: Sequence[Line], folder: Path) -> bool:
        good = all(line.ok for line in lines)
        save(
            folder / "result.json",
            {
                "passed": good,
                "saved_utc": datetime.now(UTC).isoformat(),
                "lines": [vars(line) for line in lines],
            },
        )
        for line in lines:
            self.say(line.text())
        return good

    def check(self, settings: Settings, output: Path) -> bool:
        return self._check(
            settings, output, frozen=(self.root / freeze.FREEZE).exists()
        )

    def _check(self, settings: Settings, output: Path, *, frozen: bool) -> bool:
        fixed = fixed_loader(settings.folder("fixed_versions"))
        lines = self.checks.all(self._model().host, output, load_cases, fixed)
        if frozen:
            try:
                found = freeze.committed(self.home, self.around)
                freeze.verify(found, load_cases(), fixed, self.around)
                lines.append(Line("Nothing has changed since the freeze", True))
            except Stop as problem:
                line = Line("Nothing has changed since the freeze", False, str(problem))
                lines.append(line)
        good = self._show(lines, new_folder(output, "checks"))
        self.say("RESULT: ok" if good else "RESULT: not ok. Do not start anything")
        return good

    def _standing(self) -> model_test.Standing:
        """Read the tests beside the settings. Another output folder hides none."""
        return model_test.standing(
            model_test.saved_tests(self.home / TESTS), self._given_up()
        )

    def _given_up(self) -> dict[str, str]:
        path = self.home / GIVEN_UP
        if not path.exists():
            return {}
        try:
            return {
                str(name): str(why) for name, why in parse(path.read_bytes()).items()
            }
        except (OSError, ValueError, AttributeError):
            raise Stop("The list of models that were given up is damaged") from None

    def _model(self) -> ProviderSettings:
        """Return the model whose host must be reachable."""
        return self._standing().settings or GEMINI

    def first_error(self, settings: Settings, output: Path) -> bool:
        if not self._check(settings, output, frozen=False):
            return False
        cases, fixed = load_cases(), fixed_loader(settings.folder("fixed_versions"))
        good = first_errors(
            cases,
            fixed,
            self.executor,
            new_folder(output, first_error.FOLDER),
            self.say,
            freeze.tested_digest(cases, fixed),
        )
        self.say(
            "RESULT: ok"
            if good
            else "RESULT: the comparison may not start. The reasons are in your output "
            "folder. Decide first"
        )
        return good

    # The model

    def _provider_reached(self, host: str) -> bool:
        """Trouble with another host must not excuse the model."""
        lines = self.checks.connection(host)
        return all(line.ok for line in lines if line.name.endswith(f" to {host}"))

    def _yes(self, question: str) -> bool:
        return self.ask(f"{question} Type yes: ").strip().lower() == "yes"

    def model_test(self, settings: Settings, output: Path) -> bool:
        found = self._standing()
        model = found.settings
        if model is None:
            self.say("RESULT: no model is left, so the comparison waits")
            return False
        name = model.model.name
        if found.passed:
            self.say(f"RESULT: {name} has already passed")
            return True
        if (wait := found.not_before - self.clock()) > 0:
            raise Stop(f"{name} may be tested again in {int(wait // 60) + 1} minutes")
        if found.stopped and not self._yes(
            f"The last test of {name} ended with a serious problem. The reason is in "
            f"the folder {TESTS} beside your settings. Did you solve it?"
        ):
            raise Stop("Nothing was sent. Decide first")
        if found.open:
            self.say(f"The last test of {name} ended before its result was certain.")
            self.say("It does not count. Look at the page of the provider first:")
            self.say("- Is the plan still free, without a demand for payment?")
            self.say("- Is your key still valid, without a warning?")
            self.say("- How many requests does it show for today?")
            self.say("- Was there an outage, or was your own connection down?")
            if not self._yes("Is everything in order, and may a new test start?"):
                raise Stop("Nothing was sent. Decide first")
        keys = load_keys(settings.key_file(), (model.model.provider,))
        if not self._show(
            self.checks.connection(model.host), new_folder(output, "checks")
        ):
            raise Stop("The connection does not work, so nothing was sent")
        counter = RequestCounter(self.home, model.model, now=self.clock)
        self._ready(model, counter)
        fallbacks = Ipv4Fallbacks()

        def send(target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
            return noting_post(fallbacks.note, target, key, body, timeout)

        folder = new_folder(self.home, TESTS)
        result = model_test.ModelTest(
            model,
            keys,
            counter,
            self.sender or send,
            lambda: self._provider_reached(model.host),
            folder,
            say=self.say,
            clock=self.clock,
            pause=self.pause,
        ).run()
        save(folder / "ipv4-fallbacks.json", fallbacks.record())
        self.say(f"RESULT: {name}: {result}")
        if result == model_test.STOPPED:
            self.say(
                "Do not start it again. The reason is in the folder "
                f"{TESTS} beside your settings."
            )
        return result == model_test.PASSED

    def _ready(self, model: ProviderSettings, counter: RequestCounter) -> None:
        """Ask about the limits, the requests of today and the consent."""
        limits = model.limits
        self._limits_and_number(model, counter)
        needed = model_test.REQUESTS
        wait = counter.seconds_until(
            needed,
            a_day=limits.requests_per_day,
            a_minute=limits.requests_per_minute,
            # One every 30 seconds.
            at_once=2,
        )
        if wait > 60:
            raise Stop(
                f"Nothing was sent. {needed} requests are free again in "
                f"{wait / 3600:.1f} hours"
            )
        self.say(f"This sends {needed} requests to one free online AI service.")
        self.say(f"- {RECEIVERS[model.model.provider]}")
        self.say("Every package name in them is made up. Nothing of a case is sent.")
        if not self._yes("Send them?"):
            raise Stop("Nothing was sent")
        if wait:
            self.say("Waiting for less than a minute")
            self.pause(wait)

    def _limits_and_number(
        self, model: ProviderSettings, counter: RequestCounter
    ) -> None:
        name, limits = model.model.name, model.limits
        tokens = limits.tokens_per_minute
        if not self._yes(
            f"Does your account page show these limits for {name}: "
            f"{limits.requests_per_minute} requests a minute, "
            f"{'no limit of' if tokens is None else f'{tokens:,}'} tokens a minute, "
            f"{limits.requests_per_day} requests a day?"
        ):
            raise Stop("Nothing was sent. The new limits must be put in first")
        shown = self.ask("How many requests does the page show for today? ").strip()
        if not (shown.isascii() and shown.isdecimal() and int(shown) <= MOST_SHOWN):
            raise Stop("Nothing was sent. Type only the number")
        counter.raise_to(int(shown))

    # The comparison

    def freeze(self, settings: Settings, output: Path) -> bool:
        freeze.clean_repository(self.around)
        evidence = freeze.private_evidence(settings, output)
        found = self._standing()
        if found.settings is None or not found.passed:
            raise Stop("No model has passed its test yet. Run model-test")
        cases, fixed = load_cases(), fixed_loader(settings.folder("fixed_versions"))
        freeze.first_error_passed(output, freeze.tested_digest(cases, fixed))
        now = freeze.current(found.settings, cases, fixed, self.around)
        started = [item for item in freeze.all_frozen(self.home) if item.started()]
        if started and not freeze.differences(started[-1].record["frozen"], now):
            states = started[-1].round({case.id: case for case in cases}).states()
            if all(state.final for state in states):
                raise Stop("All jobs of this freeze are finished, so it stays")
            return self._give_up(found.settings.model.name)
        if not self._check(settings, output, frozen=False):
            return False
        freeze.make(self.home, cases, now, evidence, self.around, self.ask)
        self.say(f"RESULT: frozen. Commit {freeze.FREEZE} before you start the jobs")
        return True

    def _give_up(self, name: str) -> bool:
        """Only this lets the next model take the test after the first job."""
        self.say("Nothing has changed since the freeze, and jobs have already run.")
        self.say("If you only want to go on, use run. A new freeze is not needed.")
        if not self._yes(
            f"Do you want to give up the model {name}? Then all ai and hybrid jobs "
            "start again with the next model."
        ):
            raise Stop("Nothing was changed")
        why = self.ask("Why? ").strip()
        if not why:
            raise Stop("Nothing was changed. A written reason is missing")
        save(self.home / GIVEN_UP, self._given_up() | {name: why})
        self.say("RESULT: the model was given up. Run model-test for the next one")
        return True

    def compare(self, settings: Settings, output: Path) -> bool:
        frozen = freeze.committed(self.home, self.around)
        cases, fixed = load_cases(), fixed_loader(settings.folder("fixed_versions"))

        def unchanged() -> None:
            freeze.verify(frozen, load_cases(), fixed, self.around)

        unchanged()
        if frozen.model in self._given_up():
            raise Stop("This model was given up. Freeze the next one first")
        return self._jobs(
            settings,
            output,
            frozen.round({case.id: case for case in cases}),
            freeze.settings_of(frozen.model),
            unchanged,
            trial=False,
        )

    def trial(self, settings: Settings, output: Path) -> bool:
        model = self._standing().settings
        if model is None:
            raise Stop("No model is left, so the comparison waits")
        found = self._trial_round(settings, model, start=True)
        self.say("This is a trial. Its results are never counted.")

        def unchanged() -> None:
            load_cases()

        return self._jobs(settings, output, found, model, unchanged, trial=True)

    def _trial_round(
        self, settings: Settings, model: ProviderSettings, *, start: bool
    ) -> Round:
        return freeze.trial_round(
            self.home,
            model,
            {case.id: case for case in load_cases()},
            fixed_loader(settings.folder("fixed_versions")),
            start=start,
        )

    def _jobs(
        self,
        settings: Settings,
        output: Path,
        found: Round,
        model: ProviderSettings,
        unchanged: Callable[[], None],
        *,
        trial: bool,
    ) -> bool:
        ask_decisions(found, self.ask, self.say)
        open_jobs = [state.job for state in found.states() if not state.final]
        after = "report --trial" if trial else "report"
        if not open_jobs:
            self.say(f"RESULT: every job is finished. Next: {after}")
            return True
        keys = load_keys(settings.key_file(), (model.model.provider,))

        def check() -> bool:
            return self._check(settings, output, frozen=not trial)

        if not check():
            return False
        counter = RequestCounter(self.home, model.model, now=self.clock)
        if any(job.uses_ai for job in open_jobs):
            self._limits_and_number(model, counter)
            self.say(privacy_notice((model.model.provider,), hybrid=True))
            self.say("Only the approved test cases of this project are used.")
            if not self._yes("Start the jobs?"):
                raise Stop("Nothing was started")
        done = Batch(
            found,
            model,
            keys,
            counter,
            settings.folder("fixed_versions"),
            self.computer,
            check,
            lambda: self.checks.around_job(model.host, list(found.cases.values())),
            unchanged,
            service=self.service,
            say=self.say,
            clock=self.clock,
            pause=self.pause,
            trial=trial,
        ).run()
        self.say(
            f"RESULT: every job is finished. Next: {after}"
            if done
            else "RESULT: not finished. Start it again later, and it goes on"
        )
        return done

    def report(self, settings: Settings, output: Path) -> bool:
        frozen = freeze.committed(self.home, self.around)
        fixed = fixed_loader(settings.folder("fixed_versions"))
        # The cases as they were frozen. A later change may not change what is shown.
        found = frozen.round()
        ask_decisions(found, self.ask, self.say)
        if missing := sum(not state.final for state in found.states()):
            raise Stop(f"{missing} jobs are not finished, so there is no report yet")
        try:
            freeze.verify(frozen, load_cases(), fixed, self.around)
            changed = None
        except Stop as problem:
            changed = str(problem)
        groups = report.read_groups(settings.folder("first_results"), frozen.private)
        similar = self.ask("How many cases of group B share a similar cause? ").strip()
        if not (similar.isascii() and similar.isdecimal()):
            raise Stop("There is no report. Type only the number")
        folder = new_folder(output, "reports")
        report.write_reports(
            folder,
            found,
            fixed,
            groups,
            frozen,
            [item for item in freeze.all_frozen(self.home) if item.id != frozen.id],
            changed,
            int(similar),
        )
        self.say(
            f"RESULT: the report is in the folder reports/{folder.name} of your output"
        )
        return True

    def trial_report(self, settings: Settings, output: Path) -> bool:
        model = self._standing().settings
        if model is None:
            raise Stop("No model is left, so the comparison waits")
        found = self._trial_round(settings, model, start=False)
        folder = new_folder(output, "trial-reports")
        report.write_trial(
            folder, found, fixed_loader(settings.folder("fixed_versions"))
        )
        self.say(
            f"RESULT: the report is in the folder trial-reports/{folder.name} of your "
            "output. It is never counted"
        )
        return True


def main(arguments: Sequence[str] | None = None, command: Command | None = None) -> int:
    parser = Parser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--trial", action="store_true", help="9 jobs, never counted")
    chosen = parser.parse_args(arguments)
    if chosen.trial and chosen.command not in WITH_TRIAL:
        parser.error("--trial is only for run and report")
    command = command or Command()
    try:
        if chosen.trial:
            return 0 if command.run(chosen.command, trial=True) else 1
        return 0 if command.run(chosen.command) else 1
    except KeyboardInterrupt:
        command.say("Stopped by you.")
    except (Stop, KeyFileError) as error:
        command.say(f"Stopped. {error}.")
    except Exception as error:  # noqa: BLE001 - its text could hold a private value
        command.say(f"Stopped by an error of the script: {type(error).__name__}.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
