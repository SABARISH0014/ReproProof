"""Tests for the live switching script. Nothing is sent: every service is fake."""

import json
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
from ai_wire import (
    DONE,
    GEMINI_KEY,
    GROQ_DONE,
    GROQ_KEY,
    Service,
    Step,
    answer,
    gemini_reply,
    groq_call,
    groq_error,
    groq_reply,
)
from test_ai_openrouter import ALL_KEYS, OPENROUTER_KEY
from test_ai_openrouter import reply as router_reply

from reproproof.ai_http import Answer, Target
from reproproof.ai_provider import ApiKey, ErrorKind, KeyRing
from reproproof.ai_settings import PROVIDERS
from scripts import run_ai_failover_live as script
from scripts import run_ai_live, run_g3_live

HOSTS = {item.host: name for name, item in PROVIDERS.items()}
CALL = groq_call("private-id", "")
CALL["function"] = {"name": "look_up_package", "arguments": '{"name":"alpha-demo"}'}
GEMINI_CALL: Step = answer(
    200,
    gemini_reply(
        {"functionCall": {"name": "look_up_package", "args": {"name": "alpha-demo"}}}
    ),
)
GROQ_CALL: Step = answer(200, groq_reply({"tool_calls": [CALL]}, "tool_calls"))
GROQ_LAST: Step = answer(200, groq_reply({"content": "a private reply"}))
ROUTER_LAST: Step = answer(200, router_reply({"content": "a private reply"}))
ROUND = ["yes", "yes", "send"]


