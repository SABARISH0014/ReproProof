"""Tests for the live run of gate G3. Docker, index, AI services and waits are fake.

The last part checks the saved records, and that the product cannot simulate a failure.
"""

import ast
import inspect
import io
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from ai_wire import GROQ_KEY, Step, answer, groq_error, groq_reply
from test_ai_agent import GIVE_UP, call, turn
from test_ai_command import Setup, fix, listing
from test_ai_openrouter import ALL_KEYS, OPENROUTER_KEY
from typer.main import get_command

from reproproof import ai_failover, ai_http, cli
from reproproof.ai_failover import ORDER, AiJob, providers_for
from reproproof.ai_tools import AiTools, ToolError
from reproproof.jobs import JobService
from scripts import run_g3_live as script
from scripts.run_ai_live import RECORDS

ROOT = Path(__file__).resolve().parents[1]
YES = ["yes", "yes", "yes", "run"]


def groq(*calls: tuple[str, dict[str, str]]) -> Step:
    return answer(
        200,
        groq_reply(
            {
                "tool_calls": [
                    {
                        "id": f"private-{name}-{number}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                    for number, (name, arguments) in enumerate(calls)
                ]
            },
            "tool_calls",
        ),
    )


LIST = ("list_versions", {"package": "psutil"})
FIX = ("suggest_fix", {"package": "psutil", "version": "6.0.0"})
GEMINI_WORK = [turn(call("list_dependencies")), turn(listing())]


@pytest.fixture(autouse=True)
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_at_terminal", lambda: True)
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))


class Run:
    def __init__(
        self,
        folder: Path,
        gemini: list[Step] = GEMINI_WORK,
        groq_steps: tuple[Step, ...] = (groq(FIX),),
        answers: list[str] = YES,
        **options: Any,
    ) -> None:
        self.setup = Setup(
            folder, {"gemini": gemini, "groq": list(groq_steps)}, **options
        )
        self.records = folder / "records"
        self.answers: Iterator[str] = iter(answers)
        self.said: list[str] = []

    def ask(self, text: str) -> str:
        self.said.append(text)
        return next(self.answers, "")

    def start(self) -> int:
        return script.main(
            [
                *("--key-file", str(self.setup.key_file)),
                *("--output-dir", str(self.setup.output)),
                *("--records", str(self.records)),
            ],
            ask=self.ask,
            say=self.said.append,
            sender=self.setup.world.sender,
            index=self.setup.index,
            executor=self.setup.docker,
            wait=self.setup.world.sleep,
        )

    @property
    def order(self) -> list[str]:
        """The providers that got a real request."""
        return self.setup.world.order

    def record(self) -> dict[str, Any]:
        (path,) = self.records.iterdir()
        assert path.name.startswith("g3-")
        text = path.read_text("utf-8")
        for hidden in ("private-", "with_wheel", "failed_attempts", "keys.txt"):
            assert hidden not in text
        for part in (text, "\n".join(self.said)):
            assert not ALL_KEYS.found_in(part)
        value: dict[str, Any] = json.loads(text)
        return value


def failed_checks(record: dict[str, Any]) -> list[str]:
    assert record["checks"] == script.judge(record)
    return [name for name, good in record["checks"].items() if not good]


