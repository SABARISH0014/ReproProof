"""Measure request and token costs for a synthetic repair tool loop."""

import argparse
import json
import math
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median
from typing import Any, cast

from google import genai
from google.genai import types
from groq import Groq
from groq.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import probe_ai

MODELS = {"gemini": "gemini-3.5-flash-lite", "groq": "openai/gpt-oss-120b"}
DEFAULT_RPM = {"gemini": 8, "groq": 20}
FREE_LIMITS = {
    "gemini": {"rpm": 15, "tpm": 250_000, "rpd": 500},
    "groq": {"rpm": 30, "tpm": 8_000, "rpd": 1_000, "tpd": 200_000},
}
JOBS = 144
DAYS = 3
TOOL_FIELDS = {
    "read_manifest": None,
    "search_versions": "package",
    "propose_edit": "new_requirement",
}
Turn = Callable[["MeasuredRequest"], bool]


@dataclass
class MeasuredRequest(probe_ai.Request):
    total_tokens: int | None = None


@dataclass(frozen=True)
class Settings:
    provider: str
    model: str
    loops: int
    rpm: int
    max_calls: int


def tool_schema(field: str | None) -> dict[str, object]:
    return {
        "type": "object",
        "properties": {field: {"type": "string"}} if field else {},
        "required": [field] if field else [],
    }


def tool_result(name: str | None, arguments: object, package: str) -> dict[str, object]:
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    if not isinstance(arguments, dict):
        raise probe_ai.InvalidToolResponse
    if name == "read_manifest":
        return {"requirements": [f"{package}==2.0.0"]}
    if name == "search_versions" and arguments.get("package") == package:
        return {
            "versions": [
                {"version": "2.0.0", "wheel": False},
                {"version": "1.9.0", "wheel": True},
            ]
        }
    if name == "propose_edit":
        requirement = arguments.get("new_requirement")
        if isinstance(requirement, str) and requirement.strip():
            return {"received": True}
    raise probe_ai.InvalidToolResponse


def gemini_turn(client: genai.Client, model: str, package: str, prompt: str) -> Turn:
    history = [types.Content(role="user", parts=[types.Part.from_text(text=prompt)])]
    config = types.GenerateContentConfig(
        tools=[
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration(
                        name=name, parameters_json_schema=tool_schema(field)
                    )
                    for name, field in TOOL_FIELDS.items()
                ]
            )
        ],
        tool_config=types.ToolConfig(
            function_calling_config=types.FunctionCallingConfig(
                mode=types.FunctionCallingConfigMode.ANY,
            )
        ),
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )

    def send(request: MeasuredRequest) -> bool:
        response = client.models.generate_content(
            model=model, contents=history.copy(), config=config
        )
        if usage := response.usage_metadata:
            request.input_tokens = getattr(usage, "prompt_token_count", None)
            request.output_tokens = getattr(usage, "candidates_token_count", None)
            request.total_tokens = getattr(usage, "total_token_count", None)
        calls = response.function_calls or []
        content = response.candidates[0].content if response.candidates else None
        if not calls or content is None:
            raise probe_ai.InvalidToolResponse
        results = []
        for call in calls:
            result = tool_result(call.name, call.args or {}, package)
            if call.name == "propose_edit":
                return True
            assert call.name is not None
            results.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        name=call.name,
                        id=call.id,
                        response=result,
                    )
                )
            )
        history.extend([content, types.Content(role="user", parts=results)])
        return False

    return send


