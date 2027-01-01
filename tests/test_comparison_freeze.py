"""Tests for `freeze`, the start of `run`, the trial and what starts again after a change.

Git, Docker, the checks, the settings and the cases are made up. The jobs are the real
ones of `comparison_world`.
"""

import json
import signal
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from comparison_world import MadeUp, tree
from test_ai_failover import http
from test_ai_openrouter import ALL_KEYS
from test_comparison_run import NO_DOCKER, once

from reproproof.ai_settings import GEMINI
from reproproof.environment import CommandResult
from scripts import measure_harder_cases as measuring
from scripts import name_repairable_cases as naming
from scripts import run_comparison
from scripts.comparison import freeze, model_test, report
from scripts.comparison.check import Line
from scripts.comparison.private import Stop
from scripts.comparison.rounds import STRATEGIES, digest

CASES = {"made-up-one": "harder", "made-up-two": "easy", "made-up-control": "control"}
OTHER = next(item for item in model_test.MODELS if item != GEMINI)
START = "Start the jobs?"


class Repository:
    """A made-up Git repository with two commits at most."""

    def __init__(self, root: Path) -> None:
        self.root, self.status, self.unknown = root, "", ""
        self.committed, self.changed, self.commit = False, "", "a" * 40
        for name in ("src/tool.py", "scripts/run.py", "pyproject.toml"):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"first\n")
        (root / freeze.PROTOCOL).parent.mkdir(parents=True)
        (root / freeze.PROTOCOL).write_bytes(b"the rules\n")

    def __call__(self, arguments: Sequence[str]) -> str:
        match arguments[0]:
            case "status":
                return self.status
            case "ls-files" if "--others" in arguments:
                return self.unknown
            case "ls-files":
                return freeze.FREEZE if self.committed else ""
            case "rev-parse":
                return self.commit + "\n"
            case "diff":
                return self.changed
        raise AssertionError(arguments)


