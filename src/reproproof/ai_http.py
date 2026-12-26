"""Send one HTTPS request to one fixed address, and nothing else.

There are no redirects, proxies or retries. The key goes only into its own header.
"""

import json
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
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


Sender = Callable[[Target, ApiKey, bytes, float], Answer]


def tls_context() -> ssl.SSLContext:
    """Check the certificate and the host name against the system's authorities.

    ssl.create_default_context() would also write the session secrets to a file if the
    variable SSLKEYLOGFILE is set.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_default_certs()
    return context


def _connect(host: str, timeout: float) -> HTTPSConnection:
    return HTTPSConnection(host, 443, timeout=timeout, context=tls_context())


def https_post(
    target: Target,
    key: ApiKey,
    body: bytes,
    timeout: float,
    connect: Callable[[str, float], HTTPSConnection] = _connect,
) -> Answer:
    """Return the answer, whatever its status, or raise ProviderError."""
    deadline = monotonic() + timeout
    # Only the kind of an error leaves the thread. Its text could hold a header.
    done: Queue[Answer | ErrorKind] = Queue(maxsize=1)

    def run() -> None:
        try:
            done.put(
                _exchange(connect(target.host, timeout), target, key, body, deadline)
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
        raise ProviderError(result)
    return result


def _exchange(
    connection: HTTPSConnection,
    target: Target,
    key: ApiKey,
    body: bytes,
    deadline: float,
) -> Answer:
    try:
        # A debug level would print the headers.
        connection.set_debuglevel(0)
        connection.connect()
        if monotonic() >= deadline:
            # The caller has already been told that there was no answer.
            raise TimeoutError
        connection.putrequest("POST", target.path, skip_accept_encoding=True)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Accept", "application/json")
        connection.putheader("Accept-Encoding", "identity")
        connection.putheader("User-Agent", "ReproProof")
        connection.putheader("Content-Length", str(len(body)))
        connection.putheader(target.key_header, target.key_prefix + key.reveal())
        connection.endheaders(body)
        response = connection.getresponse()
        data = bytearray()
        while chunk := response.read1(65_536):
            if monotonic() >= deadline:
                raise TimeoutError
            data += chunk
            if len(data) > MAX_REPLY_BYTES:
                raise HTTPException
        headers = {
            name.lower(): value
            for name, value in response.getheaders()
            if name.lower() in KEPT_HEADERS
        }
        return Answer(response.status, headers, bytes(data))
    finally:
        connection.close()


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
        if self.own_keys.found_in(data):
            del request, body, data
            raise ProviderError(ErrorKind.OWN_KEY)
        key = self.own_keys.key(self.name)
        answer = self._sender(self._target, key, data, request.timeout_seconds)
        if self._has_own_key(answer):
            raise ProviderError(ErrorKind.OWN_KEY, status=answer.status)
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
