"""Probe free-tier APIs with a local, deterministic tool result."""

import argparse
import json
import logging
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from time import perf_counter
from unittest.mock import Mock

import httpx
import httpx2
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from groq import APITimeoutError, Groq, RateLimitError
from groq.types.chat import (
    ChatCompletion,
    ChatCompletionMessage,
    ChatCompletionMessageParam,
    ChatCompletionToolParam,
)
from rich.console import Console
from rich.table import Table

ROOT = Path(__file__).resolve().parents[1]
PROVIDER_ENV = {
    "gemini": ("GOOGLE_API_KEY", "GEMINI_MODEL"),
    "groq": ("GROQ_API_KEY", "GROQ_MODEL"),
}
TOOL_NAME = "get_package_info"
DESCRIPTION = "Look up a package by name and ecosystem."
PARAMETERS: dict[str, object] = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "ecosystem": {"type": "string"}},
    "required": ["name", "ecosystem"],
}
PROMPT = "Call get_package_info for numpy on pypi, then summarize the tool result."
EXPECTED_ARGUMENTS = {"name": "numpy", "ecosystem": "pypi"}
OPENROUTER_API = "https://openrouter.ai/api/v1"
OPENROUTER_DEFAULT_MODEL = "openrouter/free"
PACKAGE_TOOL: ChatCompletionToolParam = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": DESCRIPTION,
        "parameters": PARAMETERS,
    },
}


class InvalidToolResponse(ValueError):
    pass


def parse_arguments(
    name: str | None, arguments: object
) -> tuple[dict[str, str], str | None]:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            raise InvalidToolResponse("Malformed tool arguments") from None
    if name != TOOL_NAME or not isinstance(arguments, dict):
        raise InvalidToolResponse("Unexpected tool name or arguments")
    for key, expected in EXPECTED_ARGUMENTS.items():
        value = arguments.get(key)
        if not isinstance(value, str) or value.casefold() != expected:
            raise InvalidToolResponse("Unexpected tool arguments")
    warning = (
        "Normalized argument case or ignored extra keys"
        if arguments != EXPECTED_ARGUMENTS
        else None
    )
    return EXPECTED_ARGUMENTS.copy(), warning


def get_package_info(name: str, ecosystem: str) -> dict[str, str]:
    return {"name": name, "ecosystem": ecosystem, "source": "local probe fixture"}


def rate_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    return {
        name.lower(): value
        for name, value in (headers or {}).items()
        if name.lower().startswith(("x-ratelimit-", "ratelimit-"))
        or name.lower() in {"ratelimit", "ratelimit-policy", "retry-after"}
    }


@dataclass
class Request:
    latency_ms: float = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    http_status: int | None = None
    error_type: str | None = None
    rate_limit_headers: dict[str, str] = field(default_factory=dict)


@dataclass
class Evidence:
    provider: str
    model: str | None
    status: str = "failure"
    error_type: str | None = None
    requests: list[Request] = field(default_factory=list)
    tool_arguments: dict[str, str] | None = None
    warning: str | None = None
    final_answer_received: bool = False
    simulated: bool = False

    @contextmanager
    def request(self, details: Request | None = None) -> Iterator[Request]:
        request = details if details is not None else Request()
        self.requests.append(request)
        started = perf_counter()
        try:
            yield request
        except Exception as error:
            request.error_type = type(error).__name__
            response = getattr(error, "response", None)
            status = getattr(error, "status_code", getattr(error, "code", None))
            if isinstance(status, int):
                request.http_status = status
            request.rate_limit_headers.update(
                rate_headers(getattr(response, "headers", None))
            )
            raise
        finally:
            request.latency_ms = round((perf_counter() - started) * 1000, 2)

    def record(self, redact: Callable[[str], str] = str) -> dict[str, object]:
        record = asdict(self)
        record["model"] = redact(self.model) if self.model else None
        for request in record["requests"]:
            request["rate_limit_headers"] = {
                redact(name): redact(value)
                for name, value in request["rate_limit_headers"].items()
            }
        return {
            **record,
            "success": self.status == "success",
            "request_count": len(self.requests),
        }


@dataclass
class OpenRouterRequest(Request):
    method: str | None = None
    endpoint: str | None = None
    actual_model: str | None = None
    finish_reason: str | None = None


@dataclass
class OpenRouterEvidence(Evidence):
    actual_model: str | None = None
    tool_name: str | None = None
    key_limits: dict[str, object] | None = None

    def record(self, redact: Callable[[str], str] = str) -> dict[str, object]:
        def redact_fields(value: object) -> object:
            if isinstance(value, str):
                return redact(value)
            if isinstance(value, dict):
                return {redact(key): redact_fields(item) for key, item in value.items()}
            if isinstance(value, list):
                return [redact_fields(item) for item in value]
            return value

        record = super().record()
        record["requested_model"] = self.model
        return {key: redact_fields(value) for key, value in record.items()}


