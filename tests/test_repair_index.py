import io
import json
from email.message import Message
from http.client import IncompleteRead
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

URL = "https://pypi.org/simple/sample-widget/"
MEDIA_TYPE = "application/vnd.pypi.simple.v1+json"
# Answers that can be different a moment later.
SHORT = {408, 429, 500, 502, 503, 504}


class Response(io.BytesIO):
    def __init__(
        self, data: bytes, url: str, media_type: str | None = MEDIA_TYPE
    ) -> None:
        super().__init__(data)
        self.url = url
        self.headers = Message()
        if media_type is not None:
            self.headers["Content-Type"] = media_type

    def geturl(self) -> str:
        return self.url


class FakeOpener:
    def __init__(self, response: Response | Exception) -> None:
        self.response = response
        self.calls: list[tuple[str, float]] = []
        self.accepted: list[str | None] = []

    def open(self, request: Request, *, timeout: float) -> Response:
        self.calls.append((request.full_url, timeout))
        self.accepted.append(request.get_header("Accept"))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_index_metadata_and_response_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    data = {
        "meta": {"api-version": "1.4"},
        "name": "sample-widget",
        "versions": ["1.0", "2.0"],
        "files": [
            {
                "filename": "sample_widget-1.0.zip",
                "yanked": True,
                "requires-python": ">=3.12",
            }
        ],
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
        Release("1.0", (Distribution("sample_widget-1.0.zip", True, ">=3.12"),)),
        Release("2.0", ()),
    )
    assert opener.calls == [(URL, 15)]
    assert opener.accepted == [MEDIA_TYPE]


@pytest.mark.parametrize(
    "name",
    ["../package", "bad%2fpath", "bad@host", "-leading", "name:123", "bad\nname"]
    # Valid as a project name, but shaped like a provider key.
    + ["sk-or-v1-" + "a" * 40],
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
    "data", [b"{", b'{"files": [], "files": []}', b'{"files": NaN}', b"\xff"]
)
def test_index_strict_json(data: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        python_index, "build_opener", lambda *handlers: FakeOpener(Response(data, URL))
    )
    with pytest.raises(IndexErrorResponse, match="Invalid package index JSON"):
        PyPIClient().releases("sample-widget")


def test_index_redirect_and_transport_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    other = "https://example.invalid/simple/sample-widget/"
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