def groq_turn(client: Groq, model: str, package: str, prompt: str) -> Turn:
    history: list[ChatCompletionMessageParam] = [{"role": "user", "content": prompt}]
    tools: list[ChatCompletionToolParam] = [
        {
            "type": "function",
            "function": {"name": name, "parameters": tool_schema(field)},
        }
        for name, field in TOOL_FIELDS.items()
    ]

    def send(request: MeasuredRequest) -> bool:
        raw = client.chat.completions.with_raw_response.create(
            model=model, messages=history.copy(), tools=tools, tool_choice="required"
        )
        request.http_status = raw.status_code
        response = raw.parse()
        if usage := response.usage:
            request.input_tokens = getattr(usage, "prompt_tokens", None)
            request.output_tokens = getattr(usage, "completion_tokens", None)
            request.total_tokens = getattr(usage, "total_tokens", None)
        message = response.choices[0].message if response.choices else None
        if not message or not message.tool_calls:
            raise probe_ai.InvalidToolResponse
        replies: list[ChatCompletionMessageParam] = []
        calls = []
        for call in message.tool_calls:
            if call.type != "function" or not call.id:
                raise probe_ai.InvalidToolResponse
            result = tool_result(call.function.name, call.function.arguments, package)
            if call.function.name == "propose_edit":
                return True
            calls.append(
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
            )
            replies.append(
                {"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)}
            )
        history.append(
            cast(
                ChatCompletionMessageParam,
                {
                    "role": "assistant",
                    "content": message.content,
                    "tool_calls": calls,
                },
            )
        )
        history.extend(replies)
        return False

    return send


def quota_hint(
    error: Exception, request: MeasuredRequest
) -> tuple[str | None, float | None]:
    # Inspect diagnostics locally. Only the normalized window and numeric delay are reported.
    message = re.sub(r"[^a-z]", "", str(error).lower())
    window = next((unit for unit in ("day", "minute") if f"per{unit}" in message), None)
    retry = request.rate_limit_headers.get("retry-after", "")
    if re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6})?", retry):
        return window, float(retry)
    match = re.search(
        r"retry in ([0-9]{1,6}(?:\.[0-9]{1,6})?)s", str(error), re.IGNORECASE
    )
    return window, float(match[1]) if match else None


def measure(
    settings: Settings, client: genai.Client | Groq, evidence: probe_ai.Evidence
) -> dict[str, Any]:
    calls: list[dict[str, Any]] = []
    completed: list[list[dict[str, Any]]] = []
    failures = 0
    next_start = 0.0
    stop = "loops_finished"
    for loop in range(1, settings.loops + 1):
        package = f"synthetic-wheel-demo-{loop:03d}"
        prompt = (
            f"Repair a wheel-only Python 3.12 install on linux ppc64le. "
            f"Failure: No matching distribution found for {package}==2.0.0. "
            f"Read the manifest, search versions for {package}, then propose one requirement "
            "that has a compatible wheel. Use the tools and do not edit anything directly."
        )
        turn = (
            gemini_turn(cast(genai.Client, client), settings.model, package, prompt)
            if settings.provider == "gemini"
            else groq_turn(cast(Groq, client), settings.model, package, prompt)
        )
        loop_calls: list[dict[str, Any]] = []
        retries = 0
        for index in range(1, 7):
            if len(calls) >= settings.max_calls:
                stop = "max_calls"
                break
            if (wait := next_start - time.monotonic()) > 0:
                time.sleep(wait)
            next_start = time.monotonic() + 60 / settings.rpm
            request = MeasuredRequest()
            finished = False
            window, retry_after = None, None
            try:
                with evidence.request(request):
                    finished = turn(request)
            except Exception as error:  # noqa: BLE001
                failures += 1
                if request.http_status == 429:
                    window, retry_after = quota_hint(error, request)
            else:
                failures = 0
            record = {
                "provider": settings.provider,
                "model": settings.model,
                "loop_index": loop,
                "call_index": index,
                "latency_seconds": request.latency_ms / 1000,
                "prompt_tokens": request.input_tokens,
                "completion_tokens": request.output_tokens,
                "total_tokens": request.total_tokens,
                "http_status": request.http_status,
                "status_class": request.error_type or "ok",
                "retry_after_seconds": retry_after,
                "quota_window": window,
            }
            calls.append(record)
            loop_calls.append(record)
            if window == "day":
                stop = "daily_quota"
                break
            if failures >= 2:
                stop = "consecutive_failures"
                break
            if finished:
                completed.append(loop_calls)
                break
            if request.error_type:
                if window != "minute" or retries >= 2:
                    break
                retries += 1
                next_start = max(next_start, time.monotonic() + (retry_after or 60))
        if stop != "loops_finished":
            break
    return summarize(settings, calls, completed, stop)


def compare(value: float | None, limit: int) -> dict[str, object]:
    status = (
        None
        if value is None
        else "exceeded"
        if value > limit
        else "tight"
        if value > 0.8 * limit
        else "ok"
    )
    return {"projected": value, "limit": limit, "status": status}


def percentile95(values: list[float]) -> float | None:
    return sorted(values)[math.ceil(0.95 * len(values)) - 1] if values else None


