"""Run one real AI repair for gate G3, with a simulated rate limit in the middle.

Only the user runs this:

    python scripts/run_g3_live.py --key-file <key file> --output-dir <new folder>

It starts the normal `repair --strategy ai` command on one approved case. Gemini answers
for real until it has the list of versions. Its next two requests are not sent: this
script answers them with a made-up HTTP 429. Then the product itself switches to Groq,
for real. The product has no switch for this. The saved record holds no text or key.
"""

import hashlib
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from reproproof import cli
from reproproof.ai_failover import AiJob, Breaker, Ending, Mode, providers_for
from reproproof.ai_http import Answer, Sender, Target, https_post
from reproproof.ai_keys import KeyFileError, read_key_file
from reproproof.ai_provider import (
    ApiKey,
    AssistantMessage,
    ErrorKind,
    KeyRing,
    Message,
    Reply,
    Request,
    ToolCall,
    ToolResults,
)
from reproproof.ai_settings import PROVIDERS
from reproproof.ai_tools import LIST_VERSIONS, SUGGEST_FIX
from reproproof.environment import CommandExecutor
from reproproof.job_output import JobReport, tool_digest
from reproproof.jobs import JobInputError, JobService
from reproproof.python_index import INDEX_TIMEOUT, IndexClient, PyPIClient, Release
from scripts import run_ai_live as live

CASE = "py-psutil-arm64-repair"
FIRST, SECOND = "gemini", "groq"
SIMULATED = Answer(429, {}, b'{"error": {"code": 429, "message": "simulated"}}')
HOSTS = {item.host: name for name, item in PROVIDERS.items()}
# The name and the arguments of one tool call.
CallKey = tuple[str, str]


def _key(call: ToolCall) -> CallKey:
    return call.name, json.dumps(call.arguments, sort_keys=True)


class CountingIndex:
    """Pass every question on, and note when it was asked."""

    def __init__(self, index: IndexClient, board: "Board") -> None:
        self._index, self._board = index, board

    def releases(
        self, package: str, *, timeout: float = INDEX_TIMEOUT
    ) -> tuple[Release, ...]:
        self._board.index_requests.append(
            {"package": package, "ai_requests_before": self._board.requests}
        )
        return self._index.releases(package, timeout=timeout)


class WatchedJob(AiJob):
    """The normal AI requests of one job. It only shows each conversation to the board."""

    board: "Board"

    def ask(self, request: Request) -> Reply | Ending:
        self.board.question(request.messages)
        answer = super().ask(request)
        if isinstance(answer, Reply):
            self.board.reply(answer)
        return answer


