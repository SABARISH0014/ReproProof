"""Fake Gemini and Groq services that speak the providers' own wire formats.

The shapes follow the official docs and libraries of 26 December 2026. Nothing here is
a recording. All keys and texts are made up.
"""

import json
from collections.abc import Callable, Sequence

from provider_kit import (
    INPUT_TOKENS,
    OUTPUT_TOKENS,
    REASONING_TOKENS,
    Case,
    Scenario,
    Sent,
    SentCall,
    SentData,
    SentResult,
    SentText,
)

from reproproof.ai_gemini import GeminiProvider
from reproproof.ai_groq import FAILED, GroqProvider
from reproproof.ai_http import Answer, Target
from reproproof.ai_provider import ApiKey, KeyRing
from reproproof.ai_settings import GEMINI, GROQ

# The start is written apart, so that no search for keys finds these lines.
GEMINI_KEY = "AI" + "za" + "SyMadeUp0Kq7Wn4Zt9Rb2Xc5Vd8Pf1Lh3Gj6"
GROQ_KEY = "gs" + "k_" + "MadeUp7Qw2Er9Ty4Ui6Op1As8Df3Gh5Jk0Lz2Xc7Vb4Nm9"
KEYS = KeyRing({"gemini": ApiKey(GEMINI_KEY), "groq": ApiKey(GROQ_KEY)})
REPEATED = '{"name": "alpha", "name": "beta"}'
PLACEHOLDER = '{"name": "repeated"}'

Step = Answer | BaseException


def answer(status: int, value: object, headers: dict[str, str] | None = None) -> Answer:
    text = value if isinstance(value, str) else json.dumps(value)
    return Answer(status, headers or {}, text.encode())


class Service:
    """Answer from a script. The last step repeats."""

    def __init__(self, *script: Step) -> None:
        self.script = script
        self.bodies: list[dict[str, object]] = []
        self.targets: list[Target] = []
        self.keys: list[str] = []
        self.timeouts: list[float] = []

    def __call__(
        self, target: Target, key: ApiKey, body: bytes, timeout: float
    ) -> Answer:
        self.bodies.append(json.loads(body))
        self.targets.append(target)
        self.keys.append(key.reveal())
        self.timeouts.append(timeout)
        step = self.script[min(len(self.bodies), len(self.script)) - 1]
        if isinstance(step, BaseException):
            raise step
        return step


# Gemini


def gemini_call(**arguments: object) -> dict[str, object]:
    return {"functionCall": {"name": "look_up", "args": arguments}}


def gemini_reply(
    *parts: dict[str, object],
    finish: str = "STOP",
    model: str = GEMINI.model.name,
) -> dict[str, object]:
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": list(parts)},
                "finishReason": finish,
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": INPUT_TOKENS,
            "candidatesTokenCount": OUTPUT_TOKENS - REASONING_TOKENS,
            "thoughtsTokenCount": REASONING_TOKENS,
            "totalTokenCount": INPUT_TOKENS + OUTPUT_TOKENS,
        },
        "modelVersion": model,
        "responseId": "made-up",
    }


def gemini_error(status: int, *details: dict[str, object]) -> Answer:
    error = {"code": status, "message": "made up", "status": "X", "details": details}
    return answer(status, {"error": error})


