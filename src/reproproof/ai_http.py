"""Send one HTTPS request to one fixed address, and nothing else.

There are no redirects, proxies or retries. The key goes only into its own header.
"""

import json
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from queue import Empty, Queue
from threading import Thread
from time import monotonic

from reproproof.ai_provider import (
    ApiKey,
    ErrorKind,
    InvalidJson,
    KeyRing,
    Limit,
    LimitReached,
    LiveProvider,
    ProviderError,
    Request,
    estimate_input_tokens,
    read_json,
)
from reproproof.ai_settings import ProviderSettings
from reproproof.connection import Connection, Note, no_note

# Everything that each request sends besides the body, the address and the key.
FIXED_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Accept-Encoding": "identity",
    "User-Agent": "ReproProof",
}
# The provider wants money. Nothing after this status can change what it means.
PAYMENT_STATUS = 402
MAX_REPLY_BYTES = 4 * 1024 * 1024
# Only these headers are kept. Others can name the account.
KEPT_HEADERS = frozenset(
    {
        "retry-after",
        "x-ratelimit-limit",
        "x-ratelimit-remaining",
        "x-ratelimit-reset",
        "x-ratelimit-limit-requests",
        "x-ratelimit-limit-tokens",
        "x-ratelimit-remaining-requests",
        "x-ratelimit-remaining-tokens",
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
    }
)


@dataclass(frozen=True)
class Target:
    host: str
    path: str
    key_header: str
    key_prefix: str = ""


@dataclass(frozen=True)
class Answer:
    status: int
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)
    # Why the rest of the reply is missing. The part may only be searched for keys.
    lost: ErrorKind | None = None


Sender = Callable[[Target, ApiKey, bytes, float], Answer]


class _Received:
    """What has arrived so far, also if the rest never does."""

    def __init__(self) -> None:
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.data = bytearray()

    def answer(self, lost: ErrorKind | None = None) -> Answer | None:
        """Return None if not even the headers arrived."""
        if self.status is None:
            return None
        return Answer(self.status, self.headers, bytes(self.data), lost)


