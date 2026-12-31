"""Test the switch between AI providers with at most four real requests.

Only the user runs this:

    python scripts/run_ai_failover_live.py --key-file <path to your key file>

There are two rounds, and each is its own job. In each round the first provider makes one
real tool call. Then its failure is SIMULATED on this computer, and the second provider
goes on for real with the same conversation. A real failure ends the test at once, without
a retry. The saved record holds no text, call ID or key.
"""

import hashlib
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from time import sleep

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reproproof.ai_failover import ORDER, AiJob, Breaker, Mode, providers_for
from reproproof.ai_http import Answer, Sender, Target, https_post
from reproproof.ai_keys import KeyFileError, read_key_file
from reproproof.ai_provider import (
    ApiKey,
    Interrupted,
    KeyRing,
    Reply,
    ToolResult,
    ToolResults,
)
from reproproof.ai_settings import PROVIDERS
from scripts import run_ai_live as live

JOB_SECONDS = 180.0
HOSTS = {item.host: name for name, item in PROVIDERS.items()}


@dataclass(frozen=True)
class Round:
    first: str
    second: str
    simulated: str


ROUNDS = (
    Round("gemini", "groq", "rate_limited"),
    Round("groq", "openrouter", "timeout"),
)


class RealFailure(BaseException):
    """Ends the test. It is not an ordinary error, so that nothing is tried again."""


class Switchboard:
    """Pass on one real request to each provider, and simulate the failure between them."""

    def __init__(self, plan: Round, sender: Sender) -> None:
        self._plan, self._sender = plan, sender
        # The script sets this after the first provider has answered well.
        self.first_done = False
        self.real: list[str] = []
        # One entry for each request of the job, in order: real, simulated or not_sent.
        self.kinds: list[str] = []
        self.statuses: list[int | None] = []

    def __call__(
        self, target: Target, key: ApiKey, body: bytes, timeout: float
    ) -> Answer:
        name = HOSTS[target.host]
        expected = self._plan.second if self.first_done else self._plan.first
        if self.first_done and name == self._plan.first:
            self.kinds.append("simulated")
            self.statuses.append(None)
            if self._plan.simulated == "timeout":
                raise TimeoutError
            return Answer(429, {}, b'{"error": {"code": 429, "message": "simulated"}}')
        if name != expected or name in self.real:
            # The job has counted this request, but it must not be sent.
            self.kinds.append("not_sent")
            self.statuses.append(None)
            raise RealFailure
        self.real.append(name)
        self.kinds.append("real")
        self.statuses.append(None)
        answer = self._sender(target, key, body, timeout)
        if answer.lost is None:
            self.statuses[-1] = answer.status
        return answer

    def wait(self, seconds: float) -> None:
        """Wait only after a simulated failure. A real one is not tried again."""
        if self.kinds[-1] != "simulated":
            raise RealFailure
        sleep(seconds)


def run_round(
    plan: Round,
    keys: KeyRing,
    sender: Sender,
    wait: Callable[[float], None] | None = None,
) -> dict[str, object]:
    board = Switchboard(plan, sender)

    def pause(seconds: float) -> None:
        board.wait(seconds if wait is None else 0)
        if wait is not None:
            wait(seconds)

    job = AiJob(
        providers_for(keys, (plan.first, plan.second), board),
        Breaker(),
        mode=Mode.SWITCHING,
        seconds=JOB_SECONDS,
        sleep=pause,
    )
    problem, success = None, False
    try:
        success = _two_turns(job, board, plan)
    except (RealFailure, Interrupted):
        problem = "real failure, so nothing was tried again"
    except KeyboardInterrupt:
        problem = "stopped by the user"
    except ValueError:
        problem = "refused before sending"
    record = job.record()
    steps = record["steps"]
    assert isinstance(steps, list)
    for step in steps:
        number = step["request"]
        known = number is not None and number < len(board.kinds)
        step["sent"] = board.kinds[number] if known else "not_sent"
        step["http_status"] = board.statuses[number] if known else None
    usage = record["usage"]
    assert isinstance(usage, dict)
    for call, kind in zip(usage["calls"], board.kinds, strict=False):
        call["sent"] = kind
    # The job counts a request before this script can hold it back.
    record["tried_providers"] = list(board.real)
    record["switched"] = plan.second in board.real
    return {
        "first": plan.first,
        "second": plan.second,
        "simulated_failure": f"{plan.simulated} (simulated on this computer)",
        "success": success,
        "problem": problem,
        "real_requests": {name: board.real.count(name) for name in board.real},
        "requests_not_sent": board.kinds.count("not_sent"),
        "simulated_requests": board.kinds.count("simulated"),
        "job": record,
    }