class Study:
    """The whole command, with a finished preparation."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world = MadeUp(tmp_path, monkeypatch, CASES)
        self.home, self.output = world.home, tmp_path / "output"
        self.repository = Repository(tmp_path / "repository")
        self.docker = "29.0 29.0"
        self.good, self.answers = True, dict[str, str]()
        self.asked: list[str] = []
        self.models = [GEMINI.model.name]
        self.folders = {}
        for name in ("first", "later", "repeated_first", "repeated_later"):
            folder = tmp_path / name
            folder.mkdir()
            groups = {"A": ["made-up-one"], "B": [], "C": []}
            (folder / "summary.json").write_text(json.dumps({"groups": groups}))
            self.folders[f"{name}_results"] = folder
        lines = {
            "key_file": tmp_path / "keys",
            "fixed_versions": world.fixed_folder,
            "output": self.output,
            **self.folders,
        }
        (self.home / "settings.txt").write_text(
            "\n".join(f"{name} = {path}" for name, path in lines.items())
        )
        monkeypatch.setattr(
            measuring,
            "load_frozen",
            lambda path: ([SimpleNamespace(id="made-up-one")], set()),
        )
        monkeypatch.setattr(
            run_comparison, "load_cases", lambda: list(world.cases.values())
        )
        monkeypatch.setattr(run_comparison, "load_keys", lambda path, names: ALL_KEYS)
        monkeypatch.setattr(
            model_test,
            "saved_tests",
            lambda path: [
                {"model": name, "result": model_test.PASSED, "saved": 1.0}
                for name in self.models
            ],
        )
        order = [
            (name, strategies)
            for name, (_, strategies) in zip(
                ("made-up-control", "made-up-two"), freeze.TRIAL_ORDER, strict=False
            )
        ]
        monkeypatch.setattr(freeze, "TRIAL_ORDER", order)
        self.prepare()

    def prepare(self, result: str = "same", names: Sequence[str] = ()) -> None:
        self.output.mkdir(exist_ok=True)
        data = json.dumps({"cases": list(names)}).encode()
        (self.output / naming.LIST).write_bytes(data)
        self.compared = {
            "result": result,
            "summaries_sha256": {
                name: digest((self.folders[name] / "summary.json").read_bytes())
                for name in naming.FOLDERS
            },
            "list_sha256": digest(data),
            "slow_cases": [],
        }
        self.write_compared()
        tested = freeze.tested_digest(list(self.world.cases.values()), self.world.fixed)
        self.first_error(passed=True, tested_sha256=tested)

    def write_compared(self) -> None:
        (self.output / naming.COMPARED).write_text(json.dumps(self.compared))

    def first_error(self, **value: Any) -> None:
        folder = freeze.new_folder(self.output, "first-error")
        (folder / "result.json").write_text(json.dumps(value))

    def ask(self, text: str) -> str:
        self.asked.append(text)
        for part, reply in self.answers.items():
            if part in text:
                return reply
        if "How many requests" in text:
            return "0"
        if "similar cause" in text:
            return "0"
        return "yes"

    def __call__(self, *arguments: str) -> int:
        lines = lambda *rest: [Line("made-up check", self.good)]
        command = run_comparison.Command(
            home=self.home,
            executor=lambda argv, **options: CommandResult(0, self.docker.encode()),
            computer=self.world.computer,
            checker=SimpleNamespace(  # type: ignore[arg-type]
                all=lines, around_job=lambda *rest: self.world.short_check()
            ),
            say=self.world.said.append,
            ask=self.ask,
            clock=self.world.clock,
            pause=self.world.clock.sleep,
            git=self.repository,
            root=self.repository.root,
            service=self.world.service,
        )
        self.world.said.clear()
        return run_comparison.main(list(arguments), command)

    def freeze_now(self) -> freeze.Frozen:
        assert self("freeze") == 0, self.world.screen
        self.repository.committed = True
        return self.last

    @property
    def last(self) -> freeze.Frozen:
        return freeze.all_frozen(self.home)[-1]

    @property
    def screen(self) -> str:
        return self.world.screen


@pytest.fixture
def study(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Study:
    return Study(tmp_path, monkeypatch)


# From the freeze to the report


def test_the_whole_way(study: Study, tmp_path: Path) -> None:
    study.prepare(names=["made-up-one"])
    # Without a freeze, and without its commit, no job starts.
    assert study("run") == 1 and "Nothing is frozen" in study.screen
    assert study("freeze") == 0
    assert study("run") == 1 and "not committed" in study.screen
    assert study.world.started == []
    study.repository.committed = True
    assert study("report") == 1 and "9 jobs are not finished" in study.screen
    assert study("run") == 0, study.screen
    assert len(study.world.started) == 9
    # A finished round starts nothing again.
    assert study("run") == 0 and len(study.world.started) == 9
    assert study("report") == 0, study.screen
    (folder,) = (study.output / "reports").iterdir()
    assert {path.name for path in folder.iterdir()} == {
        "report.md",
        "report.json",
        "private-groups.md",
    }
    # Neither the screen nor the public report names a place 9 to 18 or a group.
    public = (folder / "report.md").read_text("utf-8")
    assert "Group A" not in public and "Group A" in (
        folder / "private-groups.md"
    ).read_text("utf-8")
    assert str(tmp_path) not in study.screen


def test_the_file_for_the_repository_holds_nothing_private(
    study: Study, tmp_path: Path
) -> None:
    study.prepare(names=["made-up-one"])
    frozen = study.freeze_now()
    text = (study.repository.root / freeze.FREEZE).read_text("utf-8")
    record = json.loads(text)
    assert "repairable_only_later" not in text and "summaries" not in text
    assert "groups" not in text and tmp_path.as_posix() not in text.replace("\\", "/")
    # The hash of the list alone could be guessed, so random bytes are hashed with it.
    for value in ("made-up-one",), ():
        plain = json.dumps({"cases": list(value)}).encode()
        assert digest(plain) not in text
    assert len(bytes.fromhex(frozen.private["random"])) == 32
    assert record["private_sha256"] == digest(
        (frozen.folder / "private.json").read_bytes()
    )
    assert study.freeze_now().private["random"] != frozen.private["random"]


@pytest.mark.parametrize("model", [item.model.name for item in model_test.MODELS])
def test_the_protocol_does_not_name_the_chosen_model_as_fixed(model: str) -> None:
    """So a change of the model alone changes no other hash."""
    text = (freeze.ROOT / freeze.PROTOCOL).read_text("utf-8")
    assert "The freeze file names it" in text and model not in text


# What must be finished first


def test_nothing_is_frozen_without_the_steps_before(study: Study) -> None:
    def refused(reason: str) -> None:
        assert study("freeze") == 1
        assert reason in study.screen, study.screen
        assert freeze.all_frozen(study.home) == []
        assert not (study.repository.root / freeze.FREEZE).exists()

    study.repository.status = " M src/tool.py"
    refused("not committed")
    study.repository.status, study.repository.unknown = "", "scripts/new.py"
    refused("Git does not know")
    study.repository.unknown = ""
    study.prepare(result="different")
    refused("not the same")
    study.prepare(names=["made-up-two"])
    refused("another form")
    study.prepare()
    study.compared["list_sha256"] = "0" * 64
    study.write_compared()
    refused("other files")
    study.prepare()
    (study.folders["later_results"] / "summary.json").write_text("{}")
    refused("other files")
    study.prepare()
    (study.output / naming.COMPARED).unlink()
    refused("not compared")
    study.prepare()
    study.first_error(passed=False, tested_sha256="")
    refused("did not pass")
    study.first_error(passed=True, tested_sha256="0" * 64)
    refused("tested other files")
    freeze.new_folder(study.output, "first-error")
    refused("no result")
    study.prepare()
    study.models = []
    refused("No model has passed")
    study.models = [GEMINI.model.name]
    study.good = False
    assert study("freeze") == 1 and freeze.all_frozen(study.home) == []
    study.good = True
    study.freeze_now()


# What must stay equal


def change(study: Study, what: str, monkeypatch: pytest.MonkeyPatch) -> None:
    root, world = study.repository.root, study.world
    if what in ("code", "scripts"):
        name = "src/new.py" if what == "code" else "scripts/run.py"
        (root / name).write_bytes(b"second\n")
    elif what == "protocol":
        (root / freeze.PROTOCOL).write_bytes(b"other rules\n")
    elif what == "prompt":
        monkeypatch.setattr(freeze, "SYSTEM", freeze.SYSTEM + " Be quick.")
    elif what == "case":
        path = world.cases["made-up-one"].folder / "oracle.py"
        path.write_bytes(path.read_bytes() + b"# changed\n")
    elif what == "case hashes":
        (world.root / "freeze.json").write_text('{"new": 1}')
    elif what in ("limits", "index"):
        folder = world.fixed_folder / what
        path = next(folder.iterdir())
        path.write_bytes(path.read_bytes() + b"\n")
    elif what == "model limits":
        limits = replace(GEMINI.limits, requests_per_day=1_000)
        other = replace(GEMINI, limits=limits)
        monkeypatch.setattr(
            model_test,
            "MODELS",
            [other if item == GEMINI else item for item in model_test.MODELS],
        )
    elif what == "tries":
        monkeypatch.setattr(freeze, "RUNS", 4)
    elif what == "job time":
        monkeypatch.setattr(freeze, "WALL_SECONDS", 900)
    elif what == "Docker":
        study.docker = "30.0 30.0"
    elif what == "Python":
        monkeypatch.setattr(freeze.platform, "python_version", lambda: "3.12.99")
    elif what == "package":
        real = freeze.version
        monkeypatch.setattr(
            freeze, "version", lambda name: "9" if name == "pydantic" else real(name)
        )
    elif what == "uncommitted":
        study.repository.status = " M tests/test_cli.py"
    elif what == "committed":
        study.repository.changed = "docs/decisions.md\ntests/test_cli.py\n"
    elif what == "committed protocol":
        study.repository.changed = freeze.PROTOCOL + "\n"


CHANGES = (
    "code", "scripts", "protocol", "prompt", "case", "case hashes", "limits", "index",
    "model limits", "tries", "job time", "Docker", "Python", "package", "uncommitted", "committed",
    "committed protocol",
)  # fmt: skip


@pytest.mark.parametrize("what", CHANGES)
def test_a_change_after_the_freeze_starts_nothing(
    study: Study, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    study.freeze_now()
    change(study, what, monkeypatch)
    assert study("run") == 1, study.screen
    assert study.world.started == []


@pytest.mark.parametrize("what", ["code", "prompt", "Docker"])
def test_a_change_between_two_jobs_stops_the_next_one(
    study: Study, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    study.freeze_now()

    def before(number: int) -> None:
        if number == 2:
            change(study, what, monkeypatch)

    study.world.before_job = before
    assert study("run") == 1 and "has changed since" in study.screen
    assert len(study.world.started) == 2


def test_other_texts_and_line_endings_may_change(study: Study) -> None:
    study.freeze_now()
    study.repository.changed = f"{freeze.FREEZE}\ndocs/decisions.md\n"
    for name in ("src/tool.py", freeze.PROTOCOL, freeze.FREEZE):
        path = study.repository.root / name
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert study("run") == 0, study.screen


@pytest.mark.parametrize("name", ["private.json", "freeze.json"])
def test_a_changed_freeze_is_refused(study: Study, name: str) -> None:
    frozen = study.freeze_now()
    path = frozen.folder / name
    path.write_bytes(path.read_bytes() + b"\n")
    assert study("run") == 1 and study.world.started == []


# What starts again


def finish_some(study: Study, jobs: int) -> None:
    """Run some jobs and then lose the connection before the next one."""
    goal = len(study.world.started) + jobs
    study.world.short = lambda: len(study.world.started) < goal
    assert study("run") == 1
    assert len(study.world.started) == goal
    study.world.short = lambda: True


def test_a_change_of_the_code_starts_all_jobs_again(study: Study) -> None:
    first = study.freeze_now()
    finish_some(study, 5)
    old = tree(first.folder)
    (study.repository.root / "src" / "tool.py").write_bytes(b"repaired\n")
    study.answers = {"Why?": " "}
    assert study("freeze") == 1 and "reason is missing" in study.screen
    study.answers = {"Why?": "a real error"}
    second = study.freeze_now()
    assert second.record["earlier_rounds"] == [first.id]
    assert second.record["rule_jobs_from"] == []
    assert second.private["reason"] == "a real error"
    study.world.started.clear()
    assert study("run") == 0, study.screen
    # Also the rule jobs, and nothing old was touched.
    assert len(study.world.started) == 9
    assert tree(first.folder) == old
    assert study("report") == 0
    (folder,) = (study.output / "reports").iterdir()
    text = (folder / "report.md").read_text("utf-8")
    assert f"Round {first.id}" in text and "5 jobs with a run" in text
    # The user's words can hold anything, so only the private file shows them.
    assert "a real error" not in text and "this had changed: code." in text
    assert "a real error" in (folder / "private-groups.md").read_text("utf-8")
    # The ordinary jobs of the old round are listed as well.
    old_part = text.split("## Earlier rounds, not counted")[1]
    assert (
        old_part.count("compatible, as expected") + old_part.count("| repaired |") >= 5
    )


def test_a_change_of_the_model_starts_only_the_ai_jobs_again(study: Study) -> None:
    first = study.freeze_now()
    # A 404 stops the first job that asks the AI.
    study.world.passing["made-up-one"] = "2.4"
    study.world.answers = iter([http("gemini", 404)])
    assert study("run") == 1 and "comparison stops" in study.screen
    study.answers = {"What did you decide?": "the model is gone"}
    finish_some(study, 2)
    # Nothing has changed, so only giving up the model leads to the next one.
    study.answers["Do you want to give up"] = "no"
    assert study("freeze") == 1 and len(freeze.all_frozen(study.home)) == 1
    study.answers["Do you want to give up"] = "yes"
    study.answers["Why?"] = " "
    assert study("freeze") == 1 and not (study.home / "given-up-models.json").exists()
    study.answers["Why?"] = "it is gone"
    assert study("freeze") == 0 and "Run model-test" in study.screen
    given_up = json.loads((study.home / "given-up-models.json").read_bytes())
    assert given_up == {GEMINI.model.name: "it is gone"}
    # From now on no job may use the old model.
    count = len(study.world.started)
    assert study("run") == 1 and "was given up" in study.screen
    assert len(study.world.started) == count
    before = [state for state in first.round(study.world.cases).states() if state.runs]
    rules = sum(state.job.strategy == "rule" for state in before)

    # The next model has not passed its test yet.
    assert study("freeze") == 1 and "No model has passed" in study.screen
    study.models.append(OTHER.model.name)
    second = study.freeze_now()
    assert second.model == OTHER.model.name
    assert second.order == first.order
    assert second.record["rule_jobs_from"] == [first.id]
    states = second.round(study.world.cases).states()
    assert sum(bool(state.runs) for state in states) == rules
    assert all(not state.runs for state in states if state.job.uses_ai)


def test_a_new_freeze_without_a_change_is_refused(study: Study) -> None:
    study.freeze_now()
    # Before the first job a new freeze is harmless.
    study.freeze_now()
    finish_some(study, 1)
    study.answers = {"Do you want to give up": "no"}
    assert study("freeze") == 1
    assert len(freeze.all_frozen(study.home)) == 2


# Questions before the jobs


@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        ({"Does your account page show": "no"}, "new limits"),
        ({"How many requests": "many"}, "only the number"),
        ({START: "no"}, "Nothing was started"),
    ],
)
def test_no_job_starts_without_the_answers(
    study: Study, answers: dict[str, str], reason: str
) -> None:
    study.freeze_now()
    study.answers = answers
    assert study("run") == 1 and reason in study.screen
    assert study.world.started == []


def test_the_consent_names_only_the_chosen_provider(study: Study) -> None:
    study.freeze_now()
    assert study("run") == 0
    assert "Google" in study.screen
    assert "Groq" not in study.screen and "OpenRouter" not in study.screen
    assert sum(START in text for text in study.asked) == 1


def test_a_failed_check_starts_no_job(study: Study) -> None:
    study.freeze_now()
    study.good = False
    assert study("run") == 1 and study.world.started == []
    assert study("check") == 1


def test_check_also_compares_the_freeze(study: Study) -> None:
    assert study("check") == 0 and "since the freeze" not in study.screen
    study.freeze_now()
    assert study("check") == 0 and "since the freeze: ok" in study.screen
    (study.repository.root / "src" / "tool.py").write_bytes(b"other\n")
    assert study("check") == 1


# The trial


def test_the_trial_is_apart_from_the_comparison(study: Study) -> None:
    assert study("report", "--trial") == 1 and "no trial" in study.screen
    # It needs no freeze and no commit.
    study.repository.status = " M scripts/run.py"
    assert study("run", "--trial") == 0, study.screen
    assert "never counted" in study.screen
    assert len(study.world.started) == 6
    assert freeze.all_frozen(study.home) == []
    assert not (study.home / "rounds").exists()
    assert study("report", "--trial") == 0
    (folder,) = (study.output / "trial-reports").iterdir()
    assert "Never counted" in (folder / "report.md").read_text("utf-8")
    # Its jobs are not taken over by the comparison.
    study.repository.status = ""
    study.freeze_now()
    study.world.started.clear()
    assert study("run") == 0 and len(study.world.started) == 9


def test_a_stopped_trial_goes_on_and_a_finished_one_starts_new(study: Study) -> None:
    study.world.short = lambda: len(study.world.started) < 2
    assert study("run", "--trial") == 1
    study.world.short = lambda: True
    assert study("run", "--trial") == 0 and len(study.world.started) == 6
    assert study("run", "--trial") == 0 and len(study.world.started) == 12
    assert len(list((study.home / "trial").iterdir())) == 2


@pytest.mark.parametrize("name", ["check", "freeze", "settings", "model-test"])
def test_trial_is_only_for_run_and_report(name: str) -> None:
    with pytest.raises(SystemExit):
        run_comparison.main([name, "--trial"])


def test_a_damaged_list_of_given_up_models_stops(study: Study) -> None:
    (study.home / "given-up-models.json").write_text("[1]")
    assert study("run", "--trial") == 1 and "damaged" in study.screen


def test_git_errors_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(Stop, match="Git reported"):
        freeze.git(["no-such-command"])


# Gaps that the reviews showed


def remake(study: Study, model: Any) -> freeze.Frozen:
    """Freeze again without the command, which has checks of its own."""
    cases, world = list(study.world.cases.values()), study.world
    around = freeze.Surroundings(
        lambda argv, **options: CommandResult(0, study.docker.encode()),
        study.repository,
        study.repository.root,
    )
    now = freeze.current(model, cases, world.fixed, around)
    evidence: dict[str, Any] = {"repairable_only_later": [], "slow_cases": []}
    return freeze.make(study.home, cases, now, evidence, around, lambda _: "a reason")


def test_make_itself_refuses_a_freeze_without_a_change(study: Study) -> None:
    study.freeze_now()
    finish_some(study, 1)
    with pytest.raises(Stop, match="Nothing has changed"):
        remake(study, GEMINI)


def test_after_two_changes_of_the_model_all_rule_jobs_stay(study: Study) -> None:
    first = study.freeze_now()
    finish_some(study, 1)
    second = remake(study, OTHER)
    case = study.world.cases
    job = next(state.job for state in second.round(case).states() if state.new)
    second.round(case).new_run(job, {})
    third = remake(study, model_test.MODELS[2])
    assert third.record["rule_jobs_from"] == [first.id, second.id]
    assert third.order == first.order


def test_the_model_cannot_be_given_up_after_the_last_job(study: Study) -> None:
    study.freeze_now()
    assert study("run") == 0
    study.asked.clear()
    assert study("freeze") == 1 and "are finished" in study.screen
    assert study.asked == [] and not (study.home / "given-up-models.json").exists()


def report_of(study: Study) -> tuple[str, str, str]:
    assert study("report") == 0, study.screen
    folder = max((study.output / "reports").iterdir())
    names = ("report.md", "report.json", "private-groups.md")
    return tuple((folder / name).read_text("utf-8") for name in names)  # type: ignore[return-value]


def test_the_report_says_if_something_has_changed(study: Study) -> None:
    study.freeze_now()
    assert study("run") == 0
    assert "Files and versions are the frozen ones." in report_of(study)[0]
    study.docker = "31.0 31.0"
    assert "**Not all files and versions are the frozen ones.**" in report_of(study)[0]


def test_groups_of_other_results_are_refused(study: Study) -> None:
    study.freeze_now()
    assert study("run") == 0
    path = study.folders["first_results"] / "summary.json"
    path.write_text(path.read_text().replace("[]", "[ ]"))
    assert study("report") == 1 and "groups cannot be read" in study.screen


@pytest.mark.parametrize("listed", [True, False])
def test_the_open_report_shows_nothing_of_a_case_without_a_known_repair(
    study: Study, monkeypatch: pytest.MonkeyPatch, listed: bool
) -> None:
    """A repair there tells that a place from 9 to 18 works, so it stays private."""
    frozen = ([SimpleNamespace(id="made-up-one")], {"made-up-one"})
    monkeypatch.setattr(measuring, "load_frozen", lambda path: frozen)
    study.prepare(names=["made-up-one"] if listed else [])
    study.compared["slow_cases"] = ["made-up-one"]
    study.write_compared()
    study.freeze_now()

    def lose_one() -> None:
        """Lose Docker in the first job of the hidden case, and of an open one."""
        seen: set[str] = set()

        def before(number: int) -> None:
            case = study.world.started[-1].split()[0]
            study.world.hook = once("start", 1, NO_DOCKER if case not in seen else None)
            seen.add(case)

        study.world.before_job = before

    for reason in ("a real error", "another error"):
        lose_one()
        finish_some(study, 7)
        path = study.repository.root / "src" / "tool.py"
        path.write_bytes(reason.encode())
        study.answers = {"Why?": reason}
        study.freeze_now()
    lose_one()
    assert study("run") == 0
    text, data, private = report_of(study)
    lost = "Docker or the package index was lost"
    assert private.count(f"| {lost} |") > text.count(f"| {lost} |") > 0
    # Every restart is explained, not only the last one.
    assert text.count("this had changed: code.") == 2
    for reason in ("a real error", "another error"):
        assert reason in private and reason not in text + data
    # Also for the earlier rounds. The sentence does not say which cases, or how many.
    assert "made-up-one" not in text + data
    assert text.count(report.LEFT_OUT) == 1 and report.LEFT_OUT not in private
    # Nothing else stands between the head and the first table, such as a number.
    assert f"frozen ones.\n\n{report.LEFT_OUT}\n\n## How the jobs ended" in text
    # The open numbers are smaller, and the private ones are for all jobs.
    runs = [
        [line for line in part.splitlines() if line.startswith("| Runs |")]
        for part in (text, private)
    ]
    assert len(runs[0]) == len(runs[1]) == 3
    for lines, hidden in zip(runs, ({"made-up-one"}, set[str]()), strict=True):
        own = [
            sum(
                len(state.runs)
                for state in study.last.round().states()
                if state.job.strategy == strategy and state.job.case not in hidden
            )
            for strategy in STRATEGIES
        ]
        assert lines[0] == f"| Runs | {' | '.join(map(str, own))} |"
    assert runs[0][0] != runs[1][0]
    assert "made-up-two" in text
    assert "Cases that were slow in the measuring: made-up-one." in private
    assert private.count("| made-up-one |") >= 3
    unlisted = "They are in no repair rate: " + ("none." if listed else "made-up-one.")
    assert unlisted in private
    assert ("| Repaired | 2 of 2 |" in private) == listed


# From the Codex review


def test_first_error_with_another_step_limit_is_refused(
    study: Study, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.comparison import cases

    monkeypatch.setattr(cases, "HARDER_STEP_SECONDS", 60)
    assert study("freeze") == 1 and "tested other files" in study.screen


def test_the_code_of_first_error_is_part_of_its_hash(
    study: Study, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.comparison import cases, first_error

    folder = tmp_path / "code"
    folder.mkdir()
    for module in (first_error, cases):
        copy = folder / Path(str(module.__file__)).name
        copy.write_bytes(Path(str(module.__file__)).read_bytes())
        monkeypatch.setattr(module, "__file__", str(copy))
    every = list(study.world.cases.values())
    seen = {freeze.tested_digest(every, study.world.fixed)}
    for copy in sorted(folder.iterdir()):
        copy.write_bytes(copy.read_bytes() + b"# changed\n")
        seen.add(freeze.tested_digest(every, study.world.fixed))
    assert len(seen) == 3


def test_the_frozen_cases_have_what_the_reports_need(
    study: Study, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(freeze, "first_error_passed", lambda *rest: None)
    one = study.world.cases["made-up-one"]
    image = "python@sha256:" + "e" * 64
    study.world.cases["made-up-one"] = replace(one, image=image)
    frozen = study.freeze_now()
    assert len({case.image for case in frozen.cases.values()}) == 2
    for name, case in study.world.cases.items():
        saved = frozen.cases[name]
        assert (saved.kind, saved.image, saved.target) == (
            case.kind,
            case.image,
            case.target,
        )
        assert saved.pins() == case.pins() == {name: "2.0"}


def test_a_change_of_the_case_files_reveals_no_hidden_repair(
    study: Study, monkeypatch: pytest.MonkeyPatch
) -> None:
    hidden = ([SimpleNamespace(id="made-up-one")], {"made-up-one"})
    monkeypatch.setattr(measuring, "load_frozen", lambda path: hidden)
    study.freeze_now()
    assert study("run") == 0
    # Later the public files call the case repairable, and its files are changed.
    monkeypatch.setattr(measuring, "load_frozen", lambda path: (hidden[0], set()))

    def changed() -> Any:
        raise Stop("The files of the cases are not the frozen ones")

    monkeypatch.setattr(run_comparison, "load_cases", changed)
    text, data, private = report_of(study)
    assert "**Not all files and versions are the frozen ones.**" in text
    assert "made-up-one" not in text + data
    assert "| made-up-one |" in private


def test_an_old_round_is_read_with_its_own_cases(
    study: Study, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A case got another name and another image after the first round."""
    study.freeze_now()
    finish_some(study, 9 - 1)
    first = study.last
    world = study.world
    before = [
        (state.job, state.runs[0].verdict)
        for state in first.round().states()
        if state.runs
    ]
    old = world.cases.pop("made-up-two")
    world.cases["made-up-new"] = replace(old, id="made-up-new")
    image = "python@sha256:" + "e" * 64
    world.cases["made-up-one"] = replace(world.cases["made-up-one"], image=image)
    real = world.fixed
    monkeypatch.setattr(
        run_comparison,
        "fixed_loader",
        lambda folder: lambda name: real(name.replace("new", "two")),
    )
    monkeypatch.setattr(freeze, "first_error_passed", lambda *rest: None)
    study.answers = {"Why?": "other cases"}
    second = study.freeze_now()
    assert set(second.cases) != set(first.cases)
    after = [
        (state.job, state.runs[0].verdict)
        for state in freeze.read_frozen(first.folder).round().states()
        if state.runs
    ]
    assert after == before
    fixed = run_comparison.fixed_loader(world.fixed_folder)
    text = "\n".join(report.older_rounds([first], fixed, second, private=False))
    assert text.count("| made-up-two |") >= 2 and "serious stop" not in text


