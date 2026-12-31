"""Send at most two made-up requests to each free AI provider. Only the user runs this.

    python scripts/run_ai_live.py --key-file <path to your key file>

It shows what it will send and asks before each provider. It never retries. The saved
record holds numbers, names and yes/no answers, but no text, call ID or key.
"""

import argparse
import hashlib
import json
import sys
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from time import monotonic
from typing import NoReturn

from reproproof.ai_gemini import GeminiProvider
from reproproof.ai_gemini import request_body as gemini_body
from reproproof.ai_groq import GroqProvider
from reproproof.ai_groq import request_body as groq_body
from reproproof.ai_http import Answer, Sender, Target, https_post
from reproproof.ai_keys import KeyFile, KeyFileError, read_key_file
from reproproof.ai_openrouter import OpenRouterProvider
from reproproof.ai_openrouter import request_body as openrouter_body
from reproproof.ai_provider import (
    AiLimits,
    AiUsage,
    ApiKey,
    ErrorKind,
    KeyRing,
    LimitReached,
    LiveProvider,
    Parameter,
    ProviderError,
    RawCall,
    RawReply,
    RawText,
    Request,
    Tool,
    ToolResult,
    ToolResults,
    UserMessage,
    complete,
    estimate_input_tokens,
)
from reproproof.ai_settings import PROVIDERS

ROOT = Path(__file__).resolve().parents[1]
RECORDS = ROOT / "docs" / "evidence" / "ai-live"
CODE = (
    "ai_provider",
    "ai_settings",
    "ai_http",
    "ai_gemini",
    "ai_groq",
    "ai_openrouter",
    "ai_keys",
)
MAX_REQUESTS = 2
TOOL = Tool(
    "look_up_package",
    "Look up the versions of one package.",
    (Parameter("name", "string", "The name of the package"),),
)
QUESTION = "Which versions does the made-up package alpha-demo have? Use the tool."
RESULT = "alpha-demo has the versions 1.0 and 2.0."
BODIES = {"gemini": gemini_body, "groq": groq_body, "openrouter": openrouter_body}
Adapter = GeminiProvider | GroqProvider | OpenRouterProvider
ADAPTERS: dict[str, Callable[[KeyRing, Sender], Adapter]] = {
    "gemini": GeminiProvider,
    "groq": GroqProvider,
    "openrouter": OpenRouterProvider,
}
NO_CHARGE = {
    "gemini": "no billing account on the Google project",
    "groq": "the Free plan and no payment method",
    "openrouter": "no payment method, no automatic top-up and no negative balance, and "
    "no plugin switched on at openrouter.ai/settings/plugins",
}
PRIVACY = (
    "your privacy settings do not allow it. Look at openrouter.ai/settings/privacy, "
    "but change nothing yet."
)

Ask = Callable[[str], str]
Say = Callable[[str], None]


def first_request(provider: str) -> Request:
    return Request(
        model=PROVIDERS[provider].model,
        system="You help with a test. Answer in one short sentence.",
        messages=(UserMessage(QUESTION),),
        max_output_tokens=1_024,
        timeout_seconds=60,
        tools=(TOOL,),
        tool_choice="required",
    )


class Watched(LiveProvider):
    """Pass requests on, and note what the reply looked like without its text."""

    def __init__(self, provider: Adapter) -> None:
        self.name = provider.name
        self.own_keys = provider.own_keys
        self.tokens_per_minute = provider.tokens_per_minute
        self._provider = provider
        self.last: RawReply | None = None
        self.ids: list[str] = []

    def send(self, request: Request) -> RawReply:
        self.last = None
        self.last = self._provider.send(request)
        return self.last

    def shape(self) -> dict[str, object]:
        if self.last is None or type(self.last.parts) is not tuple:
            return {}
        calls = [part for part in self.last.parts if type(part) is RawCall]
        given = [call.read("id") for call in calls]
        known = [str(value) for value in given if value]
        repeated = len(set(known)) != len(known) or bool(set(known) & set(self.ids))
        self.ids += known
        return {
            "end": str(self.last.finish),
            "texts": sum(type(part) is RawText for part in self.last.parts),
            "calls": len(calls),
            "calls_with_an_id": len(known),
            "id_repeated": repeated,
            "provider_data": sum(
                bool(part.read("opaque")) for part in (*self.last.parts, self.last)
            ),
        }


class Recorder:
    """Pass one HTTP request on, and keep its status and limit headers."""

    def __init__(self, sender: Sender) -> None:
        self._sender = sender
        self.sent = 0
        self.last: Answer | None = None

    def __call__(
        self, target: Target, key: ApiKey, body: bytes, timeout: float
    ) -> Answer:
        self.sent += 1
        self.last = None
        answer = self._sender(target, key, body, timeout)
        if answer.lost is None:
            self.last = answer
        return answer


