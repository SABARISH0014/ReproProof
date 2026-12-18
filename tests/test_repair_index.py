import io
import json
from email.message import Message
from threading import Event
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from reproproof import python_index
from reproproof.python_index import (
    Distribution,
    IndexErrorResponse,
    PyPIClient,
    Release,
)

URL = "https://pypi.org/pypi/sample-widget/json"


class Response(io.BytesIO):
    def __init__(self, data: bytes, url: str) -> None:
        super().__init__(data)
        self.url = url

    def geturl(self) -> str:
        return self.url


class FakeOpener:
    def __init__(self, response: Response | Exception) -> None:
        self.response = response
        self.calls: list[tuple[str, float]] = []

    def open(self, request: Request, *, timeout: float) -> Response:
        self.calls.append((request.full_url, timeout))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_index_metadata_and_response_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    data = {
        "releases": {
            "1.0": [
                {
                    "filename": "widget-1.0.zip",
                    "yanked": True,
                    "requires_python": ">=3.12",
                }
            ],
            "2.0": [],
        }
    }
    opener = FakeOpener(Response(json.dumps(data).encode(), URL))

    def fake_build(*handlers: object) -> FakeOpener:
        assert isinstance(handlers[0], python_index.ProxyHandler) and not hasattr(
            handlers[0], "https_open"
        )
        assert isinstance(handlers[1], python_index._NoRedirects)
        return opener

    monkeypatch.setattr(python_index, "build_opener", fake_build)
    assert PyPIClient().releases("sample-widget", timeout=200) == (
        Release("1.0", (Distribution("widget-1.0.zip", True, ">=3.12"),)),
        Release("2.0", ()),
    )
    assert opener.calls == [(URL, 15)]


@pytest.mark.parametrize(
    "name",
    ["../package", "bad%2fpath", "bad@host", "-leading", "name:123", "bad\nname"],
)
def test_hostile_names_do_not_send_request(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*handlers: object) -> None:
        pytest.fail("Invalid package name reached the transport")

    monkeypatch.setattr(python_index, "build_opener", unexpected)
    with pytest.raises(IndexErrorResponse, match="package name"):
        PyPIClient().releases(name)


@pytest.mark.parametrize(
    "data", [b"{", b'{"releases": {}, "releases": {}}', b'{"releases": NaN}', b"\xff"]
)
def test_index_strict_json(data: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        python_index, "build_opener", lambda *handlers: FakeOpener(Response(data, URL))
    )
    with pytest.raises(IndexErrorResponse, match="Invalid package index JSON"):
        PyPIClient().releases("sample-widget")


def test_index_redirect_and_transport_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    other = "https://example.invalid/pypi/sample-widget/json"
    with pytest.raises(IndexErrorResponse, match="redirects"):
        python_index._NoRedirects().redirect_request(
            Request(URL), None, 302, "Found", {}, other
        )
    monkeypatch.setattr(
        python_index,
        "build_opener",
        lambda *handlers: FakeOpener(Response(b"{}", other)),
    )
    with pytest.raises(IndexErrorResponse, match="unexpected URL"):
        PyPIClient().releases("sample-widget")
    error = HTTPError(URL, 404, "Not Found", Message(), None)
    monkeypatch.setattr(
        python_index, "build_opener", lambda *handlers: FakeOpener(error)
    )
    with pytest.raises(IndexErrorResponse, match="request failed"):
        PyPIClient().releases("sample-widget")


def test_index_size_and_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_index, "MAX_INDEX_BYTES", 10)
    monkeypatch.setattr(
        python_index,
        "build_opener",
        lambda *handlers: FakeOpener(Response(b"x" * 11, URL)),
    )
    with pytest.raises(IndexErrorResponse, match="exceeded 8 MiB"):
        PyPIClient().releases("sample-widget")
    clock = iter((0.0, 2.0))
    monkeypatch.setattr(python_index, "monotonic", lambda: next(clock))
    with pytest.raises(IndexErrorResponse, match="deadline expired"):
        PyPIClient().releases("sample-widget", timeout=1)


def test_index_caller_stops_waiting_for_a_blocked_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = Event()
    returned = Event()

    class BlockedOpener:
        def open(self, request: Request, *, timeout: float) -> Response:
            release.wait(5)
            returned.set()
            return Response(b'{"releases":{}}', URL)

    monkeypatch.setattr(python_index, "build_opener", lambda *handlers: BlockedOpener())
    try:
        with pytest.raises(IndexErrorResponse, match="deadline expired"):
            PyPIClient().releases("sample-widget", timeout=0.02)
        assert not returned.is_set()
    finally:
        release.set()
        assert returned.wait(2)