def gemini_loop(client: genai.Client, model: str, evidence: Evidence) -> None:
    prompt = types.Content(role="user", parts=[types.Part.from_text(text=PROMPT)])
    tool = types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name=TOOL_NAME,
                description=DESCRIPTION,
                parameters_json_schema=PARAMETERS,
            )
        ]
    )

    def send(contents: list[types.Content], mode: str) -> types.GenerateContentResponse:
        config = types.GenerateContentConfig(
            tools=[tool],
            tool_config=types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(
                    mode=types.FunctionCallingConfigMode(mode)
                )
            ),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(
                disable=True
            ),
        )
        with evidence.request() as request:
            response = client.models.generate_content(
                model=model, contents=contents, config=config
            )
            if response.sdk_http_response:
                request.rate_limit_headers = rate_headers(
                    response.sdk_http_response.headers
                )
            if usage := response.usage_metadata:
                request.input_tokens = usage.prompt_token_count
                request.output_tokens = usage.candidates_token_count
        return response

    response = send([prompt], "ANY")
    calls = response.function_calls or []
    content = response.candidates[0].content if response.candidates else None
    if len(calls) != 1 or content is None:
        raise InvalidToolResponse("Expected a single Gemini function call")
    call = calls[0]
    evidence.tool_arguments, evidence.warning = parse_arguments(call.name, call.args)
    part = types.Part.from_function_response(
        name=TOOL_NAME, response=get_package_info(**evidence.tool_arguments)
    )
    if part.function_response:
        part.function_response.id = call.id
    final = send([prompt, content, types.Content(role="user", parts=[part])], "NONE")
    if final.function_calls or not (final.text or "").strip():
        raise InvalidToolResponse("Expected a final Gemini text answer")
    evidence.final_answer_received = True


def groq_loop(client: Groq, model: str, evidence: Evidence) -> None:
    messages: list[ChatCompletionMessageParam] = [{"role": "user", "content": PROMPT}]

    def send(choice: str) -> ChatCompletion:
        with evidence.request() as request:
            raw = client.chat.completions.with_raw_response.create(
                model=model,
                messages=messages.copy(),
                tools=[PACKAGE_TOOL],
                tool_choice="required" if choice == "required" else "none",
            )
            request.http_status = raw.status_code
            request.rate_limit_headers = rate_headers(raw.headers)
            response = raw.parse()
            if usage := response.usage:
                request.input_tokens = usage.prompt_tokens
                request.output_tokens = usage.completion_tokens
        return response

    first = send("required")
    message = first.choices[0].message if first.choices else None
    if not message or not message.tool_calls or len(message.tool_calls) != 1:
        raise InvalidToolResponse("Expected a single Groq tool call")
    call = message.tool_calls[0]
    if call.type != "function" or not call.id:
        raise InvalidToolResponse("Expected a Groq function call ID")
    function = call.function
    evidence.tool_arguments, evidence.warning = parse_arguments(
        function.name, function.arguments
    )
    messages.extend(
        [
            {
                "role": "assistant",
                "content": message.content,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": function.name,
                            "arguments": function.arguments,
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(get_package_info(**evidence.tool_arguments)),
            },
        ]
    )
    final = send("none")
    answer = final.choices[0].message if final.choices else None
    if not answer or answer.tool_calls or not (answer.content or "").strip():
        raise InvalidToolResponse("Expected a final Groq text answer")
    evidence.final_answer_received = True


def parse_openrouter_limits(data: dict[str, object]) -> dict[str, object]:
    # Select quota fields explicitly. The key label and account identifiers are irrelevant.
    fields = (
        "limit",
        "limit_remaining",
        "limit_reset",
        "is_free_tier",
        "include_byok_in_limit",
        "usage",
        "usage_daily",
        "usage_weekly",
        "usage_monthly",
        "byok_usage",
        "byok_usage_daily",
        "byok_usage_weekly",
        "byok_usage_monthly",
        "credits",
        "credits_remaining",
        "total_credits",
        "total_usage",
    )
    limits = {name: data.get(name) for name in fields}
    for name, keys in (
        ("free_model_daily_requests", ("used", "limit", "remaining")),
        ("rate_limit", ("interval", "requests")),
    ):
        values = data.get(name)
        limits[name] = (
            {key: values.get(key) for key in keys} if isinstance(values, dict) else None
        )
    return limits