def test_a_simulated_rate_limit_in_a_real_repair(tmp_path: Path) -> None:
    run = Run(tmp_path)
    assert run.start() == 0, "\n".join(run.said)
    # Two real requests to Gemini, and none after the simulated failures.
    assert run.order == ["gemini", "gemini", "groq"]
    assert run.setup.world.slept == [2.0]
    record = run.record()
    assert record["result"] == "passed" and record["uses_up_an_attempt"]
    assert failed_checks(record) == []
    assert [
        (item["provider"], item["sent"], item["outcome"], item["action"])
        for item in record["requests"]
    ] == [
        ("gemini", "real", "accepted", "answered"),
        ("gemini", "real", "accepted", "answered"),
        ("gemini", "simulated", "rate_limited", "retry"),
        ("gemini", "simulated", "rate_limited", "switch"),
        ("groq", "real", "accepted", "answered"),
    ]
    assert record["first_groq_request_holds"] == [
        {"tool": "list_dependencies", "included": "yes"},
        {"tool": "list_versions", "included": "yes"},
    ]
    assert record["repeated_calls"] == 0
    assert record["repeats_of_refused_calls"] == []
    assert record["index_requests"] == [{"package": "psutil", "ai_requests_before": 0}]
    assert record["accounts_checked"] == ["gemini", "groq", "openrouter"]
    # The product's own report shows the switch, but not that it was simulated.
    report = run.setup.report
    assert report.ai is not None and report.ai.switched
    assert report.ai.chosen[0].provider == "groq"
    assert report.ai.requests == record["report"]["ai_requests"] == 5
    assert report.tool_sha256 == record["tool_sha256"]
    assert run.setup.docker.installs == ["5.9.7", "6.0.0", "6.0.0"]
    shown = "\n".join(run.said)
    assert shown.count("SIMULATED, rate_limited") == 2


def test_a_repeated_call_passes_with_the_saved_answer(tmp_path: Path) -> None:
    run = Run(tmp_path, groq_steps=(groq(LIST), groq(FIX)))
    assert run.start() == 0
    record = run.record()
    assert record["repeated_calls"] == 1
    assert record["repeats"] == [{"tool": "list_versions", "same_answer": "yes"}]
    assert len(record["index_requests"]) == 1
    assert "Repeated tool calls: 1" in run.said


def test_a_repeated_call_whose_answer_nobody_saw_does_not_pass(tmp_path: Path) -> None:
    run = Run(tmp_path, groq_steps=(groq(LIST, FIX),))
    assert run.start() == 1
    record = run.record()
    assert record["repeats"] == [{"tool": "list_versions", "same_answer": "not_seen"}]
    assert failed_checks(record) == ["repeats_used_the_saved_answer"]


@pytest.mark.parametrize("broken", [False, True])
def test_a_repeated_call_with_another_answer_does_not_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: bool
) -> None:
    real, seen = AiTools._list_versions, []

    def changed(self: AiTools, package: str) -> str:
        seen.append(package)
        if broken and len(seen) > 1:
            raise ToolError("made up")
        return real(self, package) + " " * (len(seen) - 1)

    monkeypatch.setattr(AiTools, "_list_versions", changed)
    run = Run(tmp_path, groq_steps=(groq(LIST), groq(FIX)))
    assert run.start() == 1
    record = run.record()
    assert record["repeats"] == [{"tool": "list_versions", "same_answer": "no"}]
    assert failed_checks(record) == ["repeats_used_the_saved_answer"]


def test_a_repeat_of_a_refused_call_is_counted_separately(tmp_path: Path) -> None:
    # Gemini suggests a version that is not in the list, so that is refused.
    far = ("suggest_fix", {"package": "psutil", "version": "9.9.9"})
    run = Run(tmp_path, [turn(listing(), fix("9.9.9"))], (groq(far, FIX),))
    assert run.start() == 0
    assert run.order == ["gemini", "groq"]
    record = run.record()
    # No work was finished for the refused call, and Groq's suggestion is new work.
    assert record["repeated_calls"] == 0 and record["repeats"] == []
    assert record["repeats_of_refused_calls"] == ["suggest_fix"]
    assert "Repeats of refused calls: 1" in run.said


