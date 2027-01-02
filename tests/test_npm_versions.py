"""Versions, ranges and answers of the registry, without a network."""

import json
import random
import shutil
import subprocess
from email.message import Message
from io import BytesIO
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler

import pytest
from test_npm_run import needs_tools, real_semver

from reproproof import npm_registry
from reproproof.npm_registry import (
    MAX_BYTES,
    MEDIA_TYPE,
    JobRegistry,
    NpmPackage,
    NpmRegistryClient,
    RegistryUnavailable,
    RegistryUnclear,
    parse_package,
)
from reproproof.npm_versions import allowed, distance, read_version, satisfies


@pytest.mark.parametrize(
    ("version", "text", "wanted"),
    [
        ("1.2.3", "1.2.3", True),
        ("1.9.0", "^1.2.3", True),
        ("2.0.0", "^1.2.3", False),
        ("0.3.0", "^0.2.3", False),
        ("0.0.4", "^0.0.3", False),
        ("1.3.0", "~1.2.3", False),
        ("26.15.0", "^18.17.0 || ^20.3.0 || >=21.0.0", True),
        ("26.15.0", ">=18 <26", False),
        ("2.0.0-beta.1", "^1.2.3", False),
        ("2.0.0-beta.1", ">=1.0.0", False),
        ("2.0.0-beta.2", ">=2.0.0-beta.1", True),
        ("1.0.0", "latest", None),
        ("1.0.0", "x.0.2", None),
        ("1.0.0", "1" * 2000, None),
    ],
)
def test_ranges(version: str, text: str, wanted: bool | None) -> None:
    found = read_version(version)
    assert found is not None
    assert satisfies(found, text) is wanted


@pytest.mark.parametrize("text", ["1.2", "v1.2.3", "01.2.3", "1.2.3 ", "", "latest"])
def test_only_exact_versions_are_versions(text: str) -> None:
    assert read_version(text) is None


@needs_tools
def test_ranges_are_read_as_npm_reads_them() -> None:
    dice = random.Random(33)

    def number() -> str:
        return dice.choice(["0", "1", "2", "3", "10"])

    def version() -> str:
        pre = dice.choice(["", "", "", "-beta.1", "-beta.2", "-rc"])
        return ".".join([dice.choice("123"), number(), number()]) + pre

    def part() -> str:
        size = dice.randint(1, 3)
        # Behind an open number npm is not consistent, and our answer is "unclear".
        numbers = [number() for _ in range(size - 1)] + [dice.choice(["1", "x", "*"])]
        return ".".join(numbers)

    def one() -> str:
        if dice.random() < 0.15:
            return f"{part()} - {version()}"
        signs = ["", "^", "~", ">", ">=", "<", "<=", "=", "> ", ">= "]
        return " ".join(
            dice.choice(signs) + dice.choice([part, version])()
            for _ in range(dice.randint(1, 2))
        )

    cases = [
        (version(), " || ".join(one() for _ in range(dice.randint(1, 2))))
        for _ in range(5000)
    ]
    program = (
        "const s = require(process.argv[1]);"
        "const c = JSON.parse(require('fs').readFileSync(0));"
        "console.log(JSON.stringify(c.map(([v, r]) =>"
        " s.validRange(r) === null ? null : s.satisfies(v, r))));"
    )
    answer = subprocess.run(
        [shutil.which("node") or "", "-e", program, real_semver().as_posix()],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        check=True,
    )
    wanted = json.loads(answer.stdout)
    assert wanted.count(True) > 500 and wanted.count(False) > 500
    for (text, limits), right in zip(cases, wanted, strict=True):
        found = read_version(text)
        assert found is not None
        assert satisfies(found, limits) is right, (text, limits)


def test_lists_of_systems() -> None:
    assert allowed((), "linux") and allowed(("any",), "linux")
    assert allowed(("darwin", "linux"), "linux")
    assert not allowed(("darwin",), "linux")
    assert allowed(("!darwin",), "linux") and not allowed(("!linux",), "linux")


def test_the_nearest_version_comes_first() -> None:
    def order(base: str, *versions: str) -> list[str]:
        start = read_version(base)
        assert start is not None
        found = {text: read_version(text) for text in versions}
        return sorted(found, key=lambda text: distance(found[text], start))  # type: ignore[arg-type]

    assert order("1.2.3", "2.0.0", "1.3.0", "1.2.2", "1.2.4", "1.2.5") == [
        *("1.2.4", "1.2.2", "1.2.5", "1.3.0", "2.0.0")
    ]
    assert order("7.9.0", "7.0.0", "8.0.0", "7.4.0") == ["7.4.0", "7.0.0", "8.0.0"]


def answer(name: str = "sample-widget", /, **versions: Any) -> bytes:
    entries = {
        key.replace("_", "."): {"version": key.replace("_", "."), **value}
        for key, value in versions.items()
    }
    return json.dumps(
        {"name": name, "dist-tags": {"latest": "2.0.0"}, "versions": entries}
    ).encode()