def openrouter_loop(
    client: httpx.Client, model: str, evidence: OpenRouterEvidence
) -> None:
    def send(
        method: str, endpoint: str, payload: dict[str, object] | None = None
    ) -> object:
        details = OpenRouterRequest(method=method, endpoint=endpoint)
        with evidence.request(details):
            response = client.request(
                method, f"{OPENROUTER_API}{endpoint}", json=payload
            )
            details.http_status = response.status_code
            details.rate_limit_headers = rate_headers(response.headers)
            response.raise_for_status()
            data = response.json()
            if method == "GET":
                evidence.key_limits = parse_openrouter_limits(data["data"])
                return None

            details.actual_model = data.get("model")
            evidence.actual_model = evidence.actual_model or details.actual_model
            usage = data.get("usage") or {}
            details.input_tokens = usage.get("prompt_tokens")
            details.output_tokens = usage.get("completion_tokens")
            choices = data.get("choices") or []
            if not choices:
                raise InvalidToolResponse("Expected an OpenRouter choice")
            details.finish_reason = choices[0].get("finish_reason")
            return choices[0].get("message")

    send("GET", "/key")
    messages: list[object] = [{"role": "user", "content": PROMPT}]

    def complete(choice: str) -> object:
        return send(
            "POST",
            "/chat/completions",
            {
                "model": model,
                "messages": messages.copy(),
                "tools": [PACKAGE_TOOL],
                "tool_choice": choice,
            },
        )

    first = complete("required")
    message = ChatCompletionMessage.model_validate(first)
    if not message.tool_calls or len(message.tool_calls) != 1:
        raise InvalidToolResponse("Expected a single OpenRouter tool call")
    call = message.tool_calls[0]
    if call.type != "function" or not call.id:
        raise InvalidToolResponse("Expected an OpenRouter function call ID")
    evidence.tool_arguments, evidence.warning = parse_arguments(
        call.function.name, call.function.arguments
    )
    evidence.tool_name = call.function.name
    # Replay the assistant message intact, including any reasoning details for tool continuation.
    messages.extend(
        [
            first,
            {
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(get_package_info(**evidence.tool_arguments)),
            },
        ]
    )
    answer = ChatCompletionMessage.model_validate(complete("none"))
    if answer.tool_calls or not (answer.content or "").strip():
        raise InvalidToolResponse("Expected a final OpenRouter text answer")
    evidence.final_answer_received = True


def run_probe(evidence: Evidence, probe: Callable[[], None]) -> Evidence:
    try:
        probe()
    # Preserve evidence and allow later providers to run after a failure.
    except Exception as error:  # noqa: BLE001
        evidence.error_type = type(error).__name__
    else:
        evidence.status = "success"
    return evidence


def inject_failures(
    gemini_model: str | None,
    groq_model: str | None,
    openrouter_model: str = OPENROUTER_DEFAULT_MODEL,
) -> list[Evidence]:
    headers = {"Retry-After": "2", "X-RateLimit-Remaining-Requests": "0"}
    body = {"error": {"message": "Fixture rate limit"}}
    gemini_request = httpx2.Request("POST", "https://generativelanguage.googleapis.com")
    groq_request = httpx.Request("POST", "https://api.groq.com")
    gemini_errors = (
        errors.ClientError(
            429, body, httpx2.Response(429, headers=headers, request=gemini_request)
        ),
        httpx2.ReadTimeout("Fixture timeout", request=gemini_request),
    )
    groq_errors = (
        RateLimitError(
            "Fixture rate limit",
            body=body,
            response=httpx.Response(429, headers=headers, request=groq_request),
        ),
        APITimeoutError(request=groq_request),
    )
    reports = []
    for error in gemini_errors:
        evidence = Evidence("gemini", gemini_model, simulated=True)
        client = Mock(spec=genai.Client)
        client.models.generate_content.side_effect = error
        reports.append(
            run_probe(
                evidence,
                partial(gemini_loop, client, gemini_model or "fixture", evidence),
            )
        )
    for groq_error in groq_errors:
        evidence = Evidence("groq", groq_model, simulated=True)
        client = Mock(spec=Groq)
        client.chat.completions.with_raw_response.create.side_effect = groq_error
        reports.append(
            run_probe(
                evidence, partial(groq_loop, client, groq_model or "fixture", evidence)
            )
        )
    key_request = httpx.Request("GET", f"{OPENROUTER_API}/key")
    for outcome in (
        httpx.Response(429, headers=headers, request=key_request),
        httpx.ReadTimeout("Fixture timeout", request=key_request),
    ):
        router_evidence = OpenRouterEvidence(
            "openrouter", openrouter_model, simulated=True
        )
        client = Mock(spec=httpx.Client)
        if isinstance(outcome, httpx.Response):
            client.request.return_value = outcome
        else:
            client.request.side_effect = outcome
        reports.append(
            run_probe(
                router_evidence,
                partial(openrouter_loop, client, openrouter_model, router_evidence),
            )
        )
    return reports


def load_environment() -> None:
    logging.disable(logging.CRITICAL)
    load_dotenv(ROOT / ".env")