def test_a_private_path_in_a_decision_stays_private(study: Study) -> None:
    study.freeze_now()
    study.world.passing["made-up-one"] = "2.4"
    study.world.answers = iter([http("gemini", 402)])
    assert study("run") == 1
    study.answers = {"What did you decide?": "see D:/my-private-notes"}
    assert study("run") == 0
    text, data, private = report_of(study)
    assert "my-private-notes" not in text + data + study.screen
    assert "my-private-notes" in private and "| written |" in text


@pytest.mark.parametrize("hidden_in", ["old", "new"])
def test_a_case_hidden_in_one_freeze_is_hidden_in_old_rounds(
    study: Study, monkeypatch: pytest.MonkeyPatch, hidden_in: str
) -> None:
    hidden = ([SimpleNamespace(id="made-up-one")], {"made-up-one"})
    nothing: tuple[list[Any], set[str]] = ([], set())
    before, after = (hidden, nothing) if hidden_in == "old" else (nothing, hidden)
    monkeypatch.setattr(measuring, "load_frozen", lambda path: before)
    study.freeze_now()
    finish_some(study, 9 - 1)
    first = study.last
    monkeypatch.setattr(measuring, "load_frozen", lambda path: after)
    monkeypatch.setattr(freeze, "first_error_passed", lambda *rest: None)
    study.answers = {"Why?": "a new class"}
    (study.repository.root / "src" / "tool.py").write_bytes(b"other\n")
    second = study.freeze_now()
    assert ("made-up-one" in first.open_cases) == (hidden_in == "new")
    assert ("made-up-one" in second.open_cases) == (hidden_in == "old")
    fixed = study.world.fixed
    text = "\n".join(report.older_rounds([first], fixed, second, private=False))
    private = "\n".join(report.older_rounds([first], fixed, second, private=True))
    assert "made-up-one" not in text and "| made-up-two |" in text
    assert "| made-up-one |" in private


