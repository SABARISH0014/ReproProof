"""Open one HTTPS connection, also if the addresses of one kind do not answer.

Some networks announce IPv6 but lose everything that is sent over it. Python would try
all IPv6 addresses first and use up the whole time there. Here IPv6 and IPv4 take turns.

Only opening is tried again. Nothing of a request is sent before TLS is ready, and this
module never sends a request at all.
"""

import socket
import ssl
from collections.abc import Callable, Sequence
from http.client import HTTPSConnection
from threading import Lock
from time import monotonic
from typing import Any

# For one address: the connection and TLS together.
ATTEMPT_SECONDS = 5.0

# Gets the host name and the seconds that were lost to IPv6.
Note = Callable[[str, float], None]


def no_note(host: str, seconds: float) -> None:
    """For callers that keep no record."""


class Ipv4Fallbacks:
    """How often IPv4 had to replace IPv6 in one job. It never holds an address."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._found: list[tuple[str, float]] = []

    def note(self, host: str, seconds: float) -> None:
        # Connections are opened in threads of their own.
        with self._lock:
            self._found.append((host, seconds))

    def record(self) -> list[dict[str, object]]:
        with self._lock:
            return [
                {"host": host, "lost_seconds": round(seconds, 6)}
                for host, seconds in self._found
            ]


def _in_turn(found: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """Let the kinds of addresses take turns. The system's first choice stays first."""
    kinds: dict[int, list[tuple[Any, ...]]] = {}
    for item in found:
        kinds.setdefault(item[0], []).append(item)
    longest = max(map(len, kinds.values()), default=0)
    return [
        items[place]
        for place in range(longest)
        for items in kinds.values()
        if place < len(items)
    ]


def _attempt(
    address: tuple[Any, ...], host: str, context: ssl.SSLContext, seconds: float
) -> ssl.SSLSocket:
    family, kind, protocol, _, place = address
    end = monotonic() + seconds
    plain = socket.socket(family, kind, protocol)
    try:
        plain.settimeout(seconds)
        plain.connect(place)
        plain.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        left = end - monotonic()
        if left <= 0:
            raise TimeoutError
        # This is the limit of the whole handshake, not of each of its steps.
        plain.settimeout(left)
        return context.wrap_socket(plain, server_hostname=host)
    except BaseException:
        plain.close()
        raise


def open_tls(
    host: str, port: int, context: ssl.SSLContext, timeout: float, note: Note
) -> ssl.SSLSocket:
    """Return a connection whose certificate was checked, within `timeout` seconds."""
    end = monotonic() + timeout
    lost, ipv6_failed = 0.0, False
    problem: OSError = OSError("The host has no address")
    for address in _in_turn(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)):
        begun = monotonic()
        if begun >= end:
            raise TimeoutError
        try:
            ready = _attempt(address, host, context, min(ATTEMPT_SECONDS, end - begun))
        except ssl.SSLCertVerificationError:
            # The host answered, but it is not the right one. No other address may hide it.
            raise
        except OSError as error:
            problem = error
            if address[0] == socket.AF_INET6:
                ipv6_failed = True
                lost += monotonic() - begun
            continue
        if ipv6_failed and address[0] == socket.AF_INET:
            note(host, lost)
        return ready
    raise problem


class Connection(HTTPSConnection):
    """The standard class, except for how it opens its connection. It uses no proxy."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        timeout: float,
        context: ssl.SSLContext,
        note: Note = no_note,
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._seconds, self._tls, self._note = timeout, context, note

    def connect(self) -> None:
        self.sock = open_tls(self.host, self.port, self._tls, self._seconds, self._note)
        # From here on for each step, as in the standard class. The callers limit the total.
        self.sock.settimeout(self._seconds)