class Run:
    def __init__(self, folder: Path, answers: list[str], **scripts: list[Step]) -> None:
        self.folder = folder
        self.answers: Iterator[str] = iter(answers)
        self.said: list[str] = []
        self.order: list[str] = []
        self.waits: list[float] = []
        good: dict[str, list[Step]] = {
            "gemini": [GEMINI_CALL],
            "groq": [GROQ_LAST, GROQ_CALL],
            "openrouter": [ROUTER_LAST],
        }
        self.services = {
            name: Service(*steps) for name, steps in (good | scripts).items()
        }
        self.key_file = folder / "keys.txt"
        self.key_file.write_text(
            f"GOOGLE_API_KEY={GEMINI_KEY}\nGROQ_API_KEY={GROQ_KEY}\n"
            f"OPENROUTER_API_KEY={OPENROUTER_KEY}\n"
        )

    def ask(self, text: str) -> str:
        self.said.append(text)
        return next(self.answers, "")

    def send(self, target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
        name = HOSTS[target.host]
        self.order.append(name)
        return self.services[name](target, key, body, timeout)

    def start(self) -> int:
        return script.main(
            [
                *("--key-file", str(self.key_file)),
                *("--records", str(self.folder / "records")),
            ],
            ask=self.ask,
            say=self.said.append,
            sender=self.send,
            wait=self.waits.append,
        )

    @property
    def shown(self) -> str:
        return "\n".join(self.said)

    def record(self) -> dict[str, object]:
        (path,) = (self.folder / "records").iterdir()
        assert path.name.startswith("failover-")
        text = path.read_text(encoding="utf-8")
        for hidden in ("a private reply", "private-id", "alpha-demo"):
            assert hidden not in text
        assert not ALL_KEYS.found_in(text)
        assert not ALL_KEYS.found_in(self.shown)
        assert "a private reply" not in self.shown
        value = json.loads(text)
        assert isinstance(value, dict)
        return value

    def rounds(self) -> list[dict[str, object]]:
        rounds = self.record()["rounds"]
        assert isinstance(rounds, list)
        return rounds


def steps(result: dict[str, object]) -> list[tuple[object, ...]]:
    job = result["job"]
    assert isinstance(job, dict)
    return [
        (step["provider"], step["problem"], step["action"], step["sent"])
        for step in job["steps"]
    ]


def test_two_rounds_need_four_real_requests(tmp_path: Path) -> None:
    run = Run(tmp_path, ROUND * 2)
    assert run.start() == 0
    assert run.order == ["gemini", "groq", "groq", "openrouter"]
    # Only the two simulated failures were waited for.
    assert run.waits == [2, 2]
    first, second = run.rounds()
    assert first["simulated_failure"] == "rate_limited (simulated on this computer)"
    assert second["simulated_failure"] == "timeout (simulated on this computer)"
    assert steps(first) == [
        ("gemini", None, "answered", "real"),
        ("gemini", "rate_limited", "retry", "simulated"),
        ("gemini", "rate_limited", "switch", "simulated"),
        ("groq", None, "answered", "real"),
    ]
    assert steps(second) == [
        ("groq", None, "answered", "real"),
        ("groq", "timeout", "retry", "simulated"),
        ("groq", "timeout", "switch", "simulated"),
        ("openrouter", None, "answered", "real"),
    ]
    for result, name in ((first, "groq"), (second, "openrouter")):
        assert result["success"] is True
        assert result["problem"] is None
        assert result["simulated_requests"] == 2
        job = result["job"]
        assert isinstance(job, dict)
        # Each round is its own job.
        assert job["usage"]["requests"] == 4
        assert job["usage"]["tool_calls"] == 1
        marks = [call["sent"] for call in job["usage"]["calls"]]
        assert marks == ["real", "simulated", "simulated", "real"]
        assert result["requests_not_sent"] == 0
        assert job["final_provider"] == name
        assert job["switched"] is True
        assert [step["http_status"] for step in job["steps"]] == [200, None, None, 200]
    assert first["real_requests"] == {"gemini": 1, "groq": 1}
    assert second["real_requests"] == {"groq": 1, "openrouter": 1}
    assert run.shown.count("(SIMULATED)") == 4
    # The made-up result went to the second provider.
    assert "1.0 and 2.0" in json.dumps(run.services["groq"].bodies[0])
    assert "1.0 and 2.0" in json.dumps(run.services["openrouter"].bodies[0])


def test_the_first_request_is_shown_as_it_is_sent(tmp_path: Path) -> None:
    run = Run(tmp_path, ROUND * 2)
    run.start()
    shown = json.dumps(run.services["gemini"].bodies[0], indent=2)
    assert shown in run.said
    assert json.dumps(run.services["groq"].bodies[1], indent=2) in run.said


@pytest.mark.parametrize(
    "answers", [[], ["y", "yes", "send"], ["yes", "no", "send"], ["yes", "yes", "y"]]
)
def test_nothing_is_sent_without_every_yes(tmp_path: Path, answers: list[str]) -> None:
    run = Run(tmp_path, answers)
    assert run.start() == 2
    assert run.order == []
    assert not (tmp_path / "records").exists()


def test_the_second_round_can_be_declined(tmp_path: Path) -> None:
    run = Run(tmp_path, ROUND)
    assert run.start() == 1
    assert run.order == ["gemini", "groq"]
    assert len(run.rounds()) == 1


BUSY = groq_error(503)
WRONG: Step = answer(200, groq_reply({"content": None}, "tool_calls"))


@pytest.mark.parametrize(
    ("scripts", "order"),
    [
        ({"gemini": [groq_error(503)]}, ["gemini"]),
        ({"gemini": [groq_error(429)]}, ["gemini"]),
        ({"gemini": [groq_error(401)]}, ["gemini"]),
        ({"gemini": [groq_error(402)]}, ["gemini"]),
        ({"gemini": [TimeoutError()]}, ["gemini"]),
        # This one gets a retry without a wait.
        ({"gemini": [answer(200, gemini_reply(DONE))]}, ["gemini"]),
        ({"groq": [groq_error(503)]}, ["gemini", "groq"]),
        ({"groq": [WRONG]}, ["gemini", "groq"]),
        ({"groq": [TimeoutError()]}, ["gemini", "groq"]),
    ],
)
def test_a_real_failure_is_never_tried_again(
    tmp_path: Path, scripts: dict[str, list[Step]], order: list[str]
) -> None:
    run = Run(tmp_path, ROUND * 2, **scripts)
    assert run.start() == 1
    assert run.order == order
    # Only a simulated failure is waited for.
    assert run.waits == [2] * (len(order) - 1)
    (result,) = run.rounds()
    assert result["success"] is False
    assert result["real_requests"] == dict.fromkeys(order, 1)
    job = result["job"]
    assert isinstance(job, dict)
    assert job["ending"] is not None
    assert job["final_model"] is None
    assert "The test ends here." in run.shown
    assert "Round 2" not in run.shown


@pytest.mark.parametrize(
    ("failure", "held_back"),
    [
        (groq_error(401), "groq"),
        (answer(200, gemini_reply(DONE)), "gemini"),
    ],
)
def test_a_request_that_was_held_back_is_not_shown_as_sent(
    tmp_path: Path, failure: Step, held_back: str
) -> None:
    run = Run(tmp_path, ROUND * 2, gemini=[failure])
    assert run.start() == 1
    (result,) = run.rounds()
    assert result["requests_not_sent"] == 1
    assert steps(result)[-1] == (held_back, "interrupted", "stop", "not_sent")
    job = result["job"]
    assert isinstance(job, dict)
    assert job["tried_providers"] == ["gemini"]
    assert job["switched"] is False
    assert [call["sent"] for call in job["usage"]["calls"]] == ["real", "not_sent"]
    assert f"{held_back}: interrupted, stop (NOT SENT)" in run.shown


def test_the_user_can_stop_the_test(tmp_path: Path) -> None:
    run = Run(tmp_path, ROUND * 2, gemini=[KeyboardInterrupt()])
    assert run.start() == 1
    (result,) = run.rounds()
    assert result["problem"] == "stopped by the user"
    assert run.order == ["gemini"]


def test_a_second_tool_call_is_no_final_answer(tmp_path: Path) -> None:
    both = groq_reply({"content": "Again.", "tool_calls": [CALL]}, "tool_calls")
    run = Run(tmp_path, ROUND * 2, groq=[answer(200, both)])
    assert run.start() == 1
    assert run.rounds()[0]["success"] is False


def test_too_low_an_estimate_is_shown(tmp_path: Path) -> None:
    body = router_reply(GROQ_DONE)
    body["usage"] = {"prompt_tokens": 5_000, "completion_tokens": 5}
    run = Run(tmp_path, ROUND * 2, openrouter=[answer(200, body)])
    assert run.start() == 0
    assert "5000 real input tokens were more than the estimate" in run.shown


def test_every_key_is_needed(tmp_path: Path) -> None:
    run = Run(tmp_path, ROUND * 2)
    run.key_file.write_text(f"GOOGLE_API_KEY={GEMINI_KEY}\nGROQ_API_KEY={GROQ_KEY}\n")
    assert run.start() == 2
    assert run.order == []


def test_the_record_names_the_code_that_was_used(tmp_path: Path) -> None:
    run = Run(tmp_path, ROUND * 2)
    run.start()
    record = run.record()
    assert record["code_sha256"] == script.code_hashes()
    names = set(script.code_hashes())
    assert names == {
        "ai_failover.py",
        "ai_gemini.py",
        "ai_groq.py",
        "ai_http.py",
        "ai_keys.py",
        "ai_openrouter.py",
        "ai_provider.py",
        "ai_settings.py",
        "run_ai_failover_live.py",
        "run_ai_live.py",
    }
    assert "unfinished" not in record


def test_an_unfinished_round_leaves_a_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(*_: object) -> dict[str, object]:
        raise RuntimeError

    monkeypatch.setattr(script, "run_round", crash)
    run = Run(tmp_path, ROUND)
    with pytest.raises(RuntimeError):
        run.start()
    assert run.record()["unfinished"] == 1


@pytest.mark.parametrize("module", [script, run_ai_live])
@pytest.mark.parametrize(
    ("value", "in_request"),
    [
        ("functionDeclarations", True),
        ("generativelanguage.googleapis.com", True),
        # Only this script shows it, so the request itself is fine.
        ("billingaccountontheGoogleproject", False),
    ],
)
def test_a_key_that_is_part_of_a_shown_text_is_never_shown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
    value: str,
    in_request: bool,
) -> None:
    monkeypatch.setattr(script, "sleep", lambda seconds: None)
    run = Run(tmp_path, ["yes", "yes", "send"] * 3)
    run.key_file.write_text(
        run.key_file.read_text(encoding="utf-8").replace(GEMINI_KEY, value),
        encoding="utf-8",
    )
    code = module.main(
        ["--key-file", str(run.key_file), "--records", str(tmp_path / "records")],
        ask=run.ask,
        say=run.said.append,
        sender=run.send,
    )
    assert not KeyRing({"gemini": ApiKey(value)}).found_in(run.shown)
    if not in_request:
        assert "[Not shown" in run.shown
        return
    assert code != 0
    assert "gemini" not in run.order
    assert "One of your keys is part of the request to" in run.shown