def run_provider(name: str, keys: KeyRing, sender: Sender) -> dict[str, object]:
    """Ask for one tool call, then return a made-up result. Stop at the first failure."""
    recorder = Recorder(sender)
    provider = Watched(ADAPTERS[name](keys, recorder))
    usage = AiUsage(AiLimits(max_requests=MAX_REQUESTS))
    turns: list[dict[str, object]] = []
    result: dict[str, object] = {"provider": name, "success": False, "turns": turns}
    request = first_request(name)
    for number in range(1, MAX_REQUESTS + 1):
        started, before = monotonic(), usage.requests
        problem: str | None = None
        reply = None
        recorder.last = provider.last = None
        try:
            reply = complete(provider, request, usage)
        except (ProviderError, LimitReached) as error:
            problem = str(error)
        except ValueError:
            problem = "refused before sending"
        except KeyboardInterrupt:
            problem = "stopped by the user"
        turn: dict[str, object] = {
            "turn": number,
            "problem": problem,
            "seconds": round(monotonic() - started, 2),
            "http_status": recorder.last.status if recorder.last else None,
            "limits": _numbers(recorder.last),
            "estimated_input_tokens": estimate_input_tokens(request),
            "reply": provider.shape(),
        }
        if usage.requests > before:
            turn["record"] = usage.records[-1].record()
        turns.append(turn)
        if reply is None:
            break
        if number == MAX_REQUESTS:
            result["success"] = bool(reply.message.text) and not reply.message.calls
            break
        # There is at least one call: `complete` refuses a reply without a required call.
        results = ToolResults(
            tuple(
                ToolResult(call.id, call.name, RESULT) for call in reply.message.calls
            )
        )
        request = Request(
            model=request.model,
            system=request.system,
            messages=(*request.messages, reply.message, results),
            max_output_tokens=request.max_output_tokens,
            timeout_seconds=request.timeout_seconds,
            tools=request.tools,
        )
    result["requests_sent"] = recorder.sent
    return result


def _numbers(answer: Answer | None) -> dict[str, int]:
    """Keep only headers that are plain numbers."""
    headers = answer.headers if answer else {}
    return {
        name: int(value)
        for name, value in sorted(headers.items())
        if value.isascii() and value.isdecimal() and len(value) <= 9
    }


def without_keys(keys: KeyRing, ask: Ask, say: Say) -> tuple[Ask, Say]:
    """Return both functions so that they can never show one of the user's keys."""

    def safe(text: str) -> str:
        found = keys.found_in(text)
        return (
            "[Not shown, because one of your keys is in this text.]" if found else text
        )

    return (
        # A question that cannot be shown gets no answer, so nothing is sent.
        lambda text: ask(text) if safe(text) == text else "",
        lambda text: say(safe(text)),
    )


def shows_a_key(name: str, keys: KeyRing) -> bool:
    """Whether a loaded key is a part of the request, outside its own header."""
    body = json.dumps(BODIES[name](first_request(name)))
    return keys.found_in(body) or keys.found_in(PROVIDERS[name].host)


def may_send(name: str, ask: Ask, say: Say) -> bool:
    settings = PROVIDERS[name]
    say(f"\n=== {name}: {settings.model.name} at {settings.host} ===")
    say(
        "Look at your account page first. Your key must not be chargeable: "
        f"{NO_CHARGE[name]}."
    )
    if ask(f"Did you check that the {name} key cannot be charged? Type yes: ") != "yes":
        return False
    say(
        "\nRequest 1 of at most 2, exactly as it is sent (your key is only in a header):"
    )
    say(json.dumps(BODIES[name](first_request(name)), indent=2))
    say(
        "\nRequest 2 repeats this, adds the tool call from the reply, and this made-up "
        f"result:\n  {RESULT}"
    )
    say("Nothing is tried again. A failed request counts, and ends this provider.")
    return ask(f"Send this to {name} now? Type send: ") == "send"


def explain(name: str, result: dict[str, object], say: Say) -> None:
    """Say why a provider did not pass, without any text from it."""
    turns = result["turns"]
    assert isinstance(turns, list)
    if not turns or not turns[-1]["problem"]:
        return
    record = turns[-1].get("record", {})
    say(f"  {turns[-1]['problem']}")
    if record.get("outcome") == ErrorKind.MODEL_MISMATCH:
        if record["answered_model"] is None:
            say("  The reply names no model, or another company has answered.")
        elif record["answered_model"] == record["requested_model"]:
            say("  Another company than the requested one has answered.")
        else:
            say(f"  Asked for:   {record['requested_model']}")
            say(f"  Answered by: {record['answered_model']}")
    if name != "openrouter":
        return
    if record.get("outcome") == ErrorKind.MODEL_UNAVAILABLE:
        say(f"  The model was withdrawn, or {PRIVACY}")
    elif record.get("outcome") == ErrorKind.UNAVAILABLE and turns[-1]["http_status"]:
        say(
            "  This is often a short failure of the service, so a later run can work. "
            f"If it stays, the model may be withdrawn, or {PRIVACY}"
        )


