"""Bounded release metadata from the official Python package index."""

import json
import re
from dataclasses import dataclass
from http.client import HTTPException
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from typing import Any, Protocol
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from packaging.utils import (
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)
from packaging.version import Version

from reproproof.credential_patterns import contains_credentials
from reproproof.environment import _invalid_constant, _unique_object

INDEX_TIMEOUT = 15.0
MAX_INDEX_BYTES = 16 * 1024 * 1024
TOO_LARGE = "Package index response exceeded 16 MiB"
MEDIA_TYPE = "application/vnd.pypi.simple.v1+json"
API_VERSION = re.compile(r"1\.(?:0|[1-9][0-9]*)")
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


def _api_version_supported(obj: dict[str, Any]) -> bool:
    meta = obj.get("meta", {})
    if not isinstance(meta, dict):
        return False
    # The specification requires a missing version to be read as 1.0.
    version = meta.get("api-version", "1.0")
    return isinstance(version, str) and API_VERSION.fullmatch(version) is not None


def _distribution(entry: object) -> Distribution:
    if not isinstance(entry, dict):
        raise IndexErrorResponse("Package index file metadata is invalid")
    filename = entry.get("filename")
    yanked = entry.get("yanked", False)
    requires_python = entry.get("requires-python")
    if (
        not isinstance(filename, str)
        or not 1 <= len(filename) <= 255
        or not filename.isascii()
        or not filename.isprintable()
        or any(char in filename for char in "/\\:")
        or not (type(yanked) is bool or (isinstance(yanked, str) and yanked))
        or (
            requires_python is not None
            and (not isinstance(requires_python, str) or len(requires_python) > 256)
        )
    ):
        raise IndexErrorResponse("Package index file metadata is invalid")
    return Distribution(filename, bool(yanked), requires_python)


def _file_version(filename: str, package: str) -> Version | None:
    """Return the file's version, or None when the file cannot be used."""
    try:
        if filename.endswith(".whl"):
            name, version, _, _ = parse_wheel_filename(filename)
        else:
            name, version = parse_sdist_filename(filename)
    except ValueError:
        return None
    return version if name == package else None


def parse_simple_index(data: bytes, *, package: str) -> tuple[Release, ...]:
    """Read one project from a Simple API v1 JSON response, live or recorded.

    A malformed or contradictory response is refused. A single file that cannot
    be tied to a release of the package is left out.
    """
    if len(data) > MAX_INDEX_BYTES:
        raise IndexErrorResponse(TOO_LARGE)
    try:
        obj = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant,
        )
    except (ValueError, RecursionError) as error:
        raise IndexErrorResponse("Invalid package index JSON") from error
    if not isinstance(obj, dict):
        raise IndexErrorResponse("Package index response is not an object")
    if not _api_version_supported(obj):
        raise IndexErrorResponse("Package index API version is unsupported")
    package = canonicalize_name(package)
    name = obj.get("name")
    if (
        not isinstance(name, str)
        # Some non-ASCII letters lowercase to ASCII ones.
        or not name.isascii()
        or canonicalize_name(name) != package
    ):
        raise IndexErrorResponse("Package index response names another project")
    entries = obj.get("files")
    if not isinstance(entries, list):
        raise IndexErrorResponse("Package index response has no file list")
    labels = obj.get("versions", [])
    if not isinstance(labels, list) or not all(isinstance(v, str) for v in labels):
        raise IndexErrorResponse("Package index version list is invalid")

    # Equal versions can be spelled differently (1.0 and 1.0.0). Keep the
    # lowest spelling so the result does not depend on response order.
    spelling: dict[Version, str] = {}
    files: dict[Version, list[Distribution]] = {}
    for label in labels:
        try:
            version = Version(label)
        except ValueError:
            continue
        spelling[version] = min(spelling.get(version, str(version)), str(version))
        files.setdefault(version, [])

    seen: dict[str, Distribution] = {}
    for entry in entries:
        file = _distribution(entry)
        # Compare before skipping, so a conflict is found in any order.
        if seen.setdefault(file.filename, file) != file:
            raise IndexErrorResponse("Package index has conflicting file records")
    for file in seen.values():
        # The selector reads an empty requirement as compatible with everything.
        if file.requires_python is not None and not file.requires_python.strip():
            continue
        file_version = _file_version(file.filename, package)
        if file_version is None:
            continue
        if "versions" in obj:
            if file_version not in files:
                continue
        else:
            text = str(file_version)
            spelling[file_version] = min(spelling.get(file_version, text), text)
        files.setdefault(file_version, []).append(file)
    return tuple(
        Release(
            spelling[version],
            tuple(sorted(files[version], key=lambda file: file.filename)),
        )
        for version in sorted(files)
    )


class PyPIClient:
    def releases(
        self, package: str, *, timeout: float = INDEX_TIMEOUT
    ) -> tuple[Release, ...]:
        if not PROJECT_NAME.fullmatch(package) or contains_credentials(package):
            raise IndexErrorResponse("Invalid normalized package name")
        timeout = min(timeout, INDEX_TIMEOUT)
        if timeout <= 0:
            raise IndexErrorResponse("Package index deadline expired")
        url = f"https://pypi.org/simple/{package}/"
        deadline = monotonic() + timeout
        completed: Queue[tuple[Release, ...] | Exception] = Queue(maxsize=1)

        def fetch() -> None:
            try:
                result = self._fetch(package, url, timeout, deadline)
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

    def _fetch(
        self, package: str, url: str, timeout: float, deadline: float
    ) -> tuple[Release, ...]:
        # The endpoint is fixed, redirects and environment proxies are disabled.
        request = Request(
            url,
            headers={
                "Accept": MEDIA_TYPE,
                "User-Agent": "ReproProof (Python repair metadata)",
            },
        )
        opener = build_opener(ProxyHandler({}), _NoRedirects())
        data = bytearray()
        try:
            with opener.open(request, timeout=timeout) as response:
                if response.geturl() != url:
                    raise IndexErrorResponse("Package index returned an unexpected URL")
                if (
                    len(response.headers.get_all("Content-Type", [])) != 1
                    or response.headers.get_content_type() != MEDIA_TYPE
                ):
                    raise IndexErrorResponse(
                        "Package index returned an unexpected media type"
                    )
                while True:
                    if monotonic() >= deadline:
                        raise IndexErrorResponse("Package index deadline expired")
                    chunk = response.read1(min(65_536, MAX_INDEX_BYTES + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > MAX_INDEX_BYTES:
                        raise IndexErrorResponse(TOO_LARGE)
        except (HTTPException, OSError) as error:
            raise IndexErrorResponse("Package index request failed") from error
        if monotonic() >= deadline:
            raise IndexErrorResponse("Package index deadline expired")
        return parse_simple_index(bytes(data), package=package)
