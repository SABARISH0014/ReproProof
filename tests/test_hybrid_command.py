"""Tests for `repair --strategy hybrid` and report version 2.

Docker, the package index, the AI services, the keys and the waiting are all fake.
"""

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from ai_wire import GROQ_KEY, Step, gemini_error
from test_ai_agent import GIVE_UP, turn
from test_ai_command import (
    CASE,
    KEY_LINE,
    ROOT,
    Index,
    Script,
    Setup,
    fix,
    listing,
    own_project,
    pip_log,
)
from test_ai_failover import http, other_model, own_key
from test_ai_openrouter import ALL_KEYS
from test_repair import IMAGE, MANIFEST, TARGET, FakeDocker, FakeIndex
from test_search_fallback import FileDocker
from typer.testing import CliRunner, Result

from reproproof import cli, job_output, job_report_v1, python_candidates
from reproproof.ai_notice import privacy_notice
from reproproof.ai_settings import GEMINI
from reproproof.contracts import JobState, RepairResult
from reproproof.environment import CommandResult
from reproproof.job_output import HybridOrigin, JobReport
from reproproof.job_report_v1 import read_report
from reproproof.jobs import JobInputError, JobRequest, JobService
from reproproof.python_index import Release
from reproproof.repair import (
    NOT_SHOWN,
    Attempt,
    check_repair_contract,
    oracle_passed_twice,
    repair_project,
)
from reproproof.search_fallback import Fallback, FallbackReason
from scripts.report_schema import validate_report_schema

PROVIDERS = ("gemini", "groq", "openrouter")
SCHEMA = ROOT / "docs/reports/v2.schema.json"
LIMITED = "limited repair, not verified"
HINT = {"gemini": [turn(listing()), turn(fix("7.1.0"))]}


@pytest.fixture(autouse=True)
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_at_terminal", lambda: True)
    # The rules offer the nearest three.
    versions = ("5.9.8", "6.0.0", "6.1.0", "7.0.0", "7.1.0")
    monkeypatch.setattr(Index, "versions", versions)


