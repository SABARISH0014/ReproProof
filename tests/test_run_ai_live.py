"""Tests for the live script, with fake services. Nothing is sent."""

import json
from collections.abc import Iterator
from datetime import datetime, tzinfo
from pathlib import Path

import pytest
from ai_wire import (
    DONE,
    GEMINI_KEY,
    GROQ_DONE,
    GROQ_KEY,
    KEYS,
    Service,
    answer,
    gemini_reply,
    groq_call,
    groq_error,
    groq_reply,
)

from reproproof.ai_http import Answer, Target
from reproproof.ai_provider import ApiKey
from scripts import run_ai_live

SECRET_TEXT = "a private reply"
GEMINI_FIRST = gemini_reply(
    {
        "functionCall": {"name": "look_up_package", "args": {"name": "alpha-demo"}},
        "thoughtSignature": "c2VjcmV0",
    }
)
GROQ_CALL = groq_call("fc_private", '{"name":"alpha-demo"}')
GROQ_CALL["function"] = {
    "name": "look_up_package",
    "arguments": '{"name":"alpha-demo"}',
}
GROQ_FIRST = groq_reply({"tool_calls": [GROQ_CALL], "reasoning": "x"}, "tool_calls")
LIMITS = {"x-ratelimit-limit-requests": "100", "x-ratelimit-reset-requests": "1m2s"}


