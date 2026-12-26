"""Tests for OpenRouter and the key list in the live script. Nothing is sent."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from ai_wire import (
    DONE,
    GEMINI_KEY,
    GROQ_DONE,
    GROQ_KEY,
    Service,
    answer,
    gemini_reply,
    groq_call,
    groq_error,
    groq_reply,
)
from test_ai_openrouter import ALL_KEYS, MODEL, OPENROUTER_KEY
from test_ai_openrouter import reply as router_reply

from reproproof.ai_http import Answer, Target
from reproproof.ai_provider import ApiKey, ErrorKind, ProviderError
from reproproof.ai_settings import PROVIDERS
from scripts import run_ai_live

SECRET_TEXT = "a private reply"
ARGUMENTS = '{"name":"alpha-demo"}'
CALL = groq_call("private-id", ARGUMENTS)
CALL["function"] = {"name": "look_up_package", "arguments": ARGUMENTS}
ROUTER_FIRST = router_reply({"tool_calls": [CALL]}, "tool_calls")


class Run:
    def __init__(
        self,
        folder: Path,
        answers: list[str],
        router: Service | None = None,
    ) -> None:
        self.folder, self.router = folder, router or Service()
        self.answers: Iterator[str] = iter(answers)
        self.said: list[str] = []
        self.key_file = folder / "keys.txt"
        self.key_file.write_text(
            f"GOOGLE_API_KEY={GEMINI_KEY}\nGROQ_API_KEY={GROQ_KEY}\n"
            f"OPENROUTER_API_KEY={OPENROUTER_KEY}\n"
        )

    def ask(self, question: str) -> str:
        self.said.append(question)
        return next(self.answers, "")

    def send(self, target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
        assert target.host == "openrouter.ai"
        return self.router(target, key, body, timeout)

    def start(self, *providers: str) -> int:
        arguments = ["--key-file", str(self.key_file)]
        arguments += ["--records", str(self.folder / "records")]
        for name in providers:
            arguments += ["--provider", name]
        return run_ai_live.main(
            arguments,
            ask=self.ask,
            say=self.said.append,
            sender=self.send,
        )

    @property
    def shown(self) -> str:
        return "\n".join(self.said)

    def result(self) -> dict[str, object]:
        (path,) = (self.folder / "records").iterdir()
        text = path.read_text(encoding="utf-8")
        for hidden in (SECRET_TEXT, "private-id", "alpha-demo"):
            assert hidden not in text
        assert not ALL_KEYS.found_in(text, self.shown)
        record = json.loads(text)
        assert "ai_openrouter.py" in record["code_sha256"]
        (found,) = record["providers"]
        assert isinstance(found, dict)
        return found


def test_openrouter_gets_two_requests(tmp_path: Path) -> None:
    second = router_reply({"content": SECRET_TEXT})
    router = Service(answer(200, ROUTER_FIRST), answer(200, second))
    run = Run(tmp_path, ["yes", "send"], router)
    assert run.start("openrouter") == 0
    assert len(router.bodies) == 2
    assert run.result()["success"] is True
    assert json.dumps(router.bodies[0], indent=2) in run.said
    assert "no payment method, no automatic top-up" in run.shown


def test_another_model_name_is_refused_and_shown(tmp_path: Path) -> None:
    dated = MODEL.replace(":free", "-20261015:free")
    router = Service(answer(200, ROUTER_FIRST | {"model": dated}))
    run = Run(tmp_path, ["yes", "send"], router)
    assert run.start("openrouter") == 1
    assert len(router.bodies) == 1
    assert run.result()["success"] is False
    assert f"  Asked for:   {MODEL}\n  Answered by: {dated}" in run.shown


@pytest.mark.parametrize("status", [404, 503, 400])
def test_a_missing_model_names_the_setting_and_stops(
    tmp_path: Path, status: int
) -> None:
    router = Service(groq_error(status, message="x is not a valid model ID"))
    run = Run(tmp_path, ["yes", "send"], router)
    assert run.start("openrouter") == 1
    assert len(router.bodies) == 1
    assert "openrouter.ai/settings/privacy, but change nothing yet" in run.shown
    # A 503 can also be a short failure, so nothing is claimed about the model.
    assert ("often a short failure" in run.shown) is (status == 503)
    assert ("  The model was withdrawn, or" in run.shown) is (status != 503)


@pytest.mark.parametrize(
    "error", [TimeoutError(), ProviderError(ErrorKind.UNAVAILABLE)]
)
def test_no_answer_at_all_says_nothing_about_the_model(
    tmp_path: Path, error: Exception
) -> None:
    run = Run(tmp_path, ["yes", "send"], Service(error))
    assert run.start("openrouter") == 1
    assert "withdrawn" not in run.shown


@pytest.mark.parametrize(
    ("step", "text"),
    [
        (
            answer(200, ROUTER_FIRST | {"provider": "made-up company"}),
            "  Another company than the requested one has answered.",
        ),
        (
            answer(200, ROUTER_FIRST | {"model": None}),
            "  The reply names no model, or another company has answered.",
        ),
    ],
)
def test_another_company_is_reported_without_its_name(
    tmp_path: Path, step: Answer, text: str
) -> None:
    run = Run(tmp_path, ["yes", "send"], Service(step))
    assert run.start("openrouter") == 1
    assert text in run.said
    assert "made-up company" not in run.shown
    assert "made-up company" not in json.dumps(run.result())


@pytest.mark.parametrize("named", [(), ("gemini", "groq")])
@pytest.mark.parametrize(
    ("failing", "expected"), [(None, 0), ("gemini", 1), ("groq", 1)]
)
def test_a_missing_optional_key_does_not_fail_the_run(
    tmp_path: Path, named: tuple[str, ...], failing: str | None, expected: int
) -> None:
    call: dict[str, object] = {
        "functionCall": {"name": "look_up_package", "args": {"name": "alpha"}}
    }
    services = {
        "gemini": Service(
            answer(200, gemini_reply(call)), answer(200, gemini_reply(DONE))
        ),
        "groq": Service(
            answer(200, groq_reply({"tool_calls": [CALL]}, "tool_calls")),
            answer(200, groq_reply(GROQ_DONE)),
        ),
    }
    if failing:
        services[failing] = Service(groq_error(500))
    run = Run(tmp_path, ["yes", "send"] * 2)
    without_openrouter(run)

    def send(target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
        service = services["groq" if "groq" in target.host else "gemini"]
        return service(target, key, body, timeout)

    arguments = ["--key-file", str(run.key_file), "--records", str(tmp_path / "r")]
    for name in named:
        arguments += ["--provider", name]
    code = run_ai_live.main(arguments, ask=run.ask, say=run.said.append, sender=send)
    assert code == expected
    assert [len(service.bodies) for service in services.values()] == [
        1 if name == failing else 2 for name in services
    ]


ALL_NAMES = "GOOGLE_API_KEY, GROQ_API_KEY, OPENROUTER_API_KEY"


def without_openrouter(run: Run, more: str = "") -> None:
    run.key_file.write_text(
        f"GOOGLE_API_KEY={GEMINI_KEY}\nGROQ_API_KEY={GROQ_KEY}\n{more}"
    )


def test_without_a_name_all_are_listed_and_each_is_asked_for(tmp_path: Path) -> None:
    router = Service(answer(200, ROUTER_FIRST), answer(200, router_reply()))
    run = Run(tmp_path, ["no", "no", "yes", "send"], router)
    assert run.start() == 1
    assert run.said[:3] == [
        f"Keys loaded: {ALL_NAMES}.",
        "Keys not in the file: none.",
        "This run asks about: gemini, groq, openrouter.",
    ]
    questions = [text for text in run.said if text.endswith("Type yes: ")]
    assert questions == [
        f"Did you check that the {name} key cannot be charged? Type yes: "
        for name in PROVIDERS
    ]
    # The two answers "no" let nothing out.
    assert len(router.bodies) == 2
    assert run.result()["success"] is True


def test_without_a_name_nothing_is_sent_without_an_answer(tmp_path: Path) -> None:
    run = Run(tmp_path, [])
    assert run.start() == 2
    for name in PROVIDERS:
        assert f"=== {name}:" in run.shown
        assert f"Skipped {name}. Nothing was sent to it." in run.said
    assert run.router.bodies == []


def test_a_missing_openrouter_key_is_shown_and_skips_only_it(tmp_path: Path) -> None:
    run = Run(tmp_path, [])
    without_openrouter(run, "GEMINI_MODEL=x\n")
    assert run.start() == 2
    assert run.said[:4] == [
        "Keys loaded: GOOGLE_API_KEY, GROQ_API_KEY.",
        "Keys not in the file: OPENROUTER_API_KEY.",
        "Look at these lines of the key file, they were not read: 3.",
        "This run asks about: gemini, groq, openrouter.",
    ]
    assert "=== gemini:" in run.shown
    assert "=== groq:" in run.shown
    assert "=== openrouter:" not in run.shown
    assert "\nOPENROUTER_API_KEY is not in the key file." in run.said


def test_openrouter_does_not_start_without_its_key(tmp_path: Path) -> None:
    run = Run(tmp_path, ["yes", "send"])
    without_openrouter(run)
    assert run.start("groq", "openrouter") == 2
    assert run.said == [
        "Nothing was sent. OPENROUTER_API_KEY is missing in the key file."
    ]
    assert run.router.bodies == []


def test_a_misspelled_key_line_stops_the_run(tmp_path: Path) -> None:
    run = Run(tmp_path, ["yes", "send"])
    without_openrouter(run, f"OPENROUTER_APIKEY={OPENROUTER_KEY}\n")
    assert run.start("groq") == 2
    (shown,) = run.said
    assert shown.startswith("Nothing was sent. Line 3 of the key file is not read.")