class Board:
    """Send the real requests, simulate two answers, and note what happened."""

    def __init__(
        self,
        confirmed: KeyRing,
        sender: Sender,
        before_sending: Callable[[], None],
        wait: Callable[[float], None] | None = None,
    ) -> None:
        # The keys whose accounts the user has checked.
        self._confirmed = confirmed
        self._sender, self._before_sending, self._wait = sender, before_sending, wait
        self.job: WatchedJob | None = None
        self.index_requests: list[dict[str, object]] = []
        # Whether each request was real, and how it ended. By its place in the usage.
        self.sent: dict[int, tuple[str, str, int | None]] = {}
        # Every tool call with a good result in the conversation of the last question.
        self._finished: dict[CallKey, str] = {}
        # The calls there that were only refused, so no work was done for them.
        self._refused: set[CallKey] = set()
        # The same, fixed at the first simulated failure. All of it is Gemini's work.
        self.saved: dict[CallKey, str] | None = None
        # Whether the first real request to Groq held each saved result.
        self.handed_over: list[dict[str, str]] | None = None
        self.repeats: dict[str, tuple[CallKey, str]] = {}
        # Later calls that repeat one of Gemini's refused calls. Only counted.
        self.refused_repeats: list[str] = []
        self._saved_refused: frozenset[CallKey] = frozenset()

    @property
    def requests(self) -> int:
        return self.job.usage.requests if self.job else 0

    def start(
        self,
        keys: KeyRing,
        seconds: float,
        now: Callable[[], float],
        wait: Callable[[float], None],
    ) -> AiJob:
        """Start the AI as the product does. Only the sender is another one."""
        if not _same_keys(keys, self._confirmed):
            # The command reads the key file again, after the user's answers.
            raise JobInputError("The key file has changed since your answers")
        self.job = WatchedJob(
            providers_for(keys, sender=self.send),
            Breaker(),
            mode=Mode.SWITCHING,
            seconds=seconds,
            now=now,
            sleep=self._wait or wait,
        )
        self.job.board = self
        return self.job

    def question(self, messages: Sequence[Message]) -> None:
        calls: dict[str, CallKey] = {}
        self._finished, self._refused = {}, set()
        for message in messages:
            if isinstance(message, AssistantMessage):
                calls |= {call.id: _key(call) for call in message.calls}
            elif isinstance(message, ToolResults):
                for result in message.results:
                    if result.is_error:
                        self._refused.add(calls[result.call_id])
                    else:
                        self._finished[calls[result.call_id]] = result.content
                    if result.call_id in self.repeats:
                        self._compare(result.call_id, result.content, result.is_error)

    def _compare(self, call_id: str, content: str, is_error: bool) -> None:
        assert self.saved is not None
        key, _ = self.repeats[call_id]
        same = not is_error and content == self.saved[key]
        self.repeats[call_id] = key, "yes" if same else "no"

    def reply(self, reply: Reply) -> None:
        if self.saved is None or reply.requested.provider == FIRST:
            return
        for call in reply.message.calls:
            if _key(call) in self.saved:
                self.repeats[call.id] = _key(call), "not_seen"
            elif _key(call) in self._saved_refused:
                self.refused_repeats.append(call.name)

    def send(self, target: Target, key: ApiKey, body: bytes, timeout: float) -> Answer:
        name, number = HOSTS[target.host], self.requests - 1
        if name == FIRST and self.saved is None:
            tools = {tool for tool, _ in self._finished}
            if LIST_VERSIONS.name in tools:
                self.saved = dict(self._finished)
                self._saved_refused = frozenset(self._refused)
        if name == FIRST and self.saved is not None:
            self.sent[number] = "simulated", "answered", SIMULATED.status
            return SIMULATED
        self._before_sending()
        if name == SECOND and self.saved is not None and self.handed_over is None:
            self.handed_over = _included(self.saved, json.loads(body))
        self.sent[number] = "real", "interrupted", None
        try:
            answer = self._sender(target, key, body, timeout)
        except Exception:
            self.sent[number] = "real", "no_answer", None
            raise
        if answer.lost is not None:
            # Only a part arrived. The adapter searches it for keys and then fails.
            self.sent[number] = "real", "no_answer", None
            return answer
        self.sent[number] = "real", "answered", answer.status
        return answer


def _same_keys(first: KeyRing, second: KeyRing) -> bool:
    return set(first.providers) == set(second.providers) and all(
        first.key(name).reveal() == second.key(name).reveal()
        for name in first.providers
    )


def _included(saved: Mapping[CallKey, str], body: Any) -> list[dict[str, str]]:
    """Say for each saved result whether this request to Groq holds it."""
    held = {
        (item.get("name"), item.get("content"))
        for item in body["messages"]
        if item["role"] == "tool"
    }
    return [
        {"tool": tool, "included": "yes" if (tool, content) in held else "no"}
        for (tool, _), content in saved.items()
    ]


# What the record says. `judge` reads only the record, so a test can repeat it.


def facts(board: Board, report: JobReport | None) -> dict[str, Any]:
    """Return what happened, without any text, argument, call ID or key."""
    job = board.job
    steps = {item.request: item for item in job.steps} if job else {}
    requests = []
    for number, item in enumerate(job.usage.records if job else ()):
        sent, ended, status = board.sent.get(number, ("not_sent", "not_sent", None))
        step = steps.get(number)
        requests.append(
            {
                "provider": item.requested.provider,
                "model": item.requested.name,
                "sent": sent,
                "ended": ended,
                "http_status": status,
                "outcome": item.outcome,
                "action": step.action if step else None,
                "wait_seconds": step.wait_seconds if step else None,
                "tools_called": list(item.called),
                "input_tokens": item.input_tokens,
                "above_estimate": step.record()["above_estimate"] if step else None,
            }
        )
    return {
        "requests": requests,
        "first_groq_request_holds": board.handed_over or [],
        "repeated_calls": len(board.repeats),
        "repeats": [
            {"tool": tool, "same_answer": same}
            for (tool, _), same in board.repeats.values()
        ],
        "repeats_of_refused_calls": list(board.refused_repeats),
        "index_requests": board.index_requests,
        "report": None if report is None else _report_facts(report),
    }