DONE: dict[str, object] = {"text": "Done."}
GEMINI_WAIT: dict[str, object] = {
    "@type": "type.googleapis.com/google.rpc.RetryInfo",
    "retryDelay": "7.5s",
}
GEMINI_DAY: dict[str, object] = {
    "@type": "type.googleapis.com/google.rpc.QuotaFailure",
    "violations": [
        {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"},
    ],
}
GEMINI_SCRIPT: dict[Scenario, Step] = {
    Scenario.TEXT: answer(200, gemini_reply(DONE)),
    Scenario.TWO_CALLS: answer(
        200,
        gemini_reply(
            {"text": "Looking.", "thoughtSignature": "dGV4dA=="},
            gemini_call(name="alpha", limit=2) | {"thoughtSignature": "Y2FsbA=="},
            {"functionCall": {"id": "f1", "name": "look_up", "args": {"name": "beta"}}},
        ),
    ),
    Scenario.BROKEN_ARGUMENTS: answer(200, gemini_reply(gemini_call(limit=1))),
    Scenario.REPEATED_ARGUMENT: answer(
        200,
        json.dumps(gemini_reply(gemini_call(name="repeated"))).replace(
            PLACEHOLDER, REPEATED
        ),
    ),
    Scenario.OTHER_MODEL: answer(200, gemini_reply(DONE, model="gemini-3.5-pro")),
    Scenario.TRUNCATED: answer(200, gemini_reply(DONE, finish="MAX_TOKENS")),
    Scenario.RATE_LIMITED: gemini_error(429, GEMINI_WAIT),
    Scenario.TIMEOUT: TimeoutError(),
    Scenario.SERVER_ERROR: gemini_error(503),
    Scenario.BAD_KEY: gemini_error(401),
    Scenario.PAYMENT_REQUIRED: gemini_error(402),
    Scenario.DAILY_QUOTA: gemini_error(429, GEMINI_DAY, GEMINI_WAIT),
    Scenario.REPORTED_BROKEN_CALL: answer(
        200, gemini_reply(finish="MALFORMED_FUNCTION_CALL")
    ),
    Scenario.REFUSED: answer(200, gemini_reply({"text": "Sor"}, finish="SAFETY")),
    Scenario.EMPTY_PART: answer(
        200, gemini_reply(DONE, {"text": "", "thoughtSignature": "dGV4dA=="})
    ),
}
GEMINI_ATTACHED: dict[Scenario, Sequence[tuple[int | str, bytes | str]]] = {
    Scenario.TWO_CALLS: (("text", "dGV4dA=="), (0, "Y2FsbA==")),
    Scenario.EMPTY_PART: (("text", "dGV4dA=="),),
}


def gemini_view(service: Service) -> Sent:
    body, target = json.loads(json.dumps(service.bodies[-1])), service.targets[-1]
    items: list[SentText | SentCall | SentData | SentResult] = []
    for content in body["contents"]:
        for part in content["parts"]:
            data = part.get("thoughtSignature")
            if "functionCall" in part:
                assert content["role"] == "model"
                call = part["functionCall"]
                items.append(SentCall(call.get("id"), call["name"], call["args"], data))
            elif "functionResponse" in part:
                assert content["role"] == "user"
                found = part["functionResponse"]
                ((kind, text),) = found["response"].items()
                assert kind in ("output", "error")
                items.append(
                    SentResult(found.get("id"), found["name"], text, kind == "error")
                )
            else:
                role = {"user": "user", "model": "assistant"}[content["role"]]
                items.append(SentText(role, part["text"], data))
    model = target.path.removeprefix("/v1beta/models/")
    assert target == Target(
        "generativelanguage.googleapis.com",
        f"/v1beta/models/{model}",
        "x-goog-api-key",
    )
    (tools,) = body["tools"]
    mode = body["toolConfig"]["functionCallingConfig"]["mode"]
    return Sent(
        model.removesuffix(":generateContent"),
        body["systemInstruction"]["parts"][0]["text"],
        body["generationConfig"]["maxOutputTokens"],
        service.timeouts[-1],
        {"AUTO": "auto", "ANY": "required", "NONE": "none"}[mode],
        [
            (tool["name"], tool["description"], tool["parametersJsonSchema"])
            for tool in tools["functionDeclarations"]
        ],
        items,
    )


def gemini_case(scenario: Scenario) -> Case:
    service = Service(GEMINI_SCRIPT[scenario], GEMINI_SCRIPT[Scenario.TEXT])
    return Case(
        GeminiProvider(KEYS, service),
        GEMINI.model,
        sent=lambda: len(service.bodies),
        last=lambda: gemini_view(service),
        attached=GEMINI_ATTACHED.get(scenario, ()),
        given_ids=(None, "f1"),
        needs_ids=False,
    )


# Groq


def groq_call(call_id: str, arguments: str) -> dict[str, object]:
    function = {"name": "look_up", "arguments": arguments}
    return {"id": call_id, "type": "function", "function": function}


def groq_reply(
    message: dict[str, object], finish: str = "stop", model: str = GROQ.model.name
) -> dict[str, object]:
    return {
        "id": "chatcmpl-made-up",
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", **message},
                "logprobs": None,
                "finish_reason": finish,
            }
        ],
        "usage": {
            "prompt_tokens": INPUT_TOKENS,
            "completion_tokens": OUTPUT_TOKENS,
            "total_tokens": INPUT_TOKENS + OUTPUT_TOKENS,
            "completion_tokens_details": {"reasoning_tokens": REASONING_TOKENS},
            "total_time": 0.5,
        },
        "x_groq": {"id": "made-up"},
    }