def _two_turns(job: AiJob, board: Switchboard, plan: Round) -> bool:
    request = live.first_request(plan.first)
    first = job.ask(request)
    if not isinstance(first, Reply):
        return False
    board.first_done = True
    # The made-up tool runs once. Its result is kept through the switch.
    results = ToolResults(
        tuple(
            ToolResult(call.id, call.name, live.RESULT) for call in first.message.calls
        )
    )
    last = job.ask(
        replace(
            request,
            messages=(*request.messages, first.message, results),
            tool_choice="auto",
        )
    )
    return (
        isinstance(last, Reply)
        and bool(last.message.text)
        and not last.message.calls
        and board.real == [plan.first, plan.second]
    )


def may_run(number: int, plan: Round, ask: live.Ask, say: live.Say) -> bool:
    say(f"\n=== Round {number}: {plan.first}, then {plan.second} ===")
    for name in (plan.first, plan.second):
        item = PROVIDERS[name]
        say(f"{name}: {item.model.name} at {item.host}")
        say(f"  Your key must not be chargeable: {live.NO_CHARGE[name]}.")
        question = f"Did you check that the {name} key cannot be charged? Type yes: "
        if ask(question) != "yes":
            return False
    say(f"\n1. One real request to {plan.first}, exactly as it is sent:")
    say(json.dumps(live.BODIES[plan.first](live.first_request(plan.first)), indent=2))
    say(
        f"2. The {plan.simulated} failure of {plan.first} is SIMULATED on this computer. "
        "Nothing is sent."
    )
    say(
        f"3. One real request to {plan.second}. It repeats the texts above, and adds the "
        f"tool call from {plan.first} and this made-up result:\n  {live.RESULT}"
    )
    say("A real failure ends the test. Nothing real is tried again.")
    return ask(f"Send to {plan.first} and {plan.second} now? Type send: ") == "send"


def tell(result: dict[str, object], say: live.Say) -> None:
    """Show each step, with the simulated ones marked, and no text."""
    job = result["job"]
    assert isinstance(job, dict)
    for step in job["steps"]:
        mark = {"simulated": " (SIMULATED)", "not_sent": " (NOT SENT)"}.get(
            step["sent"], ""
        )
        problem = f"{step['problem']}, " if step["problem"] else ""
        say(f"  {step['provider']}: {problem}{step['action']}{mark}")
        if step["above_estimate"]:
            say(
                f"  Tell Claude: {step['input_tokens']} real input tokens were more than "
                f"the estimate of {step['estimated_input_tokens']}."
            )
    if result["problem"]:
        say(f"  {result['problem']}")
    if job["reason"]:
        say(f"  {job['ending']}: {job['reason']}")
    say(f"  Final model: {job['final_model'] or 'none'}")


def code_hashes() -> dict[str, str]:
    files = [Path(live.ROOT / "src/reproproof/ai_failover.py"), Path(__file__)]
    return live.code_hashes() | {
        file.name: hashlib.sha256(file.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        for file in files
    }


def main(
    arguments: Sequence[str] | None = None,
    *,
    ask: live.Ask = input,
    say: live.Say = print,
    sender: Sender = https_post,
    wait: Callable[[float], None] | None = None,
) -> int:
    parser = live.Parser(description=__doc__)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--records", type=Path, default=live.RECORDS)
    options = parser.parse_args(arguments)
    try:
        file = read_key_file(options.key_file, ORDER)
    except KeyFileError as error:
        say(f"Nothing was sent. {error}.")
        return 2
    keys = file.keys
    ask, say = live.without_keys(keys, ask, say)
    live.show_keys(file, say)
    if keys.found_in(str(options.records)):
        say("Nothing was sent. The name of the records folder holds one of your keys.")
        return 2
    now = datetime.now(UTC)
    results: list[dict[str, object]] = []
    record: dict[str, object] = {
        "date": now.isoformat(timespec="seconds"),
        "test": "switching, with simulated failures",
        "code_sha256": code_hashes(),
        "rounds": results,
    }
    if any(live.shows_a_key(name, keys) for name in ORDER):
        say("Nothing was sent. One of your keys is part of the request to a provider.")
        return 2
    path: Path | None = None
    for number, plan in enumerate(ROUNDS, 1):
        try:
            allowed = may_run(number, plan, ask, say)
        except (EOFError, KeyboardInterrupt):
            allowed = False
        if not allowed:
            say("Ended here. Nothing was sent in this round.")
            break
        # Before sending, so that no attempt can go unrecorded.
        if path is None:
            path = live.new_record(options.records, f"failover-{now:%Y%m%dT%H%M%SZ}")
        live.save({**record, "unfinished": number}, keys, path)
        results.append(run_round(plan, keys, sender, wait))
        live.save(record, keys, path)
        passed = results[-1]["success"]
        say(f"Round {number}: {'passed' if passed else 'did not pass'}")
        tell(results[-1], say)
        if not passed:
            say("The test ends here.")
            break
    if path is None:
        return 2
    say(f"\nSaved, without any text or key: {path}")
    done = len(results) == len(ROUNDS) and all(item["success"] for item in results)
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
