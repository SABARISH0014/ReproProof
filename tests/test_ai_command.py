"""Tests for `repair --strategy ai`, from the command to the report.

Docker, the package index, the AI services, the keys and the waiting are all fake.
"""

import json
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from ai_wire import GEMINI_KEY, GROQ_KEY, Step, answer, gemini_error, groq_reply
from test_ai_agent import GIVE_UP, call, turn
from test_ai_failover import World, http
from test_ai_openrouter import ALL_KEYS, OPENROUTER_KEY
from test_repair import IMAGE, MANIFEST, FakeDocker, FakeIndex
from test_search_fallback import FileDocker
from test_search_loop import pip_log
from typer.testing import CliRunner, Result

from reproproof import cli
from reproproof.ai_failover import AiJob, Mode, providers_for
from reproproof.ai_notice import RECEIVERS, privacy_notice
from reproproof.ai_provider import KeyRing
from reproproof.ai_settings import GEMINI, GROQ
from reproproof.environment import CommandResult
from reproproof.job_output import JobReport
from reproproof.jobs import JobInputError, JobRequest, JobService
from reproproof.python_index import Distribution, Release
from reproproof.repair import NOT_SHOWN
from scripts.report_schema import validate_report_schema

ROOT = Path(__file__).resolve().parents[1]
CASE = ROOT / "benchmarks/cases/py-psutil-arm64-repair/case.json"
PASSED = CommandResult(0)
Script = dict[str, list[Step]]


def listing(package: str = "psutil") -> dict[str, object]:
    return call("list_versions", package=package)


def fix(version: str, package: str = "psutil") -> dict[str, object]:
    return call("suggest_fix", package=package, version=version)


class Index(FakeIndex):
    """The same made-up versions for every package."""

    versions = ("5.9.8", "6.0.0", "6.1.0")

    def releases(self, package: str, *, timeout: float = 15) -> tuple[Release, ...]:
        self.calls.append((package, timeout))
        return tuple(
            Release(item, (Distribution(f"{package}-{item}-py3-none-any.whl"),))
            for item in self.versions
        )


@pytest.fixture(autouse=True)
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_at_terminal", lambda: True)


class Setup:
    """One command with fake services around it."""

    def __init__(
        self,
        tmp_path: Path,
        script: Script,
        *,
        passing: str | None = "6.0.0",
        baseline: CommandResult | None = None,
        oracle: Sequence[CommandResult] = (PASSED, PASSED),
        keys: Sequence[str] = ("gemini", "groq", "openrouter"),
    ) -> None:
        self.world = World(**script)
        self.index = Index()
        versions = ("5.9.7", *Index.versions)
        results: dict[str, CommandResult | OSError] = {
            item: PASSED
            if item == passing
            else CommandResult(1, stderr=pip_log("psutil", item))
            for item in versions
        }
        if baseline is not None:
            results["5.9.7"] = baseline
        self.docker = FakeDocker(candidate_results=results, oracle_results=oracle)
        self.output = tmp_path / "output"
        self.key_file = tmp_path / "keys.txt"
        lines = {
            "gemini": f"GOOGLE_API_KEY={GEMINI_KEY}",
            "groq": f"GROQ_API_KEY={GROQ_KEY}",
            "openrouter": f"OPENROUTER_API_KEY={OPENROUTER_KEY}",
        }
        self.key_file.write_text("\n".join(lines[name] for name in keys), "utf-8")
        self.seconds: list[float] = []
        self.service = JobService(
            executor=self.docker, index=self.index, start_ai=self.start
        )

    def start(
        self,
        keys: KeyRing,
        seconds: float,
        now: Callable[[], float],
        wait: Callable[[float], None],
    ) -> AiJob:
        self.seconds.append(seconds)
        return AiJob(
            providers_for(keys, sender=self.world.sender),
            self.world.breaker,
            mode=Mode.SWITCHING,
            seconds=seconds,
            now=now,
            sleep=self.world.sleep,
        )

    def run(self, *options: str, reply: str = "y\n") -> Result:
        return CliRunner().invoke(
            cli.app,
            [
                "repair",
                "--case",
                str(CASE),
                "--strategy",
                "ai",
                "--key-file",
                str(self.key_file),
                "--output-dir",
                str(self.output),
                *options,
            ],
            input=reply,
            obj=self.service,
        )

    @property
    def report(self) -> JobReport:
        raw = (self.output / "report.json").read_bytes()
        validate_report_schema(raw, ROOT / "docs/reports/v2.schema.json")
        return JobReport.model_validate_json(raw)

    @property
    def files(self) -> str:
        return "".join(
            path.read_text("utf-8", errors="replace")
            for path in self.output.iterdir()
            if path.suffix != ".zip"
        )

    @property
    def sent(self) -> str:
        return json.dumps([item.bodies for item in self.world.services.values()])