def _report_facts(report: JobReport) -> dict[str, Any]:
    ai = report.ai
    return {
        "outcome": report.outcome,
        "repair_validation": report.repair_validation,
        "search_status": report.search.status if report.search else None,
        "strategy": report.strategy,
        "ai_chosen": [item.model_dump() for item in ai.chosen] if ai else [],
        "ai_switched": ai.switched if ai else None,
        "ai_tried_providers": list(ai.tried_providers) if ai else [],
        "ai_requests": ai.requests if ai else 0,
        "ai_tokens": ai.tokens if ai else 0,
        "ai_tool_calls": ai.tool_calls if ai else 0,
        "runs": [
            {"label": item.label, "state": item.state.value} for item in report.attempts
        ],
        "elapsed_seconds": report.elapsed_seconds,
        "image_digest": report.image_digest,
    }


def judge(record: Mapping[str, Any]) -> dict[str, bool]:
    """Check each point of the gate that this run can show. See docs/gates/g3.md."""
    requests, report = record["requests"], record["report"] or {}
    accepted = [item for item in requests if item["outcome"] == "accepted"]
    simulated = [item for item in requests if item["sent"] == "simulated"]
    held = record["first_groq_request_holds"]
    asked = [item["package"] for item in record["index_requests"]]
    runs = [item["label"] for item in report.get("runs", ())]
    chosen = report.get("ai_chosen", ())
    return {
        "repaired_with_full_validation": (
            report.get("outcome") == "repaired"
            and report["repair_validation"] == "full"
            and report["search_status"] == "verified"
            and report["strategy"] == "ai"
        ),
        "ai_used_the_tools": {LIST_VERSIONS.name, SUGGEST_FIX.name}
        <= {tool for item in accepted for tool in item["tools_called"]},
        "rate_limit_simulated_twice": [
            (item["provider"], item["outcome"], item["action"]) for item in simulated
        ]
        == [(FIRST, "rate_limited", "retry"), (FIRST, "rate_limited", "switch")],
        "groq_finished_the_job": (
            bool(chosen)
            and all(item["provider"] == SECOND for item in chosen)
            and report["ai_switched"] is True
            and report["ai_tried_providers"] == [FIRST, SECOND]
            and accepted[-1]["provider"] == SECOND
            and all(item["sent"] == "real" for item in accepted)
        ),
        "groq_got_the_finished_work": (
            LIST_VERSIONS.name in {item["tool"] for item in held}
            and all(item["included"] == "yes" for item in held)
        ),
        # A repeated call is allowed only with the saved answer.
        "repeats_used_the_saved_answer": (
            record["repeated_calls"] == len(record["repeats"])
            and all(item["same_answer"] == "yes" for item in record["repeats"])
        ),
        "index_asked_once_for_each_package": (
            bool(asked) and len(asked) == len(set(asked))
        ),
        "one_baseline": runs.count("baseline") == 1,
        "no_payment_demand": all(
            item["outcome"] != ErrorKind.PAYMENT_REQUIRED.value for item in requests
        ),
        "accounts_checked_before": {
            item["provider"] for item in requests if item["sent"] == "real"
        }
        <= set(record["accounts_checked"]),
    }


def real_failures(record: Mapping[str, Any]) -> list[str]:
    """Name the provider of each real request that got no usable reply.

    A bad reply with HTTP 200, such as one from another model, is a failure as well. A
    request that the user stopped, or that reached a limit of the job, is not.
    """
    return [
        item["provider"]
        for item in record["requests"]
        if item["sent"] == "real" and item["outcome"] in set(ErrorKind)
    ]


def result_of(record: Mapping[str, Any]) -> str:
    if real_failures(record):
        # It does not use up an attempt, and it can never pass either.
        return "real_failure"
    return "passed" if all(judge(record).values()) else "not_passed"


# The run


def may_run(providers: Sequence[str], ask: live.Ask, say: live.Say) -> bool:
    say(f"\nCase: {CASE}. This starts the normal command: repair --strategy ai.")
    say(f"1. {FIRST} answers for real until it has the list of versions.")
    say(
        f"2. The next two requests to {FIRST} are NOT sent. Their HTTP 429 is SIMULATED."
    )
    say(f"3. The product switches to {SECOND}, for real.")
    say("The normal limit holds: 8 requests, with the simulated ones.")
    say(
        "This script never starts again by itself. A real failure is kept in the record."
    )
    for name in providers:
        say(f"\n{name}: your key must not be chargeable: {live.NO_CHARGE[name]}.")
        question = f"Did you check today that the {name} key cannot be charged? "
        if ask(f"{question}Type yes: ") != "yes":
            return False
    return ask("\nStart now? The command then shows its own notice. Type run: ") == (
        "run"
    )


