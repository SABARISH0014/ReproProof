"""Prepare the comparison of the three searches. Only the user runs this.

    python scripts/run_comparison.py settings      write an empty settings file once
    python scripts/run_comparison.py check         network, Docker, files and computer
    python scripts/run_comparison.py first-error   the first failure with and without limits
    python scripts/run_comparison.py model-test    20 requests with made-up tasks

It holds no repair logic. Paths are in a settings file outside the repository, so every
command stays short. The screen shows no version, no result of a case and no path from
the settings. The comparison itself cannot be started yet.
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
from reproproof.ai_notice import RECEIVERS
from reproproof.ai_provider import ApiKey
from reproproof.ai_settings import GEMINI, ProviderSettings
from reproproof.connection import Ipv4Fallbacks
from reproproof.environment import CommandExecutor
from reproproof.execution import step_subprocess_executor
from scripts.comparison import model_test, private
from scripts.comparison.cases import fixed_loader, load_cases
from scripts.comparison.check import Checker, Computer, Line, awake
from scripts.comparison.counter import RequestCounter
from scripts.comparison.first_error import first_errors
from scripts.comparison.private import Settings, Stop, new_folder, save
from scripts.make_fixed_versions import Parser

COMMANDS = ("settings", "check", "first-error", "model-test")
MOST_SHOWN = 100_000
# In the folder of the settings.
TESTS = "model-test"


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

    def __post_init__(self) -> None:
        self.checks = self.checker or Checker(self.executor, self.computer)

    def run(self, name: str) -> bool:
        if name == "settings":
            return self.settings()
        with private.only_one(self.home), awake(self.computer):
            settings = private.load_settings(self.home)
            output = settings.output()
            return {
                "check": self.check,
                "first-error": self.first_error,
                "model-test": self.model_test,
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
        good = self._show(
            self.checks.all(
                self._model().host,
                output,
                load_cases,
                fixed_loader(settings.folder("fixed_versions")),
            ),
            new_folder(output, "checks"),
        )
        self.say("RESULT: ok" if good else "RESULT: not ok. Do not start anything")
        return good

    def _standing(self) -> model_test.Standing:
        """Read the tests beside the settings. Another output folder hides none."""
        return model_test.standing(model_test.saved_tests(self.home / TESTS))

    def _model(self) -> ProviderSettings:
        """Return the model whose host must be reachable."""
        return self._standing().settings or GEMINI

    def first_error(self, settings: Settings, output: Path) -> bool:
        if not self.check(settings, output):
            return False
        good = first_errors(
            load_cases(),
            fixed_loader(settings.folder("fixed_versions")),
            self.executor,
            new_folder(output, "first-error"),
            self.say,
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


def main(arguments: Sequence[str] | None = None, command: Command | None = None) -> int:
    parser = Parser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", choices=COMMANDS)
    chosen = parser.parse_args(arguments).command
    command = command or Command()
    try:
        return 0 if command.run(chosen) else 1
    except KeyboardInterrupt:
        command.say("Stopped by you.")
    except (Stop, KeyFileError) as error:
        command.say(f"Stopped. {error}.")
    except Exception as error:  # noqa: BLE001 - its text could hold a private value
        command.say(f"Stopped by an error of the script: {type(error).__name__}.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