GOOD: Script = {"gemini": [turn(listing()), turn(fix("6.0.0"))]}


def test_an_ai_repair_from_the_command_to_the_report(tmp_path: Path) -> None:
    setup = Setup(tmp_path, GOOD)
    done = setup.run()
    assert done.exit_code == 0, done.output
    report = setup.report
    assert report.outcome == "repaired" and report.repair_validation == "full"
    assert report.strategy == "ai" and report.repair_method == "search"
    assert report.fallback is None and report.search is not None
    assert report.search.status == "verified"
    assert report.result is not None and report.result.candidate is not None
    assert report.result.candidate.strategy == "agentic"
    assert report.result.job.budget.max_provider_calls == 8
    assert report.result.job.budget.max_tokens == 30_000
    assert setup.docker.installs == ["5.9.7", "6.0.0", "6.0.0"]
    # Who made the chosen suggestion, what it cost, and whether a switch happened.
    assert report.ai is not None
    assert [item.model_dump() for item in report.ai.chosen] == [
        {
            "package": "psutil",
            "version": "6.0.0",
            "provider": "gemini",
            "model": GEMINI.model.name,
        }
    ]
    assert report.ai.requests == 2 and 0 < report.ai.tokens < 30_000
    assert not report.ai.switched and report.ai.ending is None
    line = f"suggestion by gemini {GEMINI.model.name}, 2 requests, "
    assert line in done.stderr and "no switch" in done.stderr
    # Neither the log, the oracle nor a key was sent.
    for text in ("satisfies the requirement", "oracle", GEMINI_KEY, GROQ_KEY):
        assert text not in setup.sent
    for text in (GEMINI_KEY, GROQ_KEY, OPENROUTER_KEY, str(setup.key_file)):
        assert text not in setup.files + done.output


def test_the_switch_and_the_second_model_are_reported(tmp_path: Path) -> None:
    suggestion: dict[str, object] = {
        "tool_calls": [
            {
                "id": "fc_9",
                "type": "function",
                "function": {
                    "name": "suggest_fix",
                    "arguments": '{"package":"psutil","version":"6.0.0"}',
                },
            }
        ]
    }
    setup = Setup(
        tmp_path,
        {
            "gemini": [turn(listing()), http("gemini", 401)],
            "groq": [answer(200, groq_reply(suggestion, "tool_calls"))],
        },
    )
    done = setup.run()
    assert done.exit_code == 0, done.output
    found = setup.report.ai
    assert found is not None and found.switched
    assert found.tried_providers == ("gemini", "groq") and found.requests == 3
    (chosen,) = found.chosen
    assert (chosen.provider, chosen.model) == ("groq", GROQ.model.name)
    assert "3 requests" in done.stderr and "switched" in done.stderr


# The notice


@pytest.mark.parametrize("reply", ["n\n", "\n", "", "yess\n"])
def test_nothing_happens_without_a_yes(tmp_path: Path, reply: str) -> None:
    setup = Setup(tmp_path, GOOD)
    done = setup.run(reply=reply)
    assert done.exit_code == 130
    assert "Nothing was run or sent" in done.stderr
    assert not setup.docker.calls and not setup.index.calls
    assert not setup.world.order and not setup.output.exists()