def show_keys(file: KeyFile, say: Say) -> None:
    """Name the loaded and missing keys, and never a value or another name."""
    loaded = file.keys.providers
    names = {item.key_name: name in loaded for name, item in PROVIDERS.items()}
    say(f"Keys loaded: {', '.join(name for name in names if names[name])}.")
    missing = ", ".join(name for name in names if not names[name])
    say(f"Keys not in the file: {missing or 'none'}.")
    if file.unread:
        numbers = ", ".join(map(str, file.unread))
        say(f"Look at these lines of the key file, they were not read: {numbers}.")


def code_hashes() -> dict[str, str]:
    source = ROOT / "src" / "reproproof"
    files = [*(source / f"{name}.py" for name in CODE), Path(__file__)]
    # The same on every system, whatever the line endings of the checkout are.
    return {
        file.name: hashlib.sha256(file.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        for file in files
    }


def new_record(folder: Path, name: str) -> Path:
    """Create the file before anything is sent. An earlier record is never replaced."""
    folder.mkdir(parents=True, exist_ok=True)
    for number in count(1):
        path = folder / (f"{name}.json" if number == 1 else f"{name}-{number}.json")
        with suppress(FileExistsError), path.open("x"):
            return path
    raise AssertionError


def save(record: dict[str, object], keys: KeyRing, path: Path) -> None:
    """Fill the file that this run has created."""
    text = json.dumps(record, indent=2) + "\n"
    if keys.found_in(text):
        raise SystemExit("The record holds one of your keys, so it was not saved.")
    path.write_text(text, encoding="utf-8", newline="\n")


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # The usual message repeats what was typed, and that could be a key.
        self.exit(2, "Nothing was sent. An option is wrong; see --help.\n")


def main(
    arguments: Sequence[str] | None = None,
    *,
    ask: Ask = input,
    say: Say = print,
    sender: Sender = https_post,
) -> int:
    parser = Parser(description=__doc__)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--provider", choices=sorted(PROVIDERS), action="append")
    parser.add_argument("--records", type=Path, default=RECORDS)
    options = parser.parse_args(arguments)
    named = list(dict.fromkeys(options.provider or ()))
    chosen = named or list(PROVIDERS)
    try:
        # Every key in the file is loaded, so that every request is searched for all.
        file = read_key_file(options.key_file, named)
    except KeyFileError as error:
        say(f"Nothing was sent. {error}.")
        return 2
    keys = file.keys
    ask, say = without_keys(keys, ask, say)
    show_keys(file, say)
    say(f"This run asks about: {', '.join(chosen)}.")
    if keys.found_in(str(options.records)):
        say("Nothing was sent. The name of the records folder holds one of your keys.")
        return 2
    now = datetime.now(UTC)
    results: list[dict[str, object]] = []
    record: dict[str, object] = {
        "date": now.isoformat(timespec="seconds"),
        "code_sha256": code_hashes(),
        "providers": results,
    }
    path: Path | None = None
    # Only an optional key can be missing here, so this is not a failure.
    skipped = 0
    for name in chosen:
        if name not in keys.providers:
            say(f"\n{PROVIDERS[name].key_name} is not in the key file.")
            say(f"Skipped {name}. Nothing was sent to it.")
            skipped += 1
            continue
        if shows_a_key(name, keys):
            say(f"\nOne of your keys is part of the request to {name}.")
            say(f"Skipped {name}. Nothing was sent to it.")
            continue
        try:
            allowed = may_send(name, ask, say)
        except (EOFError, KeyboardInterrupt):
            allowed = False
        if not allowed:
            say(f"Skipped {name}. Nothing was sent to it.")
            continue
        # Before sending, so that no attempt can go unrecorded.
        if path is None:
            path = new_record(options.records, f"live-{now:%Y%m%dT%H%M%SZ}")
        save({**record, "unfinished": name}, keys, path)
        results.append(run_provider(name, keys, sender))
        save(record, keys, path)
        say(f"{name}: {'passed' if results[-1]['success'] else 'did not pass'}")
        explain(name, results[-1], say)
    if path is None:
        return 2
    say(f"\nSaved, without any text or key: {path}")
    passed = len(results) + skipped == len(chosen) and all(
        item["success"] for item in results
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