def test_a_question_with_a_key_is_not_asked() -> None:
    said: list[str] = []

    def answer_all(text: str) -> str:
        said.append(text)
        return "yes"

    ask, say = run_ai_live.without_keys(ALL_KEYS, answer_all, said.append)
    assert ask(f"Send {GROQ_KEY}?") == ""
    assert said == []
    assert ask("Send?") == "yes"
    say(f"Your key is {GROQ_KEY}")
    say("Done")
    assert said == [
        "Send?",
        "[Not shown, because one of your keys is in this text.]",
        "Done",
    ]


def test_a_records_folder_with_a_key_is_refused(tmp_path: Path) -> None:
    run = Run(tmp_path, ROUND)
    run.folder = tmp_path / GROQ_KEY
    assert run.start() == 2
    assert run.order == []
    assert not run.folder.exists()


def test_live_records_do_not_call_a_partial_reply_an_answer() -> None:

    target = PROVIDERS["gemini"]
    key = ALL_KEYS.key("gemini")
    for lost, record, status in (
        (None, ("real", "answered", 200), 200),
        (ErrorKind.UNAVAILABLE, ("real", "no_answer", None), None),
    ):
        part = Answer(200, {}, b"{", lost)
        board = run_g3_live.Board(ALL_KEYS, lambda *_, part=part: part, lambda: None)
        # The part itself goes on to the adapter, which searches it for keys.
        assert board.send(Target(target.host, "/", "x"), key, b"{}", 1) is part
        assert list(board.sent.values()) == [record]
        switch = script.Switchboard(script.ROUNDS[0], lambda *_, part=part: part)
        assert switch(Target(target.host, "/", "x"), key, b"{}", 1) is part
        assert switch.statuses == [status]
        recorder = run_ai_live.Recorder(lambda *_, part=part: part)
        assert recorder(Target(target.host, "/", "x"), key, b"{}", 1) is part
        assert recorder.last is (part if lost is None else None)
