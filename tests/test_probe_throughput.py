import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from google.genai import types
from groq import RateLimitError

from scripts import probe_ai
from scripts import probe_throughput as probe


def replies(provider: str, missing: bool = False) -> list[object]:
    result: list[object] = []
    for name, args in (
        ("read_manifest", {}),
        ("search_versions", {"package": "synthetic-wheel-demo-001"}),
        ("propose_edit", {"new_requirement": "synthetic-wheel-demo-001==1.9.0"}),
    ):
        if provider == "gemini":
            call = types.FunctionCall(name=name, args=args)
            result.append(
                SimpleNamespace(
                    function_calls=[call],
                    candidates=[
                        SimpleNamespace(
                            content=types.Content(
                                role="model", parts=[types.Part(function_call=call)]
                            )
                        )
                    ],
                    usage_metadata=None
                    if missing
                    else SimpleNamespace(
                        prompt_token_count=200,
                        candidates_token_count=30,
                        total_token_count=230,
                    ),
                )
            )
        else:
            result.append(
                Mock(
                    status_code=200,
                    **{
                        "parse.return_value": SimpleNamespace(
                            choices=[
                                SimpleNamespace(
                                    message=SimpleNamespace(
                                        content="private fixture response",
                                        tool_calls=[
                                            SimpleNamespace(
                                                id=name,
                                                type="function",
                                                function=SimpleNamespace(
                                                    name=name,
                                                    arguments=json.dumps(args),
                                                ),
                                            )
                                        ],
                                    )
                                )
                            ],
                            usage=None
                            if missing
                            else SimpleNamespace(
                                prompt_tokens=200,
                                completion_tokens=30,
                                total_tokens=230,
                            ),
                        )
                    },
                )
            )
    return result


def client_for(provider: str, responses: list[object]) -> Mock:
    client = Mock()
    if provider == "gemini":
        client.models.generate_content.side_effect = responses
    else:
        client.chat.completions.with_raw_response.create.side_effect = responses
    return client


@pytest.fixture
def delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    elapsed = [0.0]
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        elapsed[0] += seconds

    monkeypatch.setattr(probe.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(probe.time, "sleep", sleep)
    return waits


def measure(
    provider: str, responses: list[object], max_calls: int = 80
) -> dict[str, object]:
    model = probe.MODELS[provider]
    return probe.measure(
        probe.Settings(provider, model, 1, 10, max_calls),
        client_for(provider, responses),
        probe_ai.Evidence(provider, model),
    )


@pytest.mark.parametrize("provider", ["gemini", "groq"])
def test_completed_loop_through_both_clients(
    provider: str, delays: list[float]
) -> None:
    report = measure(provider, replies(provider))
    assert report["calls_made"] == 3
    assert report["loops_completed"] == 1
    assert report["mean_calls_per_loop"] == 3
    assert report["mean_tokens_per_loop"] == 690
    assert report["p95_tokens_per_call"] == 230
    assert delays == [6, 6]
    assert "private fixture response" not in json.dumps(report)
    assert "synthetic-wheel-demo" not in json.dumps(report)


@pytest.mark.parametrize("provider", ["gemini", "groq"])
def test_missing_usage_is_null(provider: str, delays: list[float]) -> None:
    report = measure(provider, replies(provider, missing=True))
    assert report["loops_completed"] == 1
    assert report["mean_tokens_per_loop"] is None
    assert report["median_tokens_per_call"] is None
    assert report["calls_without_total_tokens"] == 3


def quota_error(window: str) -> RateLimitError:
    request = httpx.Request("POST", "https://example.test")
    response = httpx.Response(429, request=request, headers={"Retry-After": "12"})
    return RateLimitError(
        f"Requests per {window}, private diagnostic", response=response, body=None
    )


def test_minute_quota_retries_then_succeeds(delays: list[float]) -> None:
    report = measure("groq", [quota_error("minute"), *replies("groq")])
    assert report["loops_completed"] == 1 and report["429_count"] == 1
    assert delays == [12, 6, 6]
    assert "private diagnostic" not in json.dumps(report)
    assert '"quota_window": "minute"' in json.dumps(report)


def test_daily_quota_writes_partial_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delays: list[float],
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "report.json"
    key = "test-key-not-for-output"
    monkeypatch.setattr(sys, "argv", ["probe", "--provider", "groq", "--out", str(out)])
    monkeypatch.setattr(probe_ai, "load_environment", Mock())
    monkeypatch.setattr(
        probe_ai, "provider_settings", Mock(return_value=(key, probe.MODELS["groq"]))
    )
    context = Mock()
    context.__enter__ = Mock(return_value=client_for("groq", [quota_error("day")]))
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(probe_ai, "groq_client", Mock(return_value=context))
    assert probe.main() == 1
    raw = out.read_text(encoding="utf-8")
    report = json.loads(raw)
    assert report["stop_reason"] == "daily_quota" and report["calls_made"] == 1
    assert report["calls"][0]["retry_after_seconds"] == 12
    assert report["calls"][0]["quota_window"] == "day"
    assert report["calls"][0]["http_status"] == 429
    assert key not in raw + capsys.readouterr().out
    assert "headers" not in raw and "private diagnostic" not in raw
    assert delays == []


def test_max_calls_and_consecutive_failures(delays: list[float]) -> None:
    capped = measure("groq", replies("groq")[:2], max_calls=2)
    assert capped["calls_made"] == 2 and capped["stop_reason"] == "max_calls"
    stopped = measure("groq", [quota_error("minute"), quota_error("minute")])
    assert (
        stopped["calls_made"] == 2 and stopped["stop_reason"] == "consecutive_failures"
    )


def test_projections_and_thresholds() -> None:
    calls = [
        {
            "total_tokens": 3_000,
            "prompt_tokens": 2_000,
            "latency_seconds": 2.0,
            "http_status": 200,
        }
        for _ in range(5)
    ]
    report = probe.summarize(
        probe.Settings("groq", probe.MODELS["groq"], 1, 10, 80),
        calls,
        [calls],
        "loops_finished",
    )
    projections = report["projections"]
    assert projections["plan"]["calls"] == {
        "projected": 720,
        "limit": 720,
        "status": "tight",
    }
    assert projections["plan"]["tokens"]["status"] == "exceeded"
    assert projections["free_limits"]["rpd"]["status"] == "ok"
    assert projections["free_limits"]["tpm"]["status"] == "exceeded"
    assert projections["minimum_wall_clock_hours"] == 1.2
    assert probe.compare(80, 100)["status"] == "ok"