def test_a_script_cannot_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The input of the runner is no terminal, like a pipe."""
    monkeypatch.undo()
    setup = Setup(tmp_path, GOOD)
    done = setup.run(reply="y\n")
    assert done.exit_code == 130 and "Nobody can answer here" in done.stderr
    assert not setup.docker.calls and not setup.world.order


def test_the_notice_names_only_providers_with_a_key(tmp_path: Path) -> None:
    setup = Setup(tmp_path, GOOD, keys=("gemini", "groq"))
    shown = setup.run(reply="n\n").stderr
    assert "Google (Gemini)" in shown and "Groq:" in shown
    assert "OpenRouter" not in shown and "NVIDIA" not in shown
    everything = privacy_notice(ALL_KEYS.providers)
    assert all(text in everything for text in RECEIVERS.values())
    # Names that only the log holds are not sent, so the notice does not mention them.
    assert "PyPI" not in everything and "index" not in everything


@pytest.mark.parametrize("names", [(), ("gemini", "unknown")])
def test_a_notice_needs_known_providers(names: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="known AI providers"):
        privacy_notice(names)


def test_json_output_stays_clean(tmp_path: Path) -> None:
    done = Setup(tmp_path, GOOD).run("--json")
    assert done.stdout.startswith("{")
    assert json.loads(done.stdout)["strategy"] == "ai"


# What is refused


def test_a_bad_key_file_stops_before_everything(tmp_path: Path) -> None:
    setup = Setup(tmp_path, GOOD)
    setup.key_file.write_text(f"GROQ_API_KEY={GROQ_KEY}", "utf-8")
    done = setup.run()
    assert done.exit_code == 2 and "GOOGLE_API_KEY is missing" in done.stderr
    assert GROQ_KEY not in done.output and str(setup.key_file) not in done.output
    assert not setup.docker.calls and not setup.output.exists()


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--strategy", "ai"], "needs --key-file"),
        (["--key-file", "keys.txt"], "only for --strategy ai"),
    ],
)
def test_the_key_file_and_the_strategy_belong_together(
    tmp_path: Path, options: list[str], message: str
) -> None:
    done = CliRunner().invoke(
        cli.app,
        ["repair", "--case", str(CASE), "--output-dir", str(tmp_path / "o"), *options],
    )
    assert done.exit_code == 2 and message in done.stderr


def own_project(tmp_path: Path, manifest: str = "psutil==5.9.7\n") -> Path:
    project = tmp_path / "project"
    project.mkdir()
    (project / MANIFEST).write_text(manifest, "utf-8")
    return project


def request(setup: Setup, project: Path) -> JobRequest:
    return JobRequest(
        setup.output, project, target="linux/arm64", image=IMAGE, strategy="ai"
    )


def run_project(setup: Setup, project: Path, key_file: Path, reply: str) -> Result:
    args = ["repair", "--project", str(project), "--target", "linux/arm64"]
    args += ["--image", IMAGE, "--strategy", "ai", "--key-file", str(key_file)]
    args += ["--output-dir", str(setup.output)]
    return CliRunner().invoke(cli.app, args, input=reply, obj=setup.service)


@pytest.mark.parametrize("reply", ["y\n", "n\n"])
def test_an_own_project_needs_the_same_yes(tmp_path: Path, reply: str) -> None:
    setup = Setup(tmp_path, GOOD)
    done = run_project(setup, own_project(tmp_path), setup.key_file, reply)
    assert "This sends data to free online AI services" in done.stderr
    if reply == "n\n":
        assert done.exit_code == 130 and not setup.docker.calls
        assert not setup.world.order
        return
    assert done.exit_code == 0, done.output
    # Without an oracle this is not a fully checked repair.
    assert setup.report.repair_validation == "limited"


def test_a_key_file_inside_the_project_is_refused(tmp_path: Path) -> None:
    setup = Setup(tmp_path, GOOD)
    project = own_project(tmp_path)
    inside = project / "keys.txt"
    inside.write_bytes(setup.key_file.read_bytes())
    done = run_project(setup, project, inside, "y\n")
    assert done.exit_code == 2 and GROQ_KEY not in done.output
    assert "The key file is inside the project" in done.stderr
    assert not setup.docker.calls and not setup.world.order


def test_the_service_refuses_an_ai_search_without_keys(tmp_path: Path) -> None:
    setup = Setup(tmp_path, GOOD)
    with pytest.raises(JobInputError, match="--key-file"):
        setup.service.submit(JobRequest(setup.output, case=CASE, strategy="ai"))


# A failed or unavailable AI never becomes a rule-based repair


@pytest.mark.parametrize(
    ("script", "outcome", "code", "words"),
    [
        ([gemini_error(402)], "unavailable", 3, "The AI was not available"),
        ([GIVE_UP], "not_repaired", 1, "no_repair"),
        ([turn(listing())], "not_repaired", 1, "The AI used all its questions"),
    ],
)
def test_the_reason_is_clear_and_no_rule_takes_over(
    tmp_path: Path, script: list[Step], outcome: str, code: int, words: str
) -> None:
    setup = Setup(tmp_path, {"gemini": script})
    done = setup.run()
    report = setup.report
    assert (done.exit_code, report.outcome) == (code, outcome)
    assert words in report.reason
    assert setup.docker.installs == ["5.9.7"]
    assert report.ai is not None and report.ai.chosen == ()
    assert report.fallback is None and report.repair_method == "search"


def test_no_provider_at_all_is_unavailable(tmp_path: Path) -> None:
    refused: Script = {
        name: [http(name, 401)] for name in ("gemini", "groq", "openrouter")
    }
    setup = Setup(tmp_path, refused)
    assert setup.run().exit_code == 3
    report = setup.report
    assert report.ai is not None and report.ai.ending == "ai_unavailable"
    assert report.ai.requests == 3 and setup.docker.installs == ["5.9.7"]


def test_the_older_rule_method_never_follows_an_ai_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The search cannot edit this line, and the older method could."""
    project = own_project(tmp_path, "sample-widget==2.0  # keep\n")
    outcomes = []
    for strategy in ("rule", "ai"):
        setup = Setup(tmp_path, GOOD)
        setup.service.use_keys(ALL_KEYS)
        docker = FileDocker("2.1")
        docker_index = FakeIndex()
        service = JobService(
            executor=docker,
            index=docker_index,
            own_keys=ALL_KEYS,
            start_ai=setup.start,
        )
        report = service.run(
            service.submit(
                JobRequest(
                    tmp_path / strategy,
                    project,
                    target="linux/arm64",
                    image=IMAGE,
                    strategy=strategy,
                )
            )
        )
        outcomes.append((report.outcome, report.repair_method, report.strategy))
        if strategy == "ai":
            assert "The AI was not asked" in report.reason
            assert not setup.world.order and not docker_index.calls
            assert report.ai is not None and report.ai.requests == 0
    # The first row shows that the older method would have repaired this project.
    assert outcomes == [
        ("repaired", "single-pass", "rule"),
        ("not_repaired", "search", "ai"),
    ]