@pytest.mark.parametrize("change", ["other", "added", "missing"])
def test_only_the_confirmed_keys_are_used(tmp_path: Path, change: str) -> None:
    keys = ["gemini", "groq"] if change == "added" else ["gemini", "groq", "openrouter"]
    run = Run(tmp_path, keys=keys, answers=["yes"] * len(keys) + ["run"])
    path = run.setup.key_file
    other = GROQ_KEY[:-6] + "Other6"
    before = path.read_text("utf-8")
    after = {
        "other": before.replace(GROQ_KEY, other),
        "added": f"{before}\nOPENROUTER_API_KEY={OPENROUTER_KEY}",
        "missing": "\n".join(before.splitlines()[:2]),
    }[change]
    assert after != before
    ask = run.ask

    def answer_and_change(text: str) -> str:
        given = ask(text)
        if given == "run":
            path.write_text(after, "utf-8")
        return given

    run.ask = answer_and_change  # type: ignore[method-assign]
    assert run.start() == 2
    assert run.order == [] and not run.records.exists()
    shown = "\n".join(run.said)
    assert GROQ_KEY not in shown and other not in shown


def test_only_the_first_request_to_groq_is_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, bodies = script._included, []

    def note(saved: Any, body: Any) -> list[dict[str, str]]:
        bodies.append(body)
        return real(saved, body)

    monkeypatch.setattr(script, "_included", note)
    run = Run(tmp_path, groq_steps=(groq(LIST), groq(FIX)))
    assert run.start() == 0
    assert bodies == run.setup.world.services["groq"].bodies[:1]


def test_a_product_that_asks_the_index_again_does_not_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reproproof.python_index import JobIndex

    def forget(self: JobIndex, package: str, time_left: Any) -> Any:
        return self._index.releases(package, timeout=time_left())

    monkeypatch.setattr(JobIndex, "ask", forget)
    run = Run(tmp_path)
    assert run.start() == 1
    assert "index_asked_once_for_each_package" in failed_checks(run.record())


def test_a_switch_that_loses_the_finished_work_does_not_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = script._included

    def without_results(saved: Any, body: Any) -> list[dict[str, str]]:
        body["messages"] = [m for m in body["messages"] if m["role"] != "tool"]
        return real(saved, body)

    monkeypatch.setattr(script, "_included", without_results)
    run = Run(tmp_path)
    assert run.start() == 1
    record = run.record()
    assert {item["included"] for item in record["first_groq_request_holds"]} == {"no"}
    assert failed_checks(record) == ["groq_got_the_finished_work"]


@pytest.mark.parametrize(
    ("gemini", "groq_steps", "order", "who"),
    [
        # Before the simulated failure: Gemini twice, then Groq does everything.
        (
            [groq_error(503)],
            (groq(LIST), groq(FIX)),
            ["gemini", "gemini", "groq", "groq"],
            "gemini, gemini",
        ),
        # After it.
        (
            GEMINI_WORK,
            (TimeoutError(), groq(FIX)),
            ["gemini", "gemini", "groq", "groq"],
            "groq",
        ),
        # A broken reply with HTTP 200, and then a good one.
        (
            GEMINI_WORK,
            (groq(("suggest_fix", {})), groq(FIX)),
            ["gemini", "gemini", "groq", "groq"],
            "groq",
        ),
    ],
)
def test_a_real_failure_is_kept_but_uses_up_no_attempt(
    tmp_path: Path,
    gemini: list[Step],
    groq_steps: tuple[Step, ...],
    order: list[str],
    who: str,
) -> None:
    run = Run(tmp_path, gemini, groq_steps)
    # The repair itself can still work, but the run does not count.
    assert run.start() == 1
    assert run.order == order
    record = run.record()
    assert record["report"]["outcome"] == "repaired"
    assert record["result"] == "real_failure"
    assert record["uses_up_an_attempt"] is False
    assert f"Real failure of: {who}." in run.said


def test_a_reply_from_another_model_is_a_real_failure(tmp_path: Path) -> None:
    other = answer(200, groq_reply({"content": "a private-reply"}, model="other"))
    run = Run(tmp_path, groq_steps=(other,))
    assert run.start() == 1
    record = run.record()
    assert record["result"] == "real_failure" and not record["uses_up_an_attempt"]
    assert record["requests"][-1]["http_status"] == 200