@pytest.fixture
def eight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the rules offer every version, as the shared list of Day 29 will."""
    monkeypatch.setattr(python_candidates, "MAX_CANDIDATES", 8)


def everywhere(make: Callable[[str], Step]) -> Script:
    return {name: [make(name)] for name in PROVIDERS}


def run(setup: Setup, *options: str, reply: str = "y\n") -> Result:
    return setup.run("--strategy", "hybrid", *options, reply=reply)


def label(report: JobReport) -> str:
    assert report.result is not None and report.result.candidate is not None
    return report.result.candidate.strategy


# Who made the repair


def test_a_repair_by_the_rules_asks_no_ai(tmp_path: Path) -> None:
    setup = Setup(tmp_path, HINT, passing="6.1.0")
    done = run(setup)
    assert done.exit_code == 0, done.output
    report = setup.report
    assert report.outcome == "repaired" and report.strategy == "hybrid"
    assert report.result is not None and report.result.verified
    assert label(report) == "rule" and report.repair_validation == "full"
    assert setup.docker.installs == ["5.9.7", "5.9.8", "6.1.0", "6.1.0"]
    assert not setup.world.order
    assert report.ai is not None and report.hybrid is not None
    assert (report.ai.requests, report.ai.usable_answers) == (0, 0)
    assert report.ai.chosen == () and not report.hybrid.ai_asked
    assert report.hybrid.final_candidate_place == 2
    assert report.hybrid.first_difference is None
    assert report.result.job.budget.max_provider_calls == 8
    assert "repaired, verified. " in done.stderr and LIMITED not in done.stderr
    assert "Hybrid: suggestion by the rules. The AI was not asked." in done.stderr


def test_an_ai_candidate_that_passes_the_oracle_twice_is_verified(
    tmp_path: Path,
) -> None:
    setup = Setup(tmp_path, HINT, passing="7.1.0")
    done = run(setup)
    assert done.exit_code == 0, done.output
    report = setup.report
    assert report.result is not None and report.result.verified
    assert report.repair_validation == "full" and label(report) == "agentic"
    tried = ["5.9.7", "5.9.8", "6.1.0", "6.0.0", "7.1.0", "7.1.0"]
    assert setup.docker.installs == tried
    assert len(setup.docker.oracle_runs) == 2
    assert [item.step for item in report.attempts[-2:]] == ["oracle", "oracle"]
    model = {"provider": "gemini", "model": GEMINI.model.name}
    assert report.ai is not None and report.hybrid is not None
    assert [item.model_dump() for item in report.ai.chosen] == [
        {"package": "psutil", "version": "7.1.0", **model}
    ]
    assert (report.ai.requests, report.ai.usable_answers) == (2, 2)
    (change,) = report.hybrid.final_changes
    assert (change.package, change.version) == ("psutil", "7.1.0")
    assert [item.model_dump() for item in change.origins] == [
        {"source": "ai", "rule": None, **model}
    ]
    assert report.hybrid.turned_to_ai_after == 3 == report.hybrid.rule_tries
    assert report.hybrid.first_difference == report.hybrid.final_candidate_place == 4
    line = f"suggestion by the AI (gemini {GEMINI.model.name}). The AI was asked: "
    assert f"{line}2 requests, 2 usable answers" in done.stderr
    for text in (GROQ_KEY, str(setup.key_file)):
        assert text not in setup.files + done.output


@pytest.mark.usefixtures("eight")
def test_a_suggestion_of_both_names_both(tmp_path: Path) -> None:
    script: Script = {"gemini": [turn(listing()), turn(fix("7.0.0"))]}
    setup = Setup(tmp_path, script, passing="7.0.0")
    done = run(setup)
    report = setup.report
    assert label(report) == "hybrid" and report.hybrid is not None
    (change,) = report.hybrid.final_changes
    assert [item.source for item in change.origins] == ["rule", "ai"]
    # The rules would have tested 7.1.0 first, so the AI changed the order.
    assert report.hybrid.first_difference == 4
    assert "suggestion by the rules and the AI (gemini" in done.stderr


def test_an_oracle_rejection_is_no_repair(tmp_path: Path) -> None:
    setup = Setup(tmp_path, HINT, passing="7.1.0", oracle=(CommandResult(1),))
    done = run(setup)
    report = setup.report
    assert (done.exit_code, report.outcome) == (1, "not_repaired")
    assert report.result is not None and not report.result.verified
    assert report.hybrid is not None and report.hybrid.final_candidate_place == 4
    # The older method may not try to do better.
    assert report.fallback is None and report.repair_method == "search"


# An AI that is missing, and problems that must end the job


@pytest.mark.usefixtures("eight")
@pytest.mark.parametrize(
    ("make", "requests"),
    [
        (lambda name: http(name, 401), 3),
        (lambda name: http(name, 429, "7"), 6),
        (lambda name: TimeoutError(), 6),
    ],
)
def test_the_rules_go_on_without_the_ai(
    tmp_path: Path, make: Callable[[str], Step], requests: int
) -> None:
    setup = Setup(tmp_path, everywhere(make), passing="7.1.0")
    done = run(setup)
    assert done.exit_code == 0, done.output
    report = setup.report
    assert report.result is not None and report.result.verified
    assert label(report) == "rule" and report.ai is not None
    assert (report.ai.requests, report.ai.usable_answers) == (requests, 0)
    assert report.ai.ending == "ai_unavailable"
    assert "The AI gave no further answer: gemini: " in done.stderr
    assert f"The AI was asked: {requests} requests, 0 usable answers" in done.stderr


STOPS: list[tuple[Step, str]] = [
    (gemini_error(402), "payment_required"),
    (other_model("gemini"), "model_mismatch"),
    (own_key("gemini"), "one of your own API keys was found in: AI conversation"),
]


@pytest.mark.usefixtures("eight")
@pytest.mark.parametrize(("step", "words"), STOPS)
def test_a_serious_problem_ends_the_job(tmp_path: Path, step: Step, words: str) -> None:
    """Candidates of the rules still wait, and one of them would work."""
    setup = Setup(tmp_path, {"gemini": [step]}, passing="7.1.0")
    done = run(setup)
    report = setup.report
    assert (done.exit_code, report.outcome) == (3, "unavailable")
    assert words in report.reason and report.fallback is None
    assert setup.docker.installs == ["5.9.7", "5.9.8", "6.1.0", "6.0.0"]
    # The origins are kept, also if an own key ended the search.
    assert report.hybrid is not None and len(report.hybrid.candidates) == 5
    assert GROQ_KEY[:16] not in setup.files + done.output


def test_a_cancelled_job_keeps_its_counts(tmp_path: Path) -> None:
    setup = Setup(tmp_path, HINT, passing="7.1.0")
    setup.service.use_keys(ALL_KEYS)
    job = setup.service.submit(JobRequest(setup.output, case=CASE, strategy="hybrid"))

    def stop() -> None:
        setup.service.cancel(job)

    setup.world.meanwhile = stop
    report = setup.service.run(job)
    assert report.outcome == "cancelled" and report.hybrid is None
    assert report.ai is not None and report.ai.requests == 1


# The single-pass method


class LateIndex(Index):
    """Knows no version during the search, so that nobody can suggest one."""

    ready = False

    def releases(self, package: str, *, timeout: float = 15) -> tuple[Release, ...]:
        found = super().releases(package, timeout=timeout)
        return found if self.ready else ()


def allowed_fallback(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> tuple[LateIndex, list[str]]:
    """Answer that the project itself would allow the single-pass method.

    Really, the AI is asked only after the search has found a line to edit, and
    `find_fallback` refuses then. So only this shows what the rule about the AI does.
    """
    index, asked = LateIndex(), list[str]()
    setup.service._index = index

    def find(*args: object) -> Fallback:
        asked.append("asked")
        index.ready = True
        return Fallback((FallbackReason.COMMENT,))

    monkeypatch.setattr("reproproof.repair.find_fallback", find)
    return index, asked


@pytest.mark.parametrize(
    ("script", "requests"),
    [
        (everywhere(lambda name: http(name, 503)), 6),
        (everywhere(lambda name: http(name, 401)), 3),
        (everywhere(lambda name: http(name, 429, "7")), 6),
        (everywhere(lambda name: TimeoutError()), 6),
    ],
    ids=["unavailable", "refused key", "rate limit", "timeout"],
)
def test_single_pass_may_follow_requests_without_a_usable_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: Script, requests: int
) -> None:
    setup = Setup(tmp_path, script, passing="6.0.0")
    _, asked = allowed_fallback(setup, monkeypatch)
    done = run(setup)
    assert done.exit_code == 0, done.output
    report = setup.report
    assert asked == ["asked"] and report.repair_method == "single-pass"
    assert report.result is not None and report.result.verified
    assert label(report) == "rule" and report.ai is not None
    assert (report.ai.requests, report.ai.usable_answers) == (requests, 0)
    assert "suggestion by the rules. The AI was asked" in done.stderr


@pytest.mark.parametrize(
    ("script", "answers", "requests"),
    [
        ({"gemini": [GIVE_UP]}, 1, 1),
        ({**everywhere(lambda n: http(n, 401)), "gemini": [turn(listing())]}, 5, 5),
        (
            {
                **everywhere(lambda n: http(n, 401)),
                "gemini": [turn(listing()), http("gemini", 401)],
            },
            1,
            4,
        ),
    ],
    ids=["no idea", "only questions", "missing after one answer"],
)
def test_single_pass_never_follows_a_usable_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: Script,
    answers: int,
    requests: int,
) -> None:
    setup = Setup(tmp_path, script, passing="6.0.0")
    _, asked = allowed_fallback(setup, monkeypatch)
    run(setup)
    report = setup.report
    assert not asked and report.outcome != "repaired" and report.fallback is None
    assert setup.docker.installs == ["5.9.7"] and report.ai is not None
    assert (report.ai.requests, report.ai.usable_answers) == (requests, answers)


@pytest.mark.parametrize(("step", "words"), STOPS)
def test_single_pass_never_follows_a_serious_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: Step, words: str
) -> None:
    setup = Setup(tmp_path, {"gemini": [step]}, passing="6.0.0")
    _, asked = allowed_fallback(setup, monkeypatch)
    done = run(setup)
    report = setup.report
    assert not asked and (done.exit_code, report.outcome) == (3, "unavailable")
    assert words in report.reason and setup.docker.installs == ["5.9.7"]
    assert report.ai is not None
    assert (report.ai.requests, report.ai.usable_answers) == (1, 0)


def test_really_the_project_decides_before_the_ai_is_asked(tmp_path: Path) -> None:
    """The search found a line to edit, so the older method has nothing to add."""
    setup = Setup(tmp_path, everywhere(lambda name: http(name, 401)))
    setup.service._index = LateIndex()
    assert run(setup).exit_code == 3
    report = setup.report
    assert report.outcome == "unavailable" and report.fallback is None
    assert report.ai is not None and report.ai.requests == 3


def single_pass(
    tmp_path: Path, strategy: str, docker: FileDocker
) -> tuple[JobReport, Setup]:
    """A line with a comment, which the search cannot edit."""
    setup = Setup(tmp_path, HINT)
    service = JobService(
        executor=docker, index=FakeIndex(), own_keys=ALL_KEYS, start_ai=setup.start
    )
    project = own_project(tmp_path, "sample-widget==2.0  # keep\n")
    wanted = JobRequest(
        setup.output, project, target="linux/arm64", image=IMAGE, strategy=strategy
    )
    return service.run(service.submit(wanted)), setup


@pytest.mark.parametrize("strategy", ["rule", "hybrid"])
def test_single_pass_works_the_same_after_the_rules_and_after_hybrid(
    tmp_path: Path, strategy: str
) -> None:
    docker = FileDocker("2.1")
    report, setup = single_pass(tmp_path, strategy, docker)
    validate_report_schema((setup.output / "report.json").read_bytes(), SCHEMA)
    assert report.outcome == "repaired" and report.repair_method == "single-pass"
    assert report.fallback is not None and report.fallback.reasons == ("comment",)
    assert label(report) == "rule" and docker.installs == ["2.0", "2.1", "2.1"]
    assert report.result is not None and not report.result.verified
    # Nobody attempted a request.
    assert not setup.world.order
    if strategy == "hybrid":
        assert report.ai is not None and report.ai.requests == 0
        assert report.hybrid is not None and not report.hybrid.candidates


@pytest.mark.parametrize("second", [False, True])
def test_an_own_key_stops_the_single_pass_method(tmp_path: Path, second: bool) -> None:
    docker = FileDocker("2.1")
    normal = docker.__call__

    def leaking(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        done = normal(argv, timeout=timeout, output_limit=output_limit)
        leaks = "pip" in argv and docker.installs.count("2.1") == 1 + second
        return CommandResult(0, stdout=KEY_LINE) if leaks else done

    report, setup = single_pass(tmp_path, "hybrid", leaking)  # type: ignore[arg-type]
    assert report.outcome == "unavailable" and report.archive_sha256 is None
    assert "one of your own API keys was found in: log" in report.reason
    assert {item.logs for item in report.attempts} == {NOT_SHOWN}
    assert GROQ_KEY[:16] not in setup.files and not docker.containers
    assert len(docker.installs) == 2 + second


# Limited repairs


def limited(tmp_path: Path) -> tuple[Setup, Result]:
    setup = Setup(tmp_path, HINT, passing="7.1.0")
    args = ["repair", "--project", str(own_project(tmp_path))]
    args += ["--target", "linux/arm64", "--image", IMAGE, "--strategy", "hybrid"]
    args += ["--key-file", str(setup.key_file), "--output-dir", str(setup.output)]
    return setup, CliRunner().invoke(cli.app, args, input="y\n", obj=setup.service)


def test_a_limited_repair_is_published_but_not_verified(tmp_path: Path) -> None:
    setup, done = limited(tmp_path)
    assert done.exit_code == 0, done.output
    report = setup.report
    assert report.outcome == "repaired" and report.repair_validation == "limited"
    assert report.result is not None and not report.result.verified
    assert (setup.output / "repaired-source.zip").is_file()
    assert LIMITED in done.stderr and "repaired, verified" not in done.stderr
    assert "Tested platform" in (setup.output / "RUN.txt").read_text("utf-8")


PASS = Attempt("run", JobState.SUCCESS, "oracle", 0, "")


@pytest.mark.parametrize(
    ("runs", "verified"),
    [
        ([PASS, PASS, PASS], True),
        ([PASS, replace(PASS, state=JobState.FAILURE), PASS, PASS], True),
        # The baseline is no check of the repair.
        ([PASS, PASS], False),
        ([PASS], False),
        ([], False),
        ([PASS, PASS, replace(PASS, step="test")], False),
        ([PASS, replace(PASS, step="install"), PASS], False),
        ([PASS, PASS, replace(PASS, state=JobState.UNAVAILABLE)], False),
    ],
)
def test_only_two_passed_oracle_runs_make_a_repair_verified(
    runs: list[Attempt], verified: bool
) -> None:
    assert oracle_passed_twice(runs) is verified


def _other_file(result: dict[str, Any]) -> None:
    result["job"]["allowed_edits"] = ["other.txt"]


def _contradicted(result: dict[str, Any]) -> None:
    for item in result["evidence"]:
        item["verdict"] = "contradicts"


def _no_checks(result: dict[str, Any]) -> None:
    result["validation"] = None


@pytest.mark.parametrize("change", [_other_file, _contradicted, _no_checks])
def test_a_limited_repair_must_pass_the_checks_of_the_contract(
    tmp_path: Path, change: Callable[[dict[str, Any]], None]
) -> None:
    setup, _ = limited(tmp_path)
    document = json.loads((setup.output / "report.json").read_bytes())
    change(document["result"])
    # The frozen contract accepts this, because it says that nothing was verified.
    result = RepairResult.model_validate_json(json.dumps(document["result"]))
    with pytest.raises(ValueError, match="repair"):
        check_repair_contract(result)
    with pytest.raises(ValueError, match="repair"):
        read_report(json.dumps(document))


def test_the_job_checks_a_limited_repair_before_its_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(result: RepairResult) -> RepairResult:
        raise ValueError("refused by the contract")

    monkeypatch.setattr("reproproof.repair.check_repair_contract", refuse)
    source = own_project(tmp_path, "sample-widget==2.0\n")
    with pytest.raises(ValueError, match="refused by the contract"):
        repair_project(
            source,
            TARGET,
            IMAGE,
            (MANIFEST,),
            tmp_path / "output",
            executor=FakeDocker("2.1"),
            index=FakeIndex(),
        )


def test_a_report_cannot_claim_a_full_check_without_an_oracle(tmp_path: Path) -> None:
    setup, _ = limited(tmp_path)
    document = json.loads((setup.output / "report.json").read_bytes())
    document["repair_validation"] = "full"
    document["result"]["verified"] = True
    with pytest.raises(ValueError, match="does not match its checks"):
        read_report(json.dumps(document))
    with pytest.raises(ValueError, match="published JSON Schema"):
        validate_report_schema(json.dumps(document), SCHEMA)


# The command


def test_hybrid_needs_a_key_file(tmp_path: Path) -> None:
    args = ["repair", "--case", str(CASE), "--output-dir", str(tmp_path / "o")]
    done = CliRunner().invoke(cli.app, [*args, "--strategy", "hybrid"])
    assert done.exit_code == 2 and "hybrid needs --key-file" in done.stderr
    with pytest.raises(JobInputError, match="hybrid strategy needs --key-file"):
        JobService().submit(JobRequest(tmp_path / "o", case=CASE, strategy="hybrid"))


def test_nothing_runs_without_a_yes(tmp_path: Path) -> None:
    setup = Setup(tmp_path, HINT)
    done = run(setup, reply="n\n")
    assert done.exit_code == 130 and "Nothing was run or sent" in done.stderr
    assert "If they need help, this sends data to free online AI" in done.stderr
    assert not setup.docker.calls and not setup.world.order


def test_the_notices_differ_only_in_the_first_line() -> None:
    names = ALL_KEYS.providers
    one, two = (privacy_notice(names, hybrid=value) for value in (False, True))
    assert one.splitlines()[1:] == two.splitlines()[1:] and one != two


# The two report versions


def test_the_schema_of_version_1_is_frozen() -> None:
    schema = json.loads((ROOT / "docs/reports/v1.schema.json").read_bytes())
    assert schema == job_report_v1.JobReport.model_json_schema()
    text = json.dumps(schema, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(text.encode()).hexdigest() == V1_SCHEMA


V1_SCHEMA = "a0f5ab0efc8822286dccf9fa2bb6493e67c22f2e6409751ac24502a5bee52e27"


@pytest.mark.parametrize("gate", ["g1", "g2"])
def test_the_old_evidence_is_still_read_as_version_1(gate: str) -> None:
    paths = sorted((ROOT / "docs/evidence" / gate).glob("*/report.json"))
    reports = [read_report(path.read_bytes()) for path in paths]
    assert reports and all(type(r) is job_report_v1.JobReport for r in reports)
    with pytest.raises(ValueError, match="report_version"):
        JobReport.model_validate_json(paths[0].read_bytes())
    # These repairs would be `verified` in version 2 too: an oracle passed twice.
    repaired = [r for r in reports if r.outcome == "repaired"]
    assert len(repaired) == {"g1": 1, "g2": 3}[gate]
    for report in repaired:
        assert report.validation == "supplied-oracle"
        checks = report.attempts[-2:]
        assert [(c.step, c.state.value) for c in checks] == [("oracle", "success")] * 2


@pytest.mark.parametrize("version", [None, "3", 2])
def test_an_unknown_version_is_refused(tmp_path: Path, version: object) -> None:
    setup = Setup(tmp_path, HINT, passing="6.0.0")
    run(setup)
    document = json.loads((setup.output / "report.json").read_bytes())
    assert read_report(json.dumps(document)) == setup.report
    document["report_version"] = version
    if version is None:
        del document["report_version"]
    with pytest.raises(ValueError, match="Unknown report version"):
        read_report(json.dumps(document))
    with pytest.raises(ValueError, match="published JSON Schema"):
        validate_report_schema(json.dumps(document), SCHEMA)


@pytest.mark.parametrize(
    ("strategy", "message"),
    [("rule", "Only an AI or hybrid"), ("ai", "Only a hybrid"), (None, "Only an AI")],
)
def test_a_record_belongs_to_its_strategy(
    tmp_path: Path, strategy: str | None, message: str
) -> None:
    setup = Setup(tmp_path, HINT, passing="6.0.0")
    run(setup)
    document = json.loads((setup.output / "report.json").read_bytes())
    document["strategy"] = strategy
    with pytest.raises(ValueError, match=message):
        read_report(json.dumps(document))
    with pytest.raises(ValueError, match="published JSON Schema"):
        validate_report_schema(json.dumps(document), SCHEMA)


@pytest.mark.parametrize(
    "values",
    [
        {"source": "rule"},
        {"source": "ai", "provider": "gemini"},
        {"source": "ai", "rule": "x", "provider": "gemini", "model": "m"},
        {"source": "rule", "rule": "x", "model": "m"},
    ],
)
def test_an_origin_names_exactly_one_source(values: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="either a rule or a provider"):
        HybridOrigin.model_validate(values)


def test_there_are_never_more_answers_than_requests(tmp_path: Path) -> None:
    setup = Setup(tmp_path, HINT, passing="7.1.0")
    run(setup)
    ai = setup.report.ai
    assert ai is not None
    with pytest.raises(ValueError, match="more answers than requests"):
        job_output.AiReport.model_validate(ai.model_dump() | {"usable_answers": 3})


def test_the_fake_failures_are_those_of_the_named_versions(tmp_path: Path) -> None:
    """Guards the tests above: every other version fails to install."""
    setup = Setup(tmp_path, HINT, passing="7.1.0")
    results = setup.docker.candidate_results
    assert results["7.0.0"] == CommandResult(1, stderr=pip_log("psutil", "7.0.0"))
