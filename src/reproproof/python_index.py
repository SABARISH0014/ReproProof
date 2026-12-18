"""Bounded release metadata from the official Python package index."""

import json
import re
from dataclasses import dataclass
from http.client import HTTPException
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from typing import Protocol
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from reproproof.credential_patterns import contains_credentials
from reproproof.environment import _invalid_constant, _unique_object

INDEX_TIMEOUT = 15.0
MAX_INDEX_BYTES = 8 * 1024 * 1024
PROJECT_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,126}[a-z0-9])?\Z")


class IndexErrorResponse(ValueError):
    """Index input or response was unsuitable for candidate selection."""


@dataclass(frozen=True)
class Distribution:
    filename: str
    yanked: bool = False
    requires_python: str | None = None


@dataclass(frozen=True)
class Release:
    version: str
    files: tuple[Distribution, ...]


class IndexClient(Protocol):
    def releases(
        self, package: str, *, timeout: float = INDEX_TIMEOUT
    ) -> tuple[Release, ...]: ...


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        raise IndexErrorResponse("Package index redirects are not allowed")


def _parse_releases(data: bytes) -> tuple[Release, ...]:
    try:
        obj = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant,
        )
    except (ValueError, RecursionError) as error:
        raise IndexErrorResponse("Invalid package index JSON") from error
    if not isinstance(obj, dict) or not isinstance(
        versions := obj.get("releases"), dict
    ):
        raise IndexErrorResponse("Package index response has no release mapping")
    releases = []
    for version, entries in versions.items():
        if not isinstance(entries, list):
            raise IndexErrorResponse("Package index release has invalid file metadata")
        files = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise IndexErrorResponse("Package index file metadata is invalid")
            filename = entry.get("filename")
            yanked = entry.get("yanked")
            requires_python = entry.get("requires_python")
            if (
                not isinstance(filename, str)
                or not 1 <= len(filename) <= 255
                or not filename.isascii()
                or not filename.isprintable()
                or any(char in filename for char in "/\\:")
                or type(yanked) is not bool
                or (
                    requires_python is not None
                    and (
                        not isinstance(requires_python, str)
                        or len(requires_python) > 256
                    )
                )
            ):
                raise IndexErrorResponse("Package index file metadata is invalid")
            files.append(Distribution(filename, yanked, requires_python))
        releases.append(Release(version, tuple(files)))
    return tuple(releases)


class PyPIClient:
    def releases(
        self, package: str, *, timeout: float = INDEX_TIMEOUT
    ) -> tuple[Release, ...]:
        if not PROJECT_NAME.fullmatch(package) or contains_credentials(package):
            raise IndexErrorResponse("Invalid normalized package name")
        timeout = min(timeout, INDEX_TIMEOUT)
        if timeout <= 0:
            raise IndexErrorResponse("Package index deadline expired")
        url = f"https://pypi.org/pypi/{package}/json"
        deadline = monotonic() + timeout
        completed: Queue[tuple[Release, ...] | Exception] = Queue(maxsize=1)

        def fetch() -> None:
            try:
                result = self._fetch(url, timeout, deadline)
            except Exception as error:  # noqa: BLE001 - re-raised on the calling thread
                completed.put(error)
            else:
                completed.put(result)

        # urllib's socket timeout is per operation. Bound the caller's wait even
        # when DNS, response headers, or a streaming read use the entire budget.
        Thread(target=fetch, daemon=True).start()
        try:
            result = completed.get(timeout=timeout)
        except Empty as error:
            raise IndexErrorResponse("Package index deadline expired") from error
        if isinstance(result, Exception):
            raise result
        return result

    def _fetch(self, url: str, timeout: float, deadline: float) -> tuple[Release, ...]:
        # The endpoint is fixed, redirects and environment proxies are disabled.
        request = Request(
            url, headers={"User-Agent": "ReproProof (Python repair metadata)"}
        )
        opener = build_opener(ProxyHandler({}), _NoRedirects())
        data = bytearray()
        try:
            with opener.open(request, timeout=timeout) as response:
                if response.geturl() != url:
                    raise IndexErrorResponse("Package index returned an unexpected URL")
                while True:
                    if monotonic() >= deadline:
                        raise IndexErrorResponse("Package index deadline expired")
                    chunk = response.read1(min(65_536, MAX_INDEX_BYTES + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > MAX_INDEX_BYTES:
                        raise IndexErrorResponse(
                            "Package index response exceeded 8 MiB"
                        )
        except (HTTPException, OSError) as error:
            raise IndexErrorResponse("Package index request failed") from error
        if monotonic() >= deadline:
            raise IndexErrorResponse("Package index deadline expired")
        return _parse_releases(bytes(data))