def summarize(
    settings: Settings,
    calls: list[dict[str, Any]],
    completed: list[list[dict[str, Any]]],
    stop: str,
) -> dict[str, Any]:
    latencies = [call["latency_seconds"] for call in calls]
    totals = [
        call["total_tokens"] for call in calls if call["total_tokens"] is not None
    ]
    complete_calls = [call for loop in completed for call in loop]
    mean_calls = len(complete_calls) / len(completed) if completed else None

    def loop_tokens(field: str) -> float | None:
        if not completed or any(call[field] is None for call in complete_calls):
            return None
        return sum(call[field] for call in complete_calls) / len(completed)

    mean_tokens = loop_tokens("total_tokens")
    projected_calls = JOBS * mean_calls if mean_calls is not None else None
    projected_tokens = JOBS * mean_tokens if mean_tokens is not None else None
    interval = (
        max(60 / settings.rpm, mean(latencies)) if latencies else 60 / settings.rpm
    )
    effective_rpm = 60 / interval
    tpm_tokens = (
        loop_tokens("prompt_tokens") if settings.provider == "gemini" else mean_tokens
    )
    amounts = {
        "rpm": effective_rpm,
        "tpm": tpm_tokens / mean_calls * effective_rpm
        if tpm_tokens is not None and mean_calls
        else None,
        "rpd": projected_calls / DAYS if projected_calls is not None else None,
        "tpd": projected_tokens / DAYS if projected_tokens is not None else None,
    }
    return {
        "provider": settings.provider,
        "model": settings.model,
        "allowed_rpm": settings.rpm,
        "calls": calls,
        "calls_made": len(calls),
        "loops_completed": len(completed),
        "median_latency_seconds": median(latencies) if latencies else None,
        "p95_latency_seconds": percentile95(latencies),
        "median_tokens_per_call": median(totals) if totals else None,
        "p95_tokens_per_call": percentile95(totals),
        "calls_without_total_tokens": len(calls) - len(totals),
        "mean_calls_per_loop": mean_calls,
        "mean_tokens_per_loop": mean_tokens,
        "429_count": sum(call["http_status"] == 429 for call in calls),
        "stop_reason": stop,
        "projections": {
            "jobs": JOBS,
            "days": DAYS,
            "minimum_wall_clock_hours": projected_calls * interval / 3600
            if projected_calls is not None
            else None,
            "plan": {
                "calls": compare(projected_calls, 720),
                "tokens": compare(projected_tokens, 1_728_000),
                "calls_per_day": compare(amounts["rpd"], 360),
                "tokens_per_day": compare(amounts["tpd"], 864_000),
            },
            "free_limits": {
                key: compare(amounts[key], cap)
                for key, cap in FREE_LIMITS[settings.provider].items()
            },
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, choices=MODELS)
    parser.add_argument("--loops", type=int, default=12)
    parser.add_argument("--max-rpm", type=int)
    parser.add_argument("--max-calls", type=int, default=80)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    rpm = DEFAULT_RPM[args.provider] if args.max_rpm is None else args.max_rpm
    if (
        not 0 < rpm <= FREE_LIMITS[args.provider]["rpm"]
        or min(args.loops, args.max_calls) < 1
    ):
        parser.error("Use positive limits and an RPM within the provider's free limit.")
    probe_ai.load_environment()
    model = MODELS[args.provider]
    key, configured_model = probe_ai.provider_settings(args.provider, model)
    settings = Settings(args.provider, model, args.loops, rpm, args.max_calls)
    evidence = probe_ai.Evidence(args.provider, model)
    if configured_model != model or not key:
        report = summarize(
            settings,
            [],
            [],
            "unsupported_model" if configured_model != model else "missing_key",
        )
    else:
        report = summarize(settings, [], [], "client_error")
        try:
            if args.provider == "gemini":
                with probe_ai.gemini_client(key, evidence) as client:
                    report = measure(settings, client, evidence)
            else:
                with probe_ai.groq_client(key) as groq:
                    report = measure(settings, groq, evidence)
        except Exception:  # noqa: BLE001
            report["stop_reason"] = "client_error"
    path = (
        args.out
        or probe_ai.ROOT / "docs" / "evidence" / f"throughput_{args.provider}.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(
        f"{settings.provider}: {report['calls_made']} calls, {report['loops_completed']} completed loops, "
        f"{report['calls_without_total_tokens']} calls without total tokens, {report['stop_reason']}."
    )
    return int(not report["loops_completed"])


if __name__ == "__main__":
    raise SystemExit(main())