def test_a_rule_repair_is_still_marked_as_one(tmp_path: Path) -> None:
    setup = Setup(tmp_path, GOOD, passing="5.9.8")
    report = setup.service.run(
        setup.service.submit(JobRequest(setup.output, case=CASE))
    )
    assert report.outcome == "repaired" and report.strategy == "rule"
    assert report.ai is None and report.result is not None
    assert report.result.candidate is not None
    assert report.result.candidate.strategy == "rule"
    assert report.result.job.budget.max_provider_calls == 0
    assert not setup.world.order


# Keys, time and stopping


def test_an_own_key_in_the_part_that_is_cut_stops_the_job(tmp_path: Path) -> None:
    """The second cut keeps the end of both outputs, so this key is not in it."""
    log = pip_log("psutil", "5.9.7")
    noise = b"x" * 200 + b"\n"
    long = GEMINI_KEY.encode() + b"\n" + noise * 1_300
    setup = Setup(tmp_path, GOOD, baseline=CommandResult(1, long, noise * 1_000 + log))
    done = setup.run()
    assert done.exit_code == 3
    report = setup.report
    assert "one of your own API keys was found in: log" in report.reason
    assert not setup.world.order and setup.docker.installs == ["5.9.7"]
    assert [item.logs for item in report.attempts] == [NOT_SHOWN]
    assert GEMINI_KEY not in setup.files + done.output
    assert GEMINI_KEY[:16] not in setup.files
    # The key was found before the AI started.
    assert report.ai is None and not setup.seconds