def test_an_answer_of_the_registry() -> None:
    versions: dict[str, Any] = {
        "1_0_0": {"os": ["linux"], "cpu": "x64", "engines": {"node": ">=8"}},
        "2_0_0": {"libc": ["glibc"], "optionalDependencies": {"a": "^1.0.0"}},
        # These two cannot be read, and only they are left out.
        "3_0_0": {"os": [1]},
        "4_0_0": {"optionalDependencies": {"a": {}}},
        "not-a-version": {},
    }
    package = parse_package(answer(**versions), "sample-widget")
    first, second = package.releases
    assert (first.os, first.cpu, first.node) == (("linux",), ("x64",), ">=8")
    assert (second.libc, second.optional) == (("glibc",), (("a", "^1.0.0"),))
    assert package.latest == "2.0.0" and package.tags == {"latest"}
    data = json.loads(answer(**versions))
    data["dist-tags"] = {"next": "1.0.0", "old": "0.1.0", "odd": [1]}
    found = parse_package(json.dumps(data).encode(), "sample-widget")
    assert found.latest is None and found.tags == {"next"}


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"[]",
        b'{"name": "sample-widget"}',
        b'{"name": "sample-widget", "versions": []}',
        b'{"name": "sample-widget", "versions": {}, "versions": {}}',
        answer("another"),
    ],
)
def test_an_unusable_answer_is_an_outage(data: bytes) -> None:
    with pytest.raises(RegistryUnavailable):
        parse_package(data, "sample-widget")


def test_a_very_large_answer_is_no_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    data = b" " * (MAX_BYTES + 1)
    with pytest.raises(RegistryUnclear):
        parse_package(data, "sample-widget")
    client(monkeypatch, Response(data, URL))
    with pytest.raises(RegistryUnclear):
        NpmRegistryClient().package("sample-widget", timeout=5)


class Response(BytesIO):
    def __init__(
        self, data: bytes, url: str, kind: str = MEDIA_TYPE, length: int | None = None
    ) -> None:
        super().__init__(data)
        self._url = url
        self.headers = Message()
        self.headers["Content-Type"] = kind
        if length is not None:
            self.headers["Content-Length"] = str(length)

    def geturl(self) -> str:
        return self._url


URL = "https://registry.npmjs.org/sample-widget"


def client(monkeypatch: pytest.MonkeyPatch, result: object) -> list[Any]:
    requests: list[Any] = []
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")

    class Opener:
        def open(self, request: Any, timeout: float) -> Any:
            requests.append(request)
            if isinstance(result, Exception):
                raise result
            return result

    def build(*handlers: Any) -> Opener:
        # An empty one, so that no proxy of the environment is used.
        proxy = next(item for item in handlers if isinstance(item, ProxyHandler))
        assert vars(proxy)["proxies"] == {}
        return Opener()

    monkeypatch.setattr(npm_registry, "build_opener", build)
    return requests


def test_the_request_has_one_fixed_address(monkeypatch: pytest.MonkeyPatch) -> None:
    scoped = "https://registry.npmjs.org/@sample%2fwidget"
    data = answer("@sample/widget", **{"1_0_0": {}})
    requests = client(monkeypatch, Response(data, scoped, length=len(data)))
    package = NpmRegistryClient().package("@sample/widget", timeout=5)
    assert package is not None and len(package.releases) == 1
    assert requests[0].full_url == scoped
    assert set(requests[0].headers) == {"Accept", "User-agent"}


@pytest.mark.parametrize(
    "name", ["../x", "a b", "", "@a/b/c", "https://host.invalid", "ghp_" + "a1B2" * 9]
)
def test_no_request_for_an_odd_name(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    requests = client(monkeypatch, AssertionError("no request"))
    with pytest.raises(RegistryUnclear):
        NpmRegistryClient().package(name, timeout=5)
    assert not requests


def refused(code: int) -> HTTPError:
    return HTTPError(URL, code, "", Message(), None)


@pytest.mark.parametrize(
    ("result", "temporary", "late"),
    [
        (refused(500), True, False),
        (refused(429), True, False),
        (refused(403), False, False),
        (URLError("no route"), True, False),
        (URLError(TimeoutError()), True, True),
        (TimeoutError(), True, True),
        (Response(answer(), "https://other.invalid/"), False, False),
        (Response(answer(), URL, "text/html"), False, False),
        (Response(answer(), URL, length=9999), True, False),
    ],
)
def test_a_failed_request_is_an_outage(
    monkeypatch: pytest.MonkeyPatch, result: object, temporary: bool, late: bool
) -> None:
    client(monkeypatch, result)
    with pytest.raises(RegistryUnavailable) as error:
        NpmRegistryClient().package("sample-widget", timeout=5)
    assert error.value.temporary is temporary
    assert error.value.late is late


def test_a_missing_package_is_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    client(monkeypatch, refused(404))
    assert NpmRegistryClient().package("sample-widget", timeout=5) is None


@pytest.mark.parametrize("first_late", [True, False])
def test_a_lost_connection_stays_one_after_a_short_second_try(first_late: bool) -> None:
    answers = iter([first_late, True])

    class Client:
        def package(self, name: str, *, timeout: float) -> NpmPackage | None:
            raise RegistryUnavailable("no answer", temporary=True, late=next(answers))

    with pytest.raises(RegistryUnavailable) as error:
        JobRegistry(Client(), lambda: 10.0).package("a")
    assert error.value.late is first_late


def test_one_second_try_and_one_answer_for_each_package() -> None:
    calls: list[str] = []

    class Client:
        def package(self, name: str, *, timeout: float) -> NpmPackage | None:
            calls.append(name)
            if len(calls) == 1:
                raise RegistryUnavailable("late", temporary=True)
            if name == "refused":
                raise RegistryUnavailable("no")
            return NpmPackage(name, ())

    registry = JobRegistry(Client(), lambda: 10.0)
    assert registry.package("a") is registry.package("a")
    assert calls == ["a", "a"]
    with pytest.raises(RegistryUnavailable):
        registry.package("refused")
    assert calls == ["a", "a", "refused"]