def test_a_run_that_the_user_stops_uses_up_an_attempt(tmp_path: Path) -> None:
    run = Run(tmp_path, groq_steps=(KeyboardInterrupt(),))
    assert run.start() == 1
    record = run.record()
    assert record["result"] == "not_passed" and record["uses_up_an_attempt"]
    assert record["requests"][-1]["ended"] == "interrupted"


def test_an_attempt_without_a_repair_is_used_up(tmp_path: Path) -> None:
    run = Run(tmp_path, [GIVE_UP])
    assert run.start() == 1
    record = run.record()
    assert record["result"] == "not_passed" and record["uses_up_an_attempt"]
    assert run.order == ["gemini"]
    # Gemini never listed the versions, so nothing was simulated.
    assert "rate_limit_simulated_twice" in failed_checks(record)


def test_a_payment_demand_does_not_pass(tmp_path: Path) -> None:
    run = Run(tmp_path, groq_steps=(groq_error(402),))
    assert run.start() == 1
    record = run.record()
    assert "no_payment_demand" in failed_checks(record)
    assert run.order == ["gemini", "gemini", "groq"]


@pytest.mark.parametrize("position", range(4))
def test_nothing_is_sent_without_every_yes(tmp_path: Path, position: int) -> None:
    answers = list(YES)
    answers[position] = "no"
    run = Run(tmp_path, answers=answers)
    assert run.start() == 2
    assert run.order == [] and run.setup.docker.installs == []
    assert not run.records.exists()


def test_the_notice_of_the_command_still_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("n\n"))
    run = Run(tmp_path)
    assert run.start() == 2
    assert run.order == [] and not run.records.exists()


@pytest.mark.parametrize("keys", [["gemini"], ["groq", "openrouter"]])
def test_both_providers_need_a_key(tmp_path: Path, keys: list[str]) -> None:
    run = Run(tmp_path, keys=keys)
    assert run.start() == 2
    assert run.order == [] and not run.records.exists()


def test_a_folder_with_a_key_is_refused(tmp_path: Path) -> None:
    run = Run(tmp_path)
    run.records = tmp_path / GROQ_KEY
    assert run.start() == 2
    assert run.order == [] and GROQ_KEY not in "\n".join(run.said)


def test_a_crash_leaves_an_unfinished_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(*_: object) -> object:
        raise RuntimeError

    monkeypatch.setattr(script, "facts", crash)
    run = Run(tmp_path)
    with pytest.raises(RuntimeError):
        run.start()
    assert run.record()["result"] == "unfinished"


GOOD: dict[str, Any] = {}


@pytest.fixture
def good(tmp_path: Path) -> dict[str, Any]:
    if not GOOD:
        run = Run(tmp_path)
        assert run.start() == 0
        GOOD.update(run.record())
    copy: dict[str, Any] = json.loads(json.dumps(GOOD))
    return copy


@pytest.mark.parametrize(
    ("path", "value", "check"),
    [
        (("report", "repair_validation"), "limited", "repaired_with_full_validation"),
        (("report", "outcome"), "not_repaired", "repaired_with_full_validation"),
        (("report", "ai_chosen", 0, "provider"), "gemini", "groq_finished_the_job"),
        (("report", "ai_switched"), False, "groq_finished_the_job"),
        (("report", "ai_tried_providers"), ["gemini"], "groq_finished_the_job"),
        (("requests", 4, "provider"), "openrouter", "groq_finished_the_job"),
        (("report", "search_status"), "no_repair", "repaired_with_full_validation"),
        (("report", "strategy"), "rule", "repaired_with_full_validation"),
        (
            ("first_groq_request_holds", 0, "included"),
            "no",
            "groq_got_the_finished_work",
        ),
        (
            ("first_groq_request_holds", 1, "tool"),
            "list_dependencies",
            "groq_got_the_finished_work",
        ),
        (("report", "runs", 1, "label"), "baseline", "one_baseline"),
        (("requests", 2, "sent"), "real", "rate_limit_simulated_twice"),
        (("requests", 4, "sent"), "simulated", "groq_finished_the_job"),
        (("requests", 1, "tools_called"), [], "ai_used_the_tools"),
        (("repeated_calls",), 1, "repeats_used_the_saved_answer"),
        (("accounts_checked",), ["gemini"], "accounts_checked_before"),
        (("report",), None, "repaired_with_full_validation"),
    ],
)
def test_the_judge_sees_each_problem(
    good: dict[str, Any], path: tuple[str | int, ...], value: object, check: str
) -> None:
    place: Any = good
    for part in path[:-1]:
        place = place[part]
    place[path[-1]] = value
    assert script.judge(good)[check] is False
    assert script.result_of(good) != "passed"