def test_an_own_key_in_a_later_log_stops_the_job(tmp_path: Path) -> None:
    setup = Setup(tmp_path, {"gemini": [turn(listing()), turn(fix("5.9.8"))]})
    leaked = pip_log("psutil", "5.9.8") + b"\n" + GROQ_KEY.encode()
    setup.docker.candidate_results["5.9.8"] = CommandResult(1, stderr=leaked)
    assert setup.run().exit_code == 3
    assert len(setup.world.order) == 2
    assert setup.docker.installs == ["5.9.7", "5.9.8"]
    assert GROQ_KEY[:16] not in setup.files
    report = setup.report
    assert report.ai is not None and report.ai.requests == 2
    assert report.ai.details["own_key_found_in"] == "log"


KEY_LINE = b"debug " + GROQ_KEY.encode() + b"\n"
OUTCOMES = {
    "passed": CommandResult(0, stdout=KEY_LINE),
    "passed, in the errors": CommandResult(0, stderr=KEY_LINE),
    "failed": CommandResult(1, KEY_LINE, pip_log("psutil", "6.0.0")),
    "timeout": CommandResult(None, KEY_LINE, interruption="timeout"),
    "docker": CommandResult(125, stderr=KEY_LINE),
    "killed": CommandResult(137, stdout=KEY_LINE),
}


@pytest.mark.parametrize("candidate", [False, True])
@pytest.mark.parametrize("outcome", OUTCOMES)
def test_an_own_key_in_any_install_stops_the_job(
    tmp_path: Path, outcome: str, candidate: bool
) -> None:
    result = OUTCOMES[outcome]
    setup = Setup(tmp_path, GOOD, baseline=None if candidate else result)
    if candidate:
        setup.docker.candidate_results["6.0.0"] = result
    done = setup.run()
    report = setup.report
    assert (done.exit_code, report.outcome) == (3, "unavailable")
    assert "one of your own API keys was found in: log" in report.reason
    # No test, no oracle, no second check and no further request.
    installs = ["5.9.7", "6.0.0"] if candidate else ["5.9.7"]
    assert setup.docker.installs == installs
    assert not setup.docker.oracle_runs and not setup.docker.containers
    assert len(setup.world.order) == (2 if candidate else 0)
    assert [item.logs for item in report.attempts] == [NOT_SHOWN] * len(installs)
    assert not list(setup.output.glob("*.zip"))
    assert GROQ_KEY[:16] not in setup.files + done.output


