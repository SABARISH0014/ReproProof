"""Versions of a package from the public npm registry, read as untrusted data."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from reproproof.connection import Note, no_note
from reproproof.credential_patterns import contains_credentials
from reproproof.environment import _invalid_constant, _unique_object
from reproproof.npm_lockfile import REGISTRY, valid_name
from reproproof.npm_versions import read_version
from reproproof.python_index import IndexErrorResponse, _InTurnHTTPS, _NoRedirects

REGISTRY_TIMEOUT = 15.0
MAX_BYTES = 16 * 1024 * 1024
MAX_VALUES = 64
MAX_OPTIONAL = 256
# The short form holds all that an install needs, and no readme.
MEDIA_TYPE = "application/vnd.npm.install-v1+json"


class RegistryUnavailable(ValueError):
    """The registry gave no usable answer. This says nothing about the package."""

    def __init__(
        self, message: str, *, temporary: bool = False, late: bool = False
    ) -> None:
        super().__init__(message)
        self.temporary = temporary
        # It did not answer in the time that we gave it, which can be too short.
        self.late = late


@dataclass(frozen=True)
class NpmRelease:
    version: str
    os: tuple[str, ...] = ()
    cpu: tuple[str, ...] = ()
    libc: tuple[str, ...] = ()
    node: str | None = None
    optional: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class NpmPackage:
    name: str
    releases: tuple[NpmRelease, ...]
    latest: str | None = None
    # All names, such as "latest" or "next", that stand for a version that exists.
    tags: frozenset[str] = frozenset()


class RegistryClient(Protocol):
    def package(self, name: str, *, timeout: float) -> NpmPackage | None:
        """Return None if the registry has no such package."""


def _texts(value: object) -> tuple[str, ...]:
    values = [value] if isinstance(value, str) else value
    if value is None:
        return ()
    if (
        not isinstance(values, list)
        or len(values) > MAX_VALUES
        or not all(isinstance(item, str) and 0 < len(item) <= 64 for item in values)
    ):
        raise ValueError("Invalid list")
    return tuple(values)


def _release(version: str, entry: object) -> NpmRelease:
    if not isinstance(entry, dict) or entry.get("version") != version:
        raise ValueError("Invalid version")
    engines = entry.get("engines")
    node = engines.get("node") if isinstance(engines, dict) else None
    optional = entry.get("optionalDependencies") or {}
    if (
        not isinstance(optional, dict)
        or len(optional) > MAX_OPTIONAL
        or not all(isinstance(text, str) for text in optional.values())
    ):
        raise ValueError("Invalid optional packages")
    return NpmRelease(
        version,
        _texts(entry.get("os")),
        _texts(entry.get("cpu")),
        _texts(entry.get("libc")),
        node if isinstance(node, str) else None,
        tuple(optional.items()),
    )


def parse_package(data: bytes, name: str) -> NpmPackage:
    """Read one answer. A single version that cannot be read is left out."""
    if len(data) > MAX_BYTES:
        raise RegistryUnclear("The answer of the npm registry is too large")
    try:
        found: Any = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant,
        )
    except (ValueError, RecursionError) as error:
        raise RegistryUnavailable("The npm registry sent invalid JSON") from error
    versions = found.get("versions") if isinstance(found, dict) else None
    if not isinstance(versions, dict) or found.get("name") != name:
        raise RegistryUnavailable("The npm registry sent an unusable answer")
    releases = []
    for version, entry in versions.items():
        if read_version(version) is None:
            continue
        try:
            releases.append(_release(version, entry))
        except ValueError:
            continue
    tags = found.get("dist-tags")
    tags = tags if isinstance(tags, dict) else {}
    latest = tags.get("latest")
    return NpmPackage(
        name,
        tuple(releases),
        latest if isinstance(latest, str) else None,
        frozenset(
            tag
            for tag, version in tags.items()
            if isinstance(version, str) and version in versions
        ),
    )


class RegistryUnclear(ValueError):
    """An answer that would be the same every time, so it is no outage."""


class NpmRegistryClient:
    """One fixed address, without redirects and without a proxy of the environment."""

    def __init__(self, note: Note = no_note) -> None:
        self._note = note

    def package(self, name: str, *, timeout: float) -> NpmPackage | None:
        if not valid_name(name) or contains_credentials(name):
            raise RegistryUnclear("The npm registry is not asked about this name")
        timeout = min(timeout, REGISTRY_TIMEOUT)
        late = RegistryUnavailable(
            "The npm registry took too long", temporary=True, late=True
        )
        if timeout <= 0:
            raise late
        deadline = monotonic() + timeout
        done: Queue[NpmPackage | Exception | None] = Queue(maxsize=1)

        def fetch() -> None:
            try:
                done.put(self._fetch(name, timeout, deadline))
            except Exception as error:  # noqa: BLE001 - raised again by the caller
                done.put(error)

        # The timeout of a socket holds for one operation only, not for the whole answer.
        Thread(target=fetch, daemon=True).start()
        try:
            answer = done.get(timeout=timeout)
        except Empty:
            raise late from None
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _fetch(self, name: str, timeout: float, deadline: float) -> NpmPackage | None:
        url = REGISTRY + name.replace("/", "%2f")
        request = Request(
            url,
            headers={"Accept": MEDIA_TYPE, "User-Agent": "ReproProof (npm metadata)"},
        )
        opener = build_opener(
            ProxyHandler({}), _NoRedirects(), _InTurnHTTPS(self._note)
        )
        data = bytearray()
        try:
            with opener.open(request, timeout=timeout) as response:
                if (
                    response.geturl() != url
                    or response.headers.get_content_type() != MEDIA_TYPE
                ):
                    raise RegistryUnavailable("The npm registry sent another document")
                while chunk := response.read1(65_536):
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise RegistryUnclear(
                            "The answer of the npm registry is too large"
                        )
                    if monotonic() >= deadline:
                        raise RegistryUnavailable(
                            "The npm registry took too long", temporary=True, late=True
                        )
                length = response.headers.get("Content-Length")
                if length is not None and length != str(len(data)):
                    raise RegistryUnavailable(
                        "The answer of the npm registry was cut off", temporary=True
                    )
        except IndexErrorResponse as error:
            raise RegistryUnavailable("The npm registry sent a redirect") from error
        except HTTPError as error:
            if error.code == 404:
                return None
            raise RegistryUnavailable(
                "The npm registry refused the request",
                temporary=error.code in (408, 429) or error.code >= 500,
            ) from error
        except (HTTPException, OSError) as error:
            raise RegistryUnavailable(
                "The npm registry could not be reached",
                temporary=True,
                late=isinstance(getattr(error, "reason", error), TimeoutError),
            ) from error
        return parse_package(bytes(data), name)


class JobRegistry:
    """One answer for each package and job, with one second try after an outage."""

    def __init__(self, client: RegistryClient, time_left: Callable[[], float]) -> None:
        self._client, self._time_left = client, time_left
        self._answers: dict[str, NpmPackage | None] = {}

    def package(self, name: str) -> NpmPackage | None:
        if name not in self._answers:
            try:
                answer = self._client.package(name, timeout=self._time_left())
            except RegistryUnavailable as error:
                if not error.temporary or self._time_left() <= 0:
                    raise
                try:
                    answer = self._client.package(name, timeout=self._time_left())
                except RegistryUnavailable as again:
                    # A lost connection stays one, if the second try had too little time.
                    raise error if again.late else again from None
            self._answers[name] = answer
        return self._answers[name]