def groq_error(status: int, *, wait: bool = False, **error: object) -> Answer:
    headers = {"retry-after": "7.5"} if wait else {}
    return answer(status, {"error": {"message": "made up", **error}}, headers)


GROQ_DONE: dict[str, object] = {"content": "Done."}
GROQ_SCRIPT: dict[Scenario, Step] = {
    Scenario.TEXT: answer(200, groq_reply(GROQ_DONE)),
    Scenario.TWO_CALLS: answer(
        200,
        groq_reply(
            {
                "content": "Looking.",
                "reasoning": "made-up thinking",
                "tool_calls": [
                    groq_call("fc_1", '{"name":"alpha","limit":2}'),
                    groq_call("fc_2", '{"name":"beta"}'),
                ],
            },
            finish="tool_calls",
        ),
    ),
    Scenario.BROKEN_ARGUMENTS: answer(
        200, groq_reply({"tool_calls": [groq_call("fc_1", '{"name":')]}, "tool_calls")
    ),
    Scenario.REPEATED_ARGUMENT: answer(
        200, groq_reply({"tool_calls": [groq_call("fc_1", REPEATED)]}, "tool_calls")
    ),
    Scenario.OTHER_MODEL: answer(200, groq_reply(GROQ_DONE, model="openai/other")),
    Scenario.TRUNCATED: answer(200, groq_reply(GROQ_DONE, "length")),
    Scenario.RATE_LIMITED: groq_error(429, wait=True),
    Scenario.TIMEOUT: TimeoutError(),
    Scenario.SERVER_ERROR: groq_error(503),
    Scenario.BAD_KEY: groq_error(401, code="invalid_api_key"),
    Scenario.PAYMENT_REQUIRED: groq_error(402),
    Scenario.DAILY_QUOTA: groq_error(
        429, wait=True, message="Limit reached on tokens per day (TPD): Limit 200000"
    ),
    Scenario.REPORTED_BROKEN_CALL: groq_error(
        400, code="tool_use_failed", failed_generation="made up"
    ),
    Scenario.REFUSED: answer(200, groq_reply({"content": "Sor"}, "content_filter")),
}
GROQ_ATTACHED: dict[Scenario, Sequence[tuple[int | str, bytes | str]]] = {
    Scenario.TWO_CALLS: (("message", "made-up thinking"),),
}


def groq_view(service: Service) -> Sent:
    body = json.loads(json.dumps(service.bodies[-1]))
    assert service.targets[-1] == Target(
        "api.groq.com", "/openai/v1/chat/completions", "Authorization", "Bearer "
    )
    first, *messages = body["messages"]
    assert first["role"] == "system"
    items: list[SentText | SentCall | SentData | SentResult] = []
    for message in messages:
        if message["role"] == "tool":
            content = message["content"]
            items.append(
                SentResult(
                    message["tool_call_id"],
                    message["name"],
                    content.removeprefix(FAILED),
                    content.startswith(FAILED),
                )
            )
            continue
        if message.get("content"):
            items.append(SentText(message["role"], message["content"]))
        for call in message.get("tool_calls", ()):
            assert call["type"] == "function"
            function = call["function"]
            items.append(
                SentCall(
                    call["id"], function["name"], json.loads(function["arguments"])
                )
            )
        if "reasoning" in message:
            items.append(SentData(message["reasoning"]))
    return Sent(
        body["model"],
        first["content"],
        body["max_completion_tokens"],
        service.timeouts[-1],
        body["tool_choice"],
        [tuple(tool["function"].values()) for tool in body["tools"]],
        items,
    )


def groq_case(scenario: Scenario) -> Case | None:
    if scenario is Scenario.EMPTY_PART:
        # Groq has no provider-only data on a text part.
        return None
    service = Service(GROQ_SCRIPT[scenario], GROQ_SCRIPT[Scenario.TEXT])
    return Case(
        GroqProvider(KEYS, service),
        GROQ.model,
        sent=lambda: len(service.bodies),
        last=lambda: groq_view(service),
        attached=GROQ_ATTACHED.get(scenario, ()),
        given_ids=("fc_1", "fc_2"),
        needs_ids=True,
    )


CASES: dict[str, Callable[[Scenario], Case | None]] = {
    "gemini": gemini_case,
    "groq": groq_case,
}