def test_an_own_key_in_the_second_check_is_no_repair(tmp_path: Path) -> None:
    setup = Setup(tmp_path, GOOD)

    def leaking(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        done = setup.docker(argv, timeout=timeout, output_limit=output_limit)
        second = setup.docker.installs.count("6.0.0") == 2 and "pip" in argv
        return CommandResult(0, stdout=KEY_LINE) if second else done

    setup.service._executor = leaking
    assert setup.run().exit_code == 3
    report = setup.report
    assert report.outcome == "unavailable" and report.archive_sha256 is None
    assert report.result is not None and not report.result.verified
    assert len(setup.docker.oracle_runs) == 1


def test_a_late_install_is_searched_too(tmp_path: Path) -> None:
    """The time ends during the install, so its result does not count any more."""
    clock = [0.0]
    leak = CommandResult(1, KEY_LINE, pip_log("psutil", "5.9.7"))
    setup = Setup(tmp_path, GOOD, baseline=leak)

    def slow(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] == "exec":
            clock[0] += 400
        return setup.docker(argv, timeout=timeout, output_limit=output_limit)

    service = JobService(
        executor=slow,
        index=setup.index,
        own_keys=ALL_KEYS,
        clock=lambda: clock[0],
        start_ai=setup.start,
    )
    wanted = JobRequest(setup.output, case=CASE, strategy="ai", total_timeout=300)
    report = service.run(service.submit(wanted))
    assert "one of your own API keys was found in: log" in report.reason
    assert not setup.world.order


def test_the_rule_search_does_not_stop_for_a_key_in_an_install(tmp_path: Path) -> None:
    """Nothing is sent there. The report hides the key, as before."""
    setup = Setup(tmp_path, GOOD, passing="5.9.8")
    setup.service.use_keys(ALL_KEYS)
    setup.docker.candidate_results["5.9.8"] = CommandResult(0, stdout=KEY_LINE)
    report = setup.service.run(
        setup.service.submit(JobRequest(setup.output, case=CASE))
    )
    assert report.outcome == "repaired" and GROQ_KEY[:16] not in setup.files


def test_the_ai_gets_only_the_time_that_is_left(tmp_path: Path) -> None:
    clock = [0.0]
    setup = Setup(tmp_path, GOOD)

    def slow(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] == "exec":
            clock[0] += 40
        return setup.docker(argv, timeout=timeout, output_limit=output_limit)

    service = JobService(
        executor=slow,
        index=setup.index,
        own_keys=ALL_KEYS,
        clock=lambda: clock[0],
        start_ai=setup.start,
    )
    service.run(
        service.submit(
            JobRequest(setup.output, case=CASE, strategy="ai", total_timeout=300)
        )
    )
    assert setup.seconds == [260]


def test_stopping_the_job_sends_no_further_request(tmp_path: Path) -> None:
    setup = Setup(tmp_path, GOOD)
    setup.service.use_keys(ALL_KEYS)
    job = setup.service.submit(JobRequest(setup.output, case=CASE, strategy="ai"))

    def stop() -> None:
        setup.service.cancel(job)

    setup.world.meanwhile = stop
    report = setup.service.run(job)
    assert report.outcome == "cancelled"
    assert setup.world.order == ["gemini"] and setup.docker.installs == ["5.9.7"]
    # The request that was already sent is still counted.
    assert report.ai is not None and report.ai.requests == 1


def test_a_failed_version_leads_to_another_question(tmp_path: Path) -> None:
    setup = Setup(
        tmp_path,
        {
            "gemini": [
                turn(listing()),
                turn(fix("5.9.8")),
                turn(listing()),
                turn(fix("6.0.0")),
            ]
        },
    )
    assert setup.run().exit_code == 0
    assert setup.docker.installs == ["5.9.7", "5.9.8", "6.0.0", "6.0.0"]
    assert '\\"failed_attempts\\"' in json.dumps(setup.world.services["gemini"].bodies)


def test_an_oracle_rejection_ends_an_ai_search(tmp_path: Path) -> None:
    setup = Setup(tmp_path, GOOD, oracle=(CommandResult(1),))
    assert setup.run().exit_code == 1
    assert setup.report.outcome == "not_repaired"
    assert len(setup.world.order) == 2


def test_the_real_start_uses_every_key_and_can_switch() -> None:
    """The other tests replace this start. Nothing is sent here."""
    job = JobService()._online_ai(ALL_KEYS, 60, lambda: 0.0, lambda seconds: None)
    record = job.record()
    assert record["mode"] == "switching"
    assert record["allowed_providers"] == ["gemini", "groq", "openrouter"]
    assert job.usage.requests == 0