def provider_settings(
    provider: str, default: str | None = None
) -> tuple[str | None, str | None]:
    key_name, model_name = PROVIDER_ENV[provider]
    model = os.getenv(model_name)
    if default and (not model or model.startswith("CONFIRM_")):
        model = default
    return os.getenv(key_name), model


def gemini_client(key: str, evidence: Evidence) -> genai.Client:
    def capture_status(response: httpx.Response | httpx2.Response) -> None:
        evidence.requests[-1].http_status = response.status_code

    options = types.HttpOptions(
        timeout=30_000,
        retry_options=types.HttpRetryOptions(attempts=1),
        client_args={"event_hooks": {"response": [capture_status]}},
    )
    return genai.Client(api_key=key, vertexai=False, http_options=options)


def groq_client(key: str) -> Groq:
    return Groq(api_key=key, max_retries=0, timeout=30.0)


def live_probe(provider: str, key: str | None, model: str | None) -> Evidence:
    if provider == "openrouter":
        model = model or OPENROUTER_DEFAULT_MODEL
        router_evidence = OpenRouterEvidence(provider, model)
        if not key:
            router_evidence.status, router_evidence.error_type = (
                "skipped",
                "MissingAPIKey",
            )
            return router_evidence
        if model != OPENROUTER_DEFAULT_MODEL and not model.endswith(":free"):
            router_evidence.error_type = "NonFreeModel"
            return router_evidence

        def probe_router() -> None:
            with httpx.Client(
                headers={"Authorization": f"Bearer {key}"},
                transport=httpx.HTTPTransport(retries=0),
                follow_redirects=False,
                timeout=30.0,
            ) as client:
                openrouter_loop(client, model, router_evidence)

        return run_probe(router_evidence, probe_router)

    evidence = Evidence(provider, model)
    if not key:
        evidence.status, evidence.error_type = "skipped", "MissingAPIKey"
        return evidence
    if not model or model.startswith("CONFIRM_"):
        evidence.status, evidence.error_type = "skipped", "MissingModel"
        return evidence

    def probe() -> None:
        if provider == "gemini":
            with gemini_client(key, evidence) as client:
                gemini_loop(client, model, evidence)
        else:
            with groq_client(key) as client:
                groq_loop(client, model, evidence)

    return run_probe(evidence, probe)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--inject-failure",
        action="store_true",
        help="Simulate a 429 and a timeout on each provider offline.",
    )
    args = parser.parse_args()
    load_environment()
    google_key, gemini_model = provider_settings("gemini")
    groq_key, groq_model = provider_settings("groq")
    openrouter_key = os.getenv("OPENROUTER_API_KEY")
    openrouter_model = os.getenv("OPENROUTER_MODEL") or OPENROUTER_DEFAULT_MODEL

    def redact(value: str) -> str:
        for key in (google_key, groq_key, openrouter_key):
            if key:
                value = value.replace(key, "[redacted]")
        return value

    directory = ROOT / "docs" / "evidence"
    directory.mkdir(parents=True, exist_ok=True)
    if args.inject_failure:
        reports = inject_failures(gemini_model, groq_model, openrouter_model)
        paths = [
            f"s1_{provider}_injected_{fault}.json"
            for provider in ("gemini", "groq", "openrouter")
            for fault in ("429", "timeout")
        ]
    else:
        reports = [
            live_probe("gemini", google_key, gemini_model),
            live_probe("groq", groq_key, groq_model),
            live_probe("openrouter", openrouter_key, openrouter_model),
        ]
        paths = ["s1_gemini.json", "s1_groq.json", "s1_openrouter.json"]

    table = Table("Provider", "Model", "Status", "Requests", "Details")
    for evidence, filename in zip(reports, paths, strict=True):
        # Redact before JSON encoding so escaping cannot hide a key.
        record = evidence.record(redact)
        (directory / filename).write_text(
            json.dumps(record, indent=2) + "\n", encoding="utf-8"
        )
        detail = evidence.error_type or "Tool call and final answer received"
        if evidence.error_type == "MissingAPIKey":
            key_prefix = (
                "GOOGLE" if evidence.provider == "gemini" else evidence.provider.upper()
            )
            detail = f"Set {key_prefix}_API_KEY"
        elif evidence.error_type == "NonFreeModel":
            detail = "Set OPENROUTER_MODEL to openrouter/free or a :free model"
        elif evidence.error_type == "MissingModel":
            detail = (
                f"Set {evidence.provider.upper()}_MODEL to a confirmed free-tier model"
            )
        table.add_row(
            evidence.provider,
            str(record["model"] or "-"),
            evidence.status,
            str(record["request_count"]),
            detail,
        )
    Console(markup=False).print(table)
    return int(
        not args.inject_failure
        and any(
            report.status != "success"
            for report in reports
            if report.provider != "openrouter" or openrouter_key
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