@pytest.mark.parametrize(
    "media_type",
    [
        None,
        "",
        "application/json",
        "text/html",
        "application/vnd.pypi.simple.v1+html",
        "application/vnd.pypi.simple.v2+json",
    ],
)
def test_index_rejects_unexpected_media_types(
    media_type: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b'{"name":"sample-widget","files":[]}'
    monkeypatch.setattr(
        python_index,
        "build_opener",
        lambda *handlers: FakeOpener(Response(data, URL, media_type)),
    )
    with pytest.raises(IndexErrorResponse, match="unexpected media type"):
        PyPIClient().releases("sample-widget")


def test_index_media_type_ignores_case_and_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = b'{"name":"sample-widget","files":[]}'
    media_type = "Application/Vnd.PyPI.Simple.V1+JSON; charset=utf-8"
    monkeypatch.setattr(
        python_index,
        "build_opener",
        lambda *handlers: FakeOpener(Response(data, URL, media_type)),
    )
    assert PyPIClient().releases("sample-widget") == ()


@pytest.mark.parametrize("second", ["text/html", MEDIA_TYPE])
@pytest.mark.parametrize("expected_first", [True, False])
def test_index_rejects_repeated_content_type_headers(
    second: str, expected_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, last = (MEDIA_TYPE, second) if expected_first else (second, MEDIA_TYPE)
    response = Response(b'{"name":"sample-widget","files":[]}', URL, first)
    response.headers["Content-Type"] = last
    monkeypatch.setattr(
        python_index, "build_opener", lambda *handlers: FakeOpener(response)
    )
    with pytest.raises(IndexErrorResponse, match="unexpected media type"):
        PyPIClient().releases("sample-widget")


def test_index_checks_the_response_against_the_requested_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = b'{"name":"other-widget","files":[]}'
    monkeypatch.setattr(
        python_index, "build_opener", lambda *handlers: FakeOpener(Response(data, URL))
    )
    with pytest.raises(IndexErrorResponse, match="another project"):
        PyPIClient().releases("sample-widget")


def test_index_download_stops_at_the_size_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(data: bytes, *, package: str) -> None:
        raise AssertionError("An oversized download reached the parser")

    response = Response(b"x" * 200_000, URL)
    # Keep the position readable after the client closes the response.
    monkeypatch.setattr(response, "close", lambda: None)
    monkeypatch.setattr(python_index, "MAX_INDEX_BYTES", 10)
    monkeypatch.setattr(python_index, "parse_simple_index", unexpected)
    monkeypatch.setattr(
        python_index, "build_opener", lambda *handlers: FakeOpener(response)
    )
    with pytest.raises(IndexErrorResponse, match="exceeded 16 MiB"):
        PyPIClient().releases("sample-widget")
    assert response.tell() == 11


class InterruptedResponse(Response):
    """Deliver the first bytes, then lose the connection."""

    def read1(self, size: int | None = -1, /) -> bytes:
        if self.tell():
            raise IncompleteRead(b"partial")
        return super().read1(8)


@pytest.mark.parametrize(
    "outcome",
    [
        IncompleteRead(b"partial"),
        InterruptedResponse(b'{"name":"sample-widget","files":[]}', URL),
    ],
    ids=["while-opening", "while-reading"],
)
def test_index_interrupted_download_is_a_request_failure(
    outcome: Response | Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        python_index, "build_opener", lambda *handlers: FakeOpener(outcome)
    )
    with pytest.raises(IndexErrorResponse, match="request failed"):
        PyPIClient().releases("sample-widget")
    if isinstance(outcome, Response):
        assert outcome.closed


def test_index_deadline_is_checked_after_the_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = Response(b'{"name":"sample-widget","files":[]}', URL)
    monkeypatch.setattr(
        python_index, "build_opener", lambda *handlers: FakeOpener(response)
    )
    # Start, before the data, before the end of the data, after the download.
    clock = iter((0.0, 0.5, 0.5, 2.0))
    monkeypatch.setattr(python_index, "monotonic", lambda: next(clock))
    with pytest.raises(IndexErrorResponse, match="deadline expired"):
        PyPIClient().releases("sample-widget", timeout=1)


def test_index_size_and_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_index, "MAX_INDEX_BYTES", 10)
    monkeypatch.setattr(
        python_index,
        "build_opener",
        lambda *handlers: FakeOpener(Response(b"x" * 11, URL)),
    )
    with pytest.raises(IndexErrorResponse, match="exceeded 16 MiB"):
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
            return Response(b'{"name":"sample-widget","files":[]}', URL)

    monkeypatch.setattr(python_index, "build_opener", lambda *handlers: BlockedOpener())
    try:
        with pytest.raises(IndexErrorResponse, match="deadline expired"):
            PyPIClient().releases("sample-widget", timeout=0.02)
        assert not returned.is_set()
    finally:
        release.set()
        assert returned.wait(2)


@pytest.mark.parametrize(
    ("answer", "temporary"),
    [
        *(
            (HTTPError(URL, status, "made up", Message(), None), status in SHORT)
            for status in (400, 403, 404, 408, 410, 429, 500, 502, 503, 504)
        ),
        (OSError("no connection"), True),
        (TimeoutError(), True),
        (IncompleteRead(b""), True),
        (Response(b"{", URL), False),
        (Response(b"{}", "https://other.invalid/"), False),
    ],
)
def test_only_errors_that_can_pass_are_called_temporary(
    monkeypatch: pytest.MonkeyPatch, answer: Response | Exception, temporary: bool
) -> None:
    opener = FakeOpener(answer)
    monkeypatch.setattr(python_index, "build_opener", lambda *handlers: opener)
    with pytest.raises(IndexErrorResponse) as error:
        PyPIClient().releases("sample-widget")
    assert error.value.temporary is temporary
    # The client itself never repeats a request.
    assert len(opener.calls) == 1