class Run:
    def __init__(self, folder: Path, answers: list[str], **services: Service) -> None:
        self.folder, self.services = folder, services
        self.answers: Iterator[str] = iter(answers)
        self.said: list[str] = []
        self.key_file = folder / "keys.txt"
        self.key_file.write_text(
            f"GOOGLE_API_KEY={GEMINI_KEY}\nGROQ_API_KEY={GROQ_KEY}\n"
        )

    def ask(self, question: str) -> str:
        self.said.append(question)
        try:
            return next(self.answers)
        except StopIteration:
            raise EOFError from None

    def send(self, target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
        name = "groq" if "groq" in target.host else "gemini"
        return self.services[name](target, key, body, timeout)

    def start(self, *extra: str) -> int:
        arguments = ["--key-file", str(self.key_file), "--records"]
        return run_ai_live.main(
            [*arguments, str(self.folder / "records"), *extra],
            ask=self.ask,
            say=self.said.append,
            sender=self.send,
        )

    def record(self) -> dict[str, object]:
        (path,) = (self.folder / "records").iterdir()
        text = path.read_text(encoding="utf-8")
        for hidden in (SECRET_TEXT, "fc_private", "c2VjcmV0", "alpha-demo"):
            assert hidden not in text
        assert not KEYS.found_in(text, "\n".join(self.said))
        value = json.loads(text)
        assert isinstance(value, dict)
        return value


def test_a_good_run_sends_two_requests_to_each(tmp_path: Path) -> None:
    gemini = Service(answer(200, GEMINI_FIRST), answer(200, gemini_reply(DONE)))
    groq = Service(
        answer(200, GROQ_FIRST, LIMITS),
        answer(200, groq_reply({"content": SECRET_TEXT}), LIMITS),
    )
    run = Run(tmp_path, ["yes", "send"] * 2, gemini=gemini, groq=groq)
    assert run.start() == 0
    assert (len(gemini.bodies), len(groq.bodies)) == (2, 2)
    assert "c2VjcmV0" in json.dumps(gemini.bodies[1])
    record = run.record()
    providers = record["providers"]
    assert isinstance(providers, list)
    assert [item["success"] for item in providers] == [True, True]
    first, second = providers[1]["turns"]
    assert first["limits"] == {"x-ratelimit-limit-requests": 100}
    assert first["reply"] == {
        "end": "complete",
        "texts": 0,
        "calls": 1,
        "calls_with_an_id": 1,
        "id_repeated": False,
        "provider_data": 1,
    }
    assert first["record"]["input_tokens"] == 120
    assert first["estimated_input_tokens"] > 0
    assert first["record"]["answered_model"] == "openai/gpt-oss-120b"
    assert second["problem"] is None
    # The user saw exactly what was sent.
    assert json.dumps(gemini.bodies[0], indent=2) in run.said
    assert json.dumps(groq.bodies[0], indent=2) in run.said
    assert set(record["code_sha256"]) >= {"ai_gemini.py", "run_ai_live.py"}  # type: ignore[call-overload]


@pytest.mark.parametrize(
    "answers", [[], ["no"], ["Yes"], ["yes"], ["yes", ""], ["yes", "yes"]]
)
def test_nothing_is_sent_without_both_answers(
    tmp_path: Path, answers: list[str]
) -> None:
    groq = Service(answer(200, groq_reply(GROQ_DONE)))
    run = Run(tmp_path, answers, groq=groq)
    assert run.start("--provider", "groq") == 2
    assert groq.bodies == []
    assert not (tmp_path / "records").exists()


def test_each_provider_is_asked_for_apart(tmp_path: Path) -> None:
    groq = Service(answer(200, GROQ_FIRST), answer(200, groq_reply(GROQ_DONE)))
    run = Run(tmp_path, ["no", "yes", "send"], gemini=Service(), groq=groq)
    # One provider was skipped, so this is not a full pass.
    assert run.start() == 1
    assert len(groq.bodies) == 2


@pytest.mark.parametrize(
    ("script", "sent", "problem"),
    [
        ([groq_error(503)], 1, "AI provider error: unavailable (HTTP 503)"),
        ([groq_error(429, wait=True)], 1, "AI provider error: rate_limited (HTTP 429)"),
        ([TimeoutError()], 1, "AI provider error: timeout"),
        ([KeyboardInterrupt()], 1, "stopped by the user"),
        ([answer(200, groq_reply(GROQ_DONE))], 1, "AI provider error: invalid_reply"),
        (
            [answer(200, GROQ_FIRST), groq_error(500)],
            2,
            "AI provider error: unavailable (HTTP 500)",
        ),
        (
            [answer(200, groq_reply({"content": f"x{GROQ_KEY}"}))],
            1,
            "AI provider error: own_key",
        ),
    ],
)
def test_a_failure_is_recorded_and_never_tried_again(
    tmp_path: Path, script: list[Answer], sent: int, problem: str
) -> None:
    groq = Service(*script)
    run = Run(tmp_path, ["yes", "send"], groq=groq)
    assert run.start("--provider", "groq") == 1
    assert len(groq.bodies) == sent
    providers = run.record()["providers"]
    assert isinstance(providers, list)
    assert providers[0]["requests_sent"] == sent
    assert providers[0]["success"] is False
    last = providers[0]["turns"][-1]
    assert last["problem"].startswith(problem)
    assert last["record"]["counted_tokens"] > 0


def test_a_third_request_is_never_sent(tmp_path: Path) -> None:
    second = json.loads(json.dumps(GROQ_FIRST).replace("fc_private", "fc_other"))
    groq = Service(answer(200, GROQ_FIRST), answer(200, second))
    run = Run(tmp_path, ["yes", "send"], groq=groq)
    assert run.start("--provider", "groq") == 1
    assert len(groq.bodies) == 2


def test_a_bad_key_file_stops_before_any_question(tmp_path: Path) -> None:
    run = Run(tmp_path, ["yes", "send"], groq=Service())
    run.key_file.write_text(f"GROQ_API_KEY={GROQ_KEY}\n")
    # Both keys are needed even for one provider, so that neither can go to the other.
    assert run.start("--provider", "groq") == 2
    assert run.said == ["Nothing was sent. GOOGLE_API_KEY is missing in the key file."]


def test_a_bad_record_folder_stops_before_sending(tmp_path: Path) -> None:
    groq = Service(answer(200, GROQ_FIRST))
    run = Run(tmp_path, ["yes", "send"], groq=groq)
    (tmp_path / "records").write_text("a file")
    with pytest.raises(FileExistsError):
        run.start("--provider", "groq")
    assert groq.bodies == []


def test_an_earlier_record_stays_and_the_new_one_is_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> "Clock":
            return cls(2026, 12, 26, 10, 11, 12, tzinfo=tz)

    monkeypatch.setattr(run_ai_live, "datetime", Clock)
    records = tmp_path / "records"
    records.mkdir()
    (records / "live-20261226T101112Z.json").write_text("earlier")
    run = Run(tmp_path, ["yes", "send"], groq=Service(groq_error(503)))
    assert run.start("--provider", "groq") == 1
    assert (records / "live-20261226T101112Z.json").read_text() == "earlier"
    new = json.loads((records / "live-20261226T101112Z-2.json").read_text())
    assert new["providers"][0]["requests_sent"] == 1
    assert "unfinished" not in new


def test_a_crash_leaves_a_record_of_the_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(*_: object) -> dict[str, object]:
        raise RuntimeError

    monkeypatch.setattr(run_ai_live, "run_provider", crash)
    run = Run(tmp_path, ["yes", "send"])
    with pytest.raises(RuntimeError):
        run.start("--provider", "groq")
    assert run.record()["unfinished"] == "groq"


def test_a_typed_key_is_never_shown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    groq = Service(groq_error(503))
    run = Run(tmp_path, ["yes", "send"], groq=groq)
    assert run.start("--records", str(tmp_path / f"a{GROQ_KEY}")) == 2
    assert not KEYS.found_in(*run.said)
    for extra in (["--provider", GROQ_KEY], [GROQ_KEY], [f"--{GROQ_KEY}"]):
        with pytest.raises(SystemExit):
            run.start(*extra)
    shown = capsys.readouterr()
    assert "Nothing was sent" in shown.err
    assert not KEYS.found_in(shown.out, shown.err)
    assert groq.bodies == []


def test_a_record_with_a_key_is_not_saved(tmp_path: Path) -> None:
    path = run_ai_live.new_record(tmp_path, "one")
    with pytest.raises(SystemExit, match="not saved"):
        run_ai_live.save({"a": GROQ_KEY}, KEYS, path)
    assert path.read_text() == ""
