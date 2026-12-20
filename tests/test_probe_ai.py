import json
import logging
import sys
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import httpx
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


def test_injected_cli_runs_all_provider_loops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gemini_loop = Mock(wraps=probe_ai.gemini_loop)
    groq_loop = Mock(wraps=probe_ai.groq_loop)
    router_loop = Mock(wraps=probe_ai.openrouter_loop)
    monkeypatch.setattr(probe_ai, "gemini_loop", gemini_loop)
    monkeypatch.setattr(probe_ai, "groq_loop", groq_loop)
    monkeypatch.setattr(probe_ai, "openrouter_loop", router_loop)
    monkeypatch.setattr(probe_ai, "load_dotenv", Mock())
    monkeypatch.setattr(probe_ai, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["probe_ai.py", "--inject-failure"])
    monkeypatch.setattr(logging, "disable", Mock())
    monkeypatch.setenv("GEMINI_MODEL", "gemini-fixture")
    monkeypatch.setenv("GROQ_MODEL", "groq-fixture")
    monkeypatch.setenv("OPENROUTER_MODEL", "openrouter-fixture")

    assert probe_ai.main() == 0

    assert gemini_loop.call_count == groq_loop.call_count == router_loop.call_count == 2
    for call in gemini_loop.call_args_list:
        call.args[0].models.generate_content.assert_called_once()
    for call in groq_loop.call_args_list:
        call.args[0].chat.completions.with_raw_response.create.assert_called_once()
    for call in router_loop.call_args_list:
        call.args[0].request.assert_called_once()

    for provider, fault, error_type, status in [
        ("gemini", "429", "ClientError", 429),
        ("gemini", "timeout", "ReadTimeout", None),
        ("groq", "429", "RateLimitError", 429),
        ("groq", "timeout", "APITimeoutError", None),
        ("openrouter", "429", "HTTPStatusError", 429),
        ("openrouter", "timeout", "ReadTimeout", None),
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


def test_openrouter_tool_flow_and_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mock_key = "local-redaction-fixture"
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["Authorization"] == f"Bearer {mock_key}"
        if request.url.path == "/api/v1/key":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "free_model_daily_requests": {
                            "used": 3,
                            "limit": 50,
                            "remaining": 47,
                        },
                        "limit": 10,
                        "limit_remaining": 9.25,
                        "usage": 0.75,
                        "rate_limit": {
                            "interval": "1m",
                            "requests": 20,
                            "note": "omit me",
                        },
                        "label": "omit me",
                        "creator_user_id": "omit me",
                    }
                },
            )
        payload = json.loads(request.content)
        assert payload["model"] == "openrouter/free"
        assert payload["tools"] == [probe_ai.PACKAGE_TOOL]
        if payload["tool_choice"] == "required":
            message = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call-router",
                        "type": "function",
                        "function": {
                            "name": probe_ai.TOOL_NAME,
                            "arguments": json.dumps(
                                {**ARGUMENTS, "name": "NumPy", "extra": mock_key}
                            ),
                        },
                    }
                ],
                "reasoning_details": [{"id": "context-id"}],
            }
            return httpx.Response(
                200,
                json={
                    "model": f"example/first-{mock_key}",
                    "usage": {"prompt_tokens": 81, "completion_tokens": 26},
                    "choices": [{"message": message, "finish_reason": "tool_calls"}],
                },
                headers={"X-RateLimit-Remaining": "47"},
            )
        assert payload["tool_choice"] == "none"
        assert payload["messages"][-2]["reasoning_details"] == [{"id": "context-id"}]
        tool_reply = payload["messages"][-1]
        assert tool_reply["role"] == "tool"
        assert tool_reply["tool_call_id"] == "call-router"
        assert json.loads(tool_reply["content"]) == probe_ai.get_package_info(
            **ARGUMENTS
        )
        return httpx.Response(
            200,
            json={
                "model": "example/second:free",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "NumPy on PyPI."},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    real_client = httpx.Client
    monkeypatch.setattr(
        probe_ai.httpx,
        "Client",
        lambda **kwargs: real_client(
            **{**kwargs, "transport": httpx.MockTransport(respond)}
        ),
    )
    monkeypatch.setattr(probe_ai, "ROOT", tmp_path)
    monkeypatch.setattr(probe_ai, "load_dotenv", Mock())
    monkeypatch.setattr(logging, "disable", Mock())
    monkeypatch.setattr(sys, "argv", ["probe_ai.py"])
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", mock_key)
    monkeypatch.setenv("OPENROUTER_MODEL", "")

    # Gemini and Groq are skipped, so the existing overall status stays nonzero.
    assert probe_ai.main() == 1
    path = tmp_path / "docs" / "evidence" / "s1_openrouter.json"
    raw = path.read_text(encoding="utf-8")
    assert mock_key not in raw and "omit me" not in raw
    record = json.loads(raw)
    assert [(req.method, req.url.path) for req in requests] == [
        ("GET", "/api/v1/key"),
        ("POST", "/api/v1/chat/completions"),
        ("POST", "/api/v1/chat/completions"),
    ]
    assert record["requested_model"] == "openrouter/free"
    assert record["actual_model"] == "example/first-[redacted]"
    assert record["success"] and record["final_answer_received"]
    assert record["request_count"] == len(record["requests"]) == 3
    assert record["tool_name"] == probe_ai.TOOL_NAME
    assert record["tool_arguments"] == ARGUMENTS and record["warning"]
    limits = record["key_limits"]
    assert limits["free_model_daily_requests"] == {
        "used": 3,
        "limit": 50,
        "remaining": 47,
    }
    assert limits["rate_limit"] == {"interval": "1m", "requests": 20}
    assert (limits["limit"], limits["limit_remaining"], limits["usage"]) == (
        10,
        9.25,
        0.75,
    )
    assert limits["credits"] is None
    key, first, final = record["requests"]
    assert [request["http_status"] for request in (key, first, final)] == [
        200,
        200,
        200,
    ]
    assert all(request["latency_ms"] >= 0 for request in (key, first, final))
    assert key["input_tokens"] is key["output_tokens"] is key["actual_model"] is None
    assert first["input_tokens"] == 81 and first["output_tokens"] == 26
    assert first["rate_limit_headers"] == {"x-ratelimit-remaining": "47"}
    assert (first["finish_reason"], final["finish_reason"]) == ("tool_calls", "stop")
    assert final["actual_model"] == "example/second:free"
    assert final["input_tokens"] is final["output_tokens"] is None


def test_openrouter_rejects_invalid_tool_arguments() -> None:
    request = httpx.Request("POST", f"{probe_ai.OPENROUTER_API}/chat/completions")
    client = Mock(spec=httpx.Client)
    client.request.side_effect = [
        httpx.Response(200, request=request, json={"data": {}}),
        httpx.Response(
            200,
            request=request,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "bad-call",
                                    "type": "function",
                                    "function": {
                                        "name": probe_ai.TOOL_NAME,
                                        "arguments": '{"name":"numpy","ecosystem":5}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
        ),
    ]
    evidence = probe_ai.OpenRouterEvidence("openrouter", "openrouter/free")
    probe_ai.run_probe(
        evidence, partial(probe_ai.openrouter_loop, client, "openrouter/free", evidence)
    )
    assert evidence.status == "failure"
    assert evidence.error_type == "InvalidToolResponse"
    assert evidence.key_limits is not None
    assert evidence.key_limits["free_model_daily_requests"] is None
    assert evidence.tool_arguments is None
    assert evidence.actual_model is None
    assert client.request.call_count == 2


def test_openrouter_missing_key_skips_without_http(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    constructor = Mock()
    monkeypatch.setattr(probe_ai.httpx, "Client", constructor)
    original_probe = probe_ai.live_probe

    def probe(provider: str, key: str | None, model: str | None) -> probe_ai.Evidence:
        if provider == "openrouter":
            return original_probe(provider, key, model)
        return probe_ai.Evidence(provider, model, status="success")

    monkeypatch.setattr(probe_ai, "live_probe", probe)
    monkeypatch.setattr(probe_ai, "ROOT", tmp_path)
    monkeypatch.setattr(probe_ai, "load_dotenv", Mock())
    monkeypatch.setattr(
        probe_ai, "Console", partial(probe_ai.Console, width=200, color_system=None)
    )
    monkeypatch.setattr(logging, "disable", Mock())
    monkeypatch.setattr(sys, "argv", ["probe_ai.py"])
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_MODEL", raising=False)

    assert probe_ai.main() == 0
    assert "Set OPENROUTER_API_KEY" in capsys.readouterr().out
    path = tmp_path / "docs" / "evidence" / "s1_openrouter.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["status"] == "skipped"
    assert record["error_type"] == "MissingAPIKey"
    assert record["requested_model"] == "openrouter/free"
    assert record["request_count"] == 0
    assert record["key_limits"] is None
    constructor.assert_not_called()