# The saved records


def test_the_gate_document_agrees_with_the_saved_records() -> None:
    records = [json.loads(p.read_text("utf-8")) for p in RECORDS.glob("g3-*.json")]
    for record in records:
        if record["result"] != "unfinished":
            assert record["checks"] == script.judge(record)
            assert record["result"] == script.result_of(record)
    passed = any(record["result"] == "passed" for record in records)
    text = (ROOT / "docs/gates/g3.md").read_text("utf-8")
    assert ("**Passed on" in text) == passed


# The product has no switch for a simulated failure


def test_the_normal_command_has_no_option_for_a_simulated_failure() -> None:
    """A new option or environment variable must be looked at here first."""
    command: Any = get_command(cli.app)
    options = command.commands["repair"].params
    assert {name for item in options for name in item.opts} == {
        "--output-dir",
        "--project",
        "--case",
        "--target",
        "--image",
        "--profile",
        "--install-policy",
        "--step-timeout",
        "--total-timeout",
        "--allow",
        "--strategy",
        "--key-file",
        # Chooses limits and saved index data. It simulates no failure.
        "--fixed-versions",
        # Chooses between Python and npm. It simulates no failure.
        "--ecosystem",
        "--json",
    }
    assert all(not item.envvar for item in options)


def test_the_product_neither_imports_a_script_nor_reads_the_environment() -> None:
    for path in (ROOT / "src/reproproof").rglob("*.py"):
        text = path.read_text("utf-8")
        for word in ("simulat", "import_module", "__import__", "importlib"):
            assert word not in text.lower(), (path.name, word)
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
                found = {item.name for item in node.names}
                assert not found & {"environ", "environb", "getenv"}, path.name
            elif isinstance(node, ast.Attribute):
                assert node.attr not in ("environ", "environb", "getenv"), path.name
                continue
            else:
                continue
            assert all(name.split(".")[0] != "scripts" for name in names), path.name


def test_the_normal_command_sends_every_request_for_real(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `start_ai`, only `https_post` can answer. The command never sets it.

    Since Day 30 the service passes it on, to note if IPv4 had to replace IPv6.
    """
    made: list[Any] = []

    def note(*arguments: Any, **options: Any) -> Any:
        found = providers_for(*arguments, **options)
        made.extend(found)
        return found

    monkeypatch.setattr("reproproof.jobs.providers_for", note)
    service = cli._service(type("Context", (), {"obj": None})())  # type: ignore[arg-type]
    assert type(service) is JobService
    job = service._start_ai(ALL_KEYS, 60, lambda: 0.0, lambda seconds: None)
    assert type(job) is AiJob
    assert [item.name for item in made] == list(ORDER)
    assert all(item._sender == service.send for item in made)
    sent: list[Any] = []

    def post(*arguments: Any) -> Any:
        sent.append(arguments)
        return "answer"

    service._job = Mock()
    with monkeypatch.context() as patch:
        patch.setattr(ai_http, "https_post", post)
        assert service.send("target", "key", b"body", 5) == "answer"  # type: ignore[arg-type]
    ((*passed, connect),) = sent
    assert passed == ["target", "key", b"body", 5]
    assert connect.func is ai_http._connect
    assert "start_ai" not in inspect.getsource(cli)
    assert ai_failover.https_post is ai_http.https_post