def test_an_unnoticed_own_key_of_an_old_round_is_named(
    study: Study, monkeypatch: pytest.MonkeyPatch
) -> None:
    study.freeze_now()

    def press(kind: str, number: int) -> Any:
        if kind == "install" and study.world.started[-1].endswith(" ai"):
            signal.raise_signal(signal.SIGINT)
        return None

    study.world.hook = press
    assert study("run") == 1
    first = study.last
    monkeypatch.setattr(freeze, "first_error_passed", lambda *rest: None)
    study.answers = {"Why?": "a real error"}
    (study.repository.root / "src" / "tool.py").write_bytes(b"other\n")
    second = study.freeze_now()
    fixed = study.world.fixed
    text = "\n".join(report.older_rounds([first], fixed, second, private=False))
    assert "could have stayed unnoticed" in text and ", ai), run-1" in text


def test_the_two_texts_about_an_own_key_are_the_same() -> None:
    texts = []
    for name in ("docs/decisions.md", "docs/reports/comparison-protocol.md"):
        whole = (freeze.ROOT / name).read_text("utf-8")
        start = whole.index("**An own key in the output of an install.** `ai`")
        end = "also if the report names no run."
        texts.append(whole[start : whole.index(end, start)])
    assert texts[0] == texts[1] and "**Known limit:**" in texts[0]
