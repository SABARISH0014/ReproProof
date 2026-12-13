import json
import threading
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timedelta
from http.client import HTTPConnection
from typing import Any

import pytest

from scripts import probe_hosting

TOKEN = "local-test-only-bearer-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client() -> Iterator[HTTPConnection]:
    with probe_hosting.ProbeServer("127.0.0.1", 0, TOKEN, 2) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with closing(
                HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            ) as connection:
                yield connection
        finally:
            server.shutdown()
            thread.join()


def request_json(
    client: HTTPConnection,
    method: str,
    path: str,
    status: int,
    headers: dict[str, str],
) -> dict[str, Any]:
    client.request(method, path, headers=headers)
    with client.getresponse() as response:
        assert response.status == status
        return json.loads(response.read())


@pytest.mark.allow_hosts(["127.0.0.1"])
def test_health_auth_and_whoami(
    client: HTTPConnection, capsys: pytest.CaptureFixture[str]
) -> None:
    for headers in ({}, {"Authorization": "Bearer wrong-token"}):
        client.request("GET", "/whoami", headers=headers)
        with client.getresponse() as response:
            assert response.status == 401
            assert response.read() == b""
    assert request_json(client, "GET", "/health", 200, {}) == {"status": "ok"}
    identity = request_json(client, "GET", "/whoami", 200, AUTH)
    assert identity["client_address"] == "127.0.0.1"
    assert identity["forwarded_headers"] == []
    assert identity["http_version"] == "HTTP/1.1"
    assert datetime.fromisoformat(identity["time_utc"]).utcoffset() == timedelta(0)
    identity = request_json(
        client,
        "GET",
        "/whoami",
        200,
        {
            **AUTH,
            "X-Forwarded-For": "192.0.2.1, 192.0.2.2",
            "CF-Connecting-IP": "192.0.2.3",
            "X-Unrelated": "ignored",
        },
    )
    assert identity["client_address"] == "192.0.2.3"
    assert identity["forwarded_headers"] == ["CF-Connecting-IP", "X-Forwarded-For"]
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err


@pytest.mark.allow_hosts(["127.0.0.1"])
def test_job_stream_and_poll(client: HTTPConnection) -> None:
    client.request("POST", "/jobs", headers={**AUTH, "Content-Length": "65537"})
    with client.getresponse() as oversized:
        assert oversized.status == 413
        assert oversized.read() == b""
    result = request_json(client, "POST", "/jobs", 202, AUTH)
    job_id = result["job_id"]
    assert len(job_id) == 32
    bytes.fromhex(job_id)
    path = f"/jobs/{job_id}"
    before = request_json(client, "GET", path, 200, AUTH)
    assert before == {"progress_events": 0, "state": "running"}
    client.request("GET", path + "/events", headers=AUTH)
    with client.getresponse() as stream:
        assert stream.status == 200
        assert stream.getheader("Content-Type") == "text/event-stream"
        assert stream.getheader("Cache-Control") == "no-cache"
        assert stream.getheader("X-Accel-Buffering") == "no"
        assert stream.read().split(b"\n\n") == [
            b'data: {"progress_events":1}',
            b'data: {"progress_events":2}',
            b'event: done\ndata: {"state":"done"}',
            b"",
        ]
    assert request_json(client, "GET", path, 200, AUTH) == {
        "progress_events": 2,
        "state": "done",
    }


@pytest.mark.parametrize("token", [None, "short-test-token"])
def test_refuses_missing_or_short_token(
    token: str | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if token is None:
        monkeypatch.delenv(probe_hosting.TOKEN_ENV, raising=False)
    else:
        monkeypatch.setenv(probe_hosting.TOKEN_ENV, token)
    assert probe_hosting.main(["--port", "0"]) == 2
    captured = capsys.readouterr()
    assert "at least 24 characters" in captured.err
    assert token is None or token not in captured.out + captured.err