def tls_context() -> ssl.SSLContext:
    """Check the certificate and the host name against the system's authorities.

    ssl.create_default_context() would also write the session secrets to a file if the
    variable SSLKEYLOGFILE is set.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_default_certs()
    return context


def _connect(host: str, timeout: float, note: Note = no_note) -> HTTPSConnection:
    return Connection(host, 443, timeout=timeout, context=tls_context(), note=note)


def https_post(
    target: Target,
    key: ApiKey,
    body: bytes,
    timeout: float,
    connect: Callable[[str, float], HTTPSConnection] = _connect,
) -> Answer:
    """Return the answer, whatever its status, or raise ProviderError.

    If only a part arrived, `lost` says why. The caller must search it for the user's
    keys before anything else, because such a key stops the job in any case.

    A demand for payment is returned as soon as its status arrives, without the rest. So
    it cannot get lost, and no other job sends a request while the rest is on its way.
    """
    deadline = monotonic() + timeout
    # Only the kind of an error leaves the thread. Its text could hold a header.
    done: Queue[Answer | ErrorKind] = Queue()
    received = _Received()

    def demanded() -> None:
        done.put(Answer(PAYMENT_STATUS, {}, b""))

    def run() -> None:
        try:
            connection = connect(target.host, timeout)
            done.put(
                _exchange(connection, target, key, body, deadline, demanded, received)
            )
        except TimeoutError:
            done.put(ErrorKind.TIMEOUT)
        except ssl.SSLCertVerificationError:
            done.put(ErrorKind.UNKNOWN)
        except (HTTPException, OSError):
            done.put(ErrorKind.UNAVAILABLE)
        except Exception:  # noqa: BLE001 - its text could hold a header
            done.put(ErrorKind.UNKNOWN)

    # The timeout of a socket is for each operation, so the wait is limited here too.
    Thread(target=run, daemon=True).start()
    try:
        result = done.get(timeout=timeout)
    except Empty:
        result = ErrorKind.TIMEOUT
    if isinstance(result, ErrorKind):
        part = received.answer(result)
        if part is None:
            raise ProviderError(result)
        return part
    return result


def noting_post(
    note: Note, target: Target, key: ApiKey, body: bytes, timeout: float
) -> Answer:
    """Do the same as `https_post`, and note if IPv4 had to replace IPv6."""
    return https_post(target, key, body, timeout, partial(_connect, note=note))


def _exchange(
    connection: HTTPSConnection,
    target: Target,
    key: ApiKey,
    body: bytes,
    deadline: float,
    demanded: Callable[[], None],
    received: _Received,
) -> Answer:
    class Response(HTTPResponse):
        """Tells about a demand for payment before the headers are read."""

        def __setattr__(self, name: str, value: object) -> None:
            super().__setattr__(name, value)
            if name == "status" and value == PAYMENT_STATUS:
                demanded()

    connection.response_class = Response
    try:
        # A debug level would print the headers.
        connection.set_debuglevel(0)
        connection.connect()
        if monotonic() >= deadline:
            # The caller has already been told that there was no answer.
            raise TimeoutError
        connection.putrequest("POST", target.path, skip_accept_encoding=True)
        for name, value in _headers(len(body)).items():
            connection.putheader(name, value)
        connection.putheader(target.key_header, target.key_prefix + key.reveal())
        connection.endheaders(body)
        response = connection.getresponse()
        if response.status == PAYMENT_STATUS:
            return Answer(PAYMENT_STATUS, {}, b"")
        # None if the reply came in chunks or without a length. It counts the bytes as
        # they are sent, also of a packed reply. Reading changes it.
        announced = response.length
        received.headers = {
            name.lower(): value
            for name, value in response.getheaders()
            if name.lower() in KEPT_HEADERS
        }
        received.status = response.status
        data = received.data
        while chunk := response.read1(65_536):
            data += chunk
            if monotonic() >= deadline:
                raise TimeoutError
            if len(data) > MAX_REPLY_BYTES:
                raise HTTPException
        # Python takes a lost connection for the end of the reply.
        cut = announced is not None and len(data) < announced
        lost = ErrorKind.UNAVAILABLE if response.status == 200 and cut else None
        return Answer(response.status, received.headers, bytes(data), lost)
    finally:
        connection.close()


def _headers(length: int) -> dict[str, str]:
    """Return our own headers for a body of this length, without that of the key."""
    return {**FIXED_HEADERS, "Content-Length": str(length)}


def head_lines(target: Target, length: int) -> list[str]:
    """Return every line that is sent before the body, but without the key itself."""
    return [
        f"POST {target.path} HTTP/1.1",
        f"Host: {target.host}",
        *(f"{name}: {value}" for name, value in _headers(length).items()),
        f"{target.key_header}: {target.key_prefix}",
    ]


class HttpProvider(LiveProvider):
    """What the adapters share. An adapter only translates the two bodies.

    The model and the address are fixed here, so that no request can change them.
    """

    def __init__(
        self,
        settings: ProviderSettings,
        target: Target,
        keys: KeyRing,
        sender: Sender,
    ) -> None:
        self.name = settings.model.provider
        self.own_keys = keys
        self.tokens_per_minute = settings.limits.tokens_per_minute
        self._model = settings.model
        self._target = target
        self._sender = sender
        # Fail early if there is no key for this provider.
        keys.key(self.name)

    def _post(self, request: Request, body: Mapping[str, object]) -> Answer:
        """Send the body once. The user's own keys may be in neither direction.

        `complete` checks the same before. It is repeated here for any other caller.
        """
        if request.model != self._model:
            raise ValueError("This adapter is for another model")
        tokens = estimate_input_tokens(request) + request.max_output_tokens
        if self.tokens_per_minute is not None and tokens > self.tokens_per_minute:
            raise LimitReached(Limit.MINUTE_TOKENS)
        data = json.dumps(body).encode()
        lines = head_lines(self._target, len(data))
        place = None
        if self.own_keys.found_in(data):
            place = "request body"
        elif any(self.own_keys.found_in(line) for line in lines):
            place = "request headers"
        if place is not None:
            # Only the place is named. A traceback must not hold the text either.
            del request, body, data, lines
            raise ProviderError(ErrorKind.OWN_KEY, place=place)
        key = self.own_keys.key(self.name)
        timeout = request.timeout_seconds
        if request.guard is not None:
            # The last step before sending, because all the work above takes time.
            timeout = min(timeout, request.guard())
        answer = self._sender(self._target, key, data, timeout)
        if self._has_own_key(answer):
            raise ProviderError(ErrorKind.OWN_KEY, status=answer.status)
        if answer.lost is not None:
            # After the search for keys, which must stop the job in any case. The rest was
            # lost on the way, so this must not look like a wrong answer of the model.
            raise ProviderError(answer.lost)
        return answer

    def _has_own_key(self, answer: Answer) -> bool:
        return self.own_keys.found_in(answer.body) or any(
            self.own_keys.found_in(value) for value in answer.headers.values()
        )


def error_object(answer: Answer) -> dict[str, object]:
    """Return the `error` object of a failed request, or an empty one."""
    try:
        value = read_json(answer.body)
    except InvalidJson:
        return {}
    error = value.get("error") if isinstance(value, dict) else None
    return error if isinstance(error, dict) else {}


def as_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise InvalidJson
    return value


def as_list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise InvalidJson
    return value


def or_empty(value: object, empty: object) -> object:
    """Read null as empty. Anything else, such as false, keeps its wrong type."""
    return empty if value is None else value


def only_item(value: object) -> dict[str, object]:
    items = as_list(value)
    if len(items) != 1:
        raise InvalidJson
    return as_dict(items[0])