def run_command(service: JobService, options: Sequence[str]) -> int:
    """Start the normal command. It ends with SystemExit."""
    try:
        cli.app(list(options), obj=service)
    except SystemExit as ending:
        return ending.code if isinstance(ending.code, int) else 1
    except KeyboardInterrupt:
        return 130
    return 0


def tell(record: Mapping[str, Any], say: live.Say) -> None:
    say("\nRequests:")
    for item in record["requests"]:
        tools = ", ".join(item["tools_called"]) or "no tool"
        say(
            f"  {item['provider']}: {item['sent'].upper()}, {item['outcome']}, "
            f"{item['action']}, {tools}"
        )
        if item["above_estimate"]:
            say("  Tell Claude: more real input tokens than the estimate.")
    for name, good in record["checks"].items():
        say(f"  {'yes' if good else 'NO '} {name}")
    say(f"Repeated tool calls: {record['repeated_calls']}")
    say(f"Repeats of refused calls: {len(record['repeats_of_refused_calls'])}")
    if record["result"] == "real_failure":
        say(f"Real failure of: {', '.join(real_failures(record))}.")
        say("Keep the record and tell Claude. Start again only if you decide to.")
    say(f"Result: {record['result']}")


def main(
    arguments: Sequence[str] | None = None,
    *,
    ask: live.Ask = input,
    say: live.Say = print,
    sender: Sender = https_post,
    index: IndexClient | None = None,
    executor: CommandExecutor | None = None,
    wait: Callable[[float], None] | None = None,
) -> int:
    parser = live.Parser(description=__doc__)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--records", type=Path, default=live.RECORDS)
    options = parser.parse_args(arguments)
    try:
        file = read_key_file(options.key_file, (FIRST, SECOND))
    except KeyFileError as error:
        say(f"Nothing was sent. {error}.")
        return 2
    keys = file.keys
    ask, say = live.without_keys(keys, ask, say)
    live.show_keys(file, say)
    if any(keys.found_in(str(item)) for item in (options.records, options.output_dir)):
        say("Nothing was sent. The name of a folder holds one of your keys.")
        return 2
    checked = [name for name in PROVIDERS if name in keys.providers]
    try:
        allowed = may_run(checked, ask, say)
    except (EOFError, KeyboardInterrupt):
        allowed = False
    if not allowed:
        say("Ended here. Nothing was sent.")
        return 2
    now = datetime.now(UTC)
    record: dict[str, Any] = {
        "date": now.isoformat(timespec="seconds"),
        "test": "gate G3: one real AI repair with a simulated rate limit",
        "case": CASE,
        "accounts_checked": checked,
        "tool_sha256": tool_digest(),
        "script_sha256": hashlib.sha256(
            Path(__file__).read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest(),
    }
    paths: list[Path] = []

    def before_sending() -> None:
        # Before the first real request, so that no attempt can go unrecorded.
        if not paths:
            name = f"g3-{now:%Y%m%dT%H%M%SZ}"
            paths.append(live.new_record(options.records, name))
            live.save({**record, "result": "unfinished"}, keys, paths[0])

    board = Board(keys, sender, before_sending, wait)
    service = JobService(
        executor=executor,
        index=CountingIndex(PyPIClient() if index is None else index, board),
        start_ai=board.start,
    )
    code = run_command(
        service,
        (
            *(
                "repair",
                "--case",
                str(live.ROOT / f"benchmarks/cases/{CASE}/case.json"),
            ),
            *("--strategy", "ai", "--key-file", str(options.key_file)),
            *("--output-dir", str(options.output_dir)),
        ),
    )
    if not paths:
        say("Nothing was sent to a provider, so there is no record.")
        return 2
    file_path = options.output_dir / "report.json"
    raw = file_path.read_bytes() if file_path.is_file() else None
    record |= {
        "exit_code": code,
        "report_sha256": None if raw is None else hashlib.sha256(raw).hexdigest(),
        **facts(board, None if raw is None else JobReport.model_validate_json(raw)),
    }
    record |= {"checks": judge(record), "result": result_of(record)}
    record["uses_up_an_attempt"] = record["result"] != "real_failure"
    live.save(record, keys, paths[0])
    tell(record, say)
    say(f"\nSaved, without any text or key: {paths[0]}")
    return 0 if record["result"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
