import json
import logging
import sys
from pathlib import Path
from unittest.mock import Mock

import httpx2
import pytest
from google.genai import types
from groq.types.chat import ChatCompletion

from scripts import probe_ai

ARGUMENTS = {"name": "numpy", "ecosystem": "pypi"}


@pytest.mark.parametrize("arguments", [ARGUMENTS, json.dumps(ARGUMENTS)])
def test_parse_arguments(arguments: object) -> None:
    assert probe_ai.parse_arguments("get_package_info", arguments) == (ARGUMENTS, None)


@pytest.mark.parametrize(
    "arguments",
    [{"name": "NumPy", "ecosystem": "PYPI"}, {**ARGUMENTS, "ignored": True}],
)
def test_parse_arguments_warns_on_tolerated_differences(arguments: object) -> None:
    parsed, warning = probe_ai.parse_arguments("get_package_info", arguments)
    assert parsed == ARGUMENTS
    assert warning


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("unknown", ARGUMENTS),
        ("get_package_info", "{"),
        ("get_package_info", ["numpy", "pypi"]),
        ("get_package_info", {"name": "numpy"}),
        ("get_package_info", {"name": "numpy", "ecosystem": 32}),
        ("get_package_info", {"name": "pandas", "ecosystem": "pypi"}),
    ],
)
def test_reject_invalid_tool_call(name: str, arguments: object) -> None:
    with pytest.raises(probe_ai.InvalidToolResponse):
        probe_ai.parse_arguments(name, arguments)


def test_gemini_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    responses = iter(
        [
            types.GenerateContentResponse(
                candidates=[
                    types.Candidate(
                        content=types.Content(
                            role="model",
                            parts=[
                                types.Part(
                                    function_call=types.FunctionCall(
                                        id="call-1",
                                        name=probe_ai.TOOL_NAME,
                                        args=ARGUMENTS,
                                    )
                                )
                            ],
                        )
                    )
                ],
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=26
                ),
            ),
            types.GenerateContentResponse(
                candidates=[
                    types.Candidate(
                        content=types.Content(
                            role="model",
                            parts=[types.Part.from_text(text="NumPy on PyPI.")],
                        )
                    )
                ]
            ),
        ]
    )
    requests = []
    real_client = probe_ai.genai.Client

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        response = next(responses).model_dump(
            mode="json", by_alias=True, exclude_none=True
        )
        return httpx2.Response(200, json=response)

    def make_client(
        *, api_key: str, vertexai: bool, http_options: types.HttpOptions
    ) -> probe_ai.genai.Client:
        http_options.client_args = {
            **(http_options.client_args or {}),
            "transport": httpx2.MockTransport(respond),
        }
        return real_client(
            api_key=api_key, vertexai=vertexai, http_options=http_options
        )

    monkeypatch.setattr(probe_ai.genai, "Client", make_client)
    evidence = probe_ai.live_probe("gemini", "mock-key", "mock-model")
    assert evidence.status == "success"
    assert len(requests) == 2
    assert evidence.tool_arguments == ARGUMENTS
    assert evidence.requests[0].input_tokens == 26
    assert [request.http_status for request in evidence.requests] == [200, 200]
    result = requests[-1]["contents"][-1]["parts"][0]["functionResponse"]
    assert result["id"] == "call-1"
    assert result["response"] == probe_ai.get_package_info(**ARGUMENTS)


def test_groq_loop() -> None:
    client = Mock()
    send = client.chat.completions.with_raw_response.create

    def raw_response(message: dict[str, object], finish_reason: str) -> Mock:
        response = ChatCompletion.model_validate(
            {
                "id": "probe",
                "created": 0,
                "model": "mock-model",
                "object": "chat.completion",
                "choices": [
                    {"index": 0, "message": message, "finish_reason": finish_reason}
                ],
                "usage": {
                    "prompt_tokens": 20,
                    "completion_tokens": 10,
                    "total_tokens": 30,
                },
            }
        )
        raw = Mock(status_code=200, headers={"X-RateLimit-Limit-Requests": "1000"})
        raw.parse.return_value = response
        return raw

    send.side_effect = [
        raw_response(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": probe_ai.TOOL_NAME,
                            "arguments": json.dumps(
                                {**ARGUMENTS, "name": "NumPy", "extra": 1}
                            ),
                        },
                    }
                ],
            },
            "tool_calls",
        ),
        raw_response({"role": "assistant", "content": "NumPy on PyPI."}, "stop"),
    ]
    evidence = probe_ai.Evidence("groq", "mock-model")
    assert (
        probe_ai.run_probe(
            evidence, lambda: probe_ai.groq_loop(client, "mock-model", evidence)
        ).status
        == "success"
    )
    assert send.call_count == 2
    assert evidence.tool_arguments == ARGUMENTS
    assert evidence.record()["warning"]
    assert evidence.requests[0].output_tokens == 10
    assert evidence.requests[0].rate_limit_headers == {
        "x-ratelimit-limit-requests": "1000"
    }
    message = send.call_args.kwargs["messages"][-1]
    assert message["tool_call_id"] == "call-1"
    assert json.loads(message["content"]) == probe_ai.get_package_info(**ARGUMENTS)


def test_injected_cli_runs_both_provider_loops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gemini_loop = Mock(wraps=probe_ai.gemini_loop)
    groq_loop = Mock(wraps=probe_ai.groq_loop)
    monkeypatch.setattr(probe_ai, "gemini_loop", gemini_loop)
    monkeypatch.setattr(probe_ai, "groq_loop", groq_loop)
    monkeypatch.setattr(probe_ai, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["probe_ai.py", "--inject-failure"])
    monkeypatch.setattr(logging, "disable", Mock())
    monkeypatch.setenv("GEMINI_MODEL", "gemini-fixture")
    monkeypatch.setenv("GROQ_MODEL", "groq-fixture")

    assert probe_ai.main() == 0

    assert gemini_loop.call_count == groq_loop.call_count == 2
    for call in gemini_loop.call_args_list:
        call.args[0].models.generate_content.assert_called_once()
    for call in groq_loop.call_args_list:
        call.args[0].chat.completions.with_raw_response.create.assert_called_once()

    for provider, fault, error_type, status in [
        ("gemini", "429", "ClientError", 429),
        ("gemini", "timeout", "ReadTimeout", None),
        ("groq", "429", "RateLimitError", 429),
        ("groq", "timeout", "APITimeoutError", None),
    ]:
        path = tmp_path / "docs" / "evidence" / f"s1_{provider}_injected_{fault}.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        assert record["provider"] == provider
        assert record["model"] == f"{provider}-fixture"
        assert record["status"] == "failure"
        assert record["error_type"] == error_type
        assert record["simulated"] and not record["success"]
        assert record["request_count"] == len(record["requests"]) == 1
        request = record["requests"][0]
        assert request["error_type"] == error_type
        assert request["http_status"] == status
        assert request["latency_ms"] >= 0
        assert request["input_tokens"] is request["output_tokens"] is None
        assert request["rate_limit_headers"] == (
            {"retry-after": "2", "x-ratelimit-remaining-requests": "0"}
            if status
            else {}
        )
