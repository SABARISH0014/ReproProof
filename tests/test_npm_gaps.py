import json
import sys
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import httpx
import pytest

from scripts import find_npm_gaps as finder

TARGET = "linux ppc64"


@pytest.mark.parametrize(
    ("manifest", "target", "libc", "expected"),
    [
        ({}, TARGET, "glibc", True),
        ({"os": [], "cpu": ["!arm64"]}, TARGET, "glibc", True),
        ({"os": ["linux", "!linux"]}, TARGET, "glibc", False),
        ({"cpu": ["!ppc64"]}, TARGET, "glibc", False),
        ({"libc": ["musl"]}, TARGET, "glibc", False),
        ({"libc": ["!glibc"]}, TARGET, "musl", True),
        ({"libc": ["musl"]}, "win32 arm64", "glibc", True),
    ],
)
def test_platform_constraints(
    manifest: dict[str, object], target: str, libc: str, expected: bool
) -> None:
    assert finder.platform_matches(manifest, target, libc) is expected


def manifest(
    cpu: list[str], optional: dict[str, str] | None = None
) -> dict[str, object]:
    return {"os": ["linux"], "cpu": cpu, "optionalDependencies": optional or {}}


def test_registry_classifies_and_reports_compact_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packages = {
        "/direct": {
            "versions": {
                "2.0.0": manifest(["x64"]),
                "1.0.0": manifest(["ppc64"]),
                "3.0.0-beta.1": manifest(["ppc64"]),
            }
        },
        "/native": {
            "versions": {
                "2.0.0": manifest([], {"@demo/x64": "1.0.0", "helper": "1.0.0"}),
                "1.0.0": manifest([], {"@demo/ppc": "1.0.0", "helper": "1.0.0"}),
            }
        },
        "/never": {"versions": {"1.0.0": manifest(["arm64"])}},
        "/available": {"versions": {"1.0.0": {"deprecated": "old"}}},
        "/@demo/x64": {"versions": {"1.0.0": manifest(["x64"])}},
        "/@demo/ppc": {"versions": {"1.0.0": manifest(["ppc64"])}},
        "/helper": {"versions": {"1.0.0": {}}},
    }
    requests: list[httpx.Request] = []
    delay = Mock()
    monkeypatch.setattr(finder, "sleep", delay)

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "GET" and request.url.host == "registry.npmjs.org"
        if request.url.path not in packages:
            return httpx.Response(503)
        return httpx.Response(200, json=packages[request.url.path])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        report = finder.discover(
            finder.Registry(client),
            ["direct", "native", "never", "missing", "available"],
            TARGET,
        )
    assert report["candidates"] == [
        {
            "package": "direct",
            "pattern": "gap-direct",
            "latest_version": "2.0.0",
            "newest_older_ok_version": "1.0.0",
            "gap_range": ">1.0.0,<=2.0.0",
            "versions_in_gap": ["2.0.0"],
        },
        {
            "package": "native",
            "pattern": "gap-native",
            "latest_version": "2.0.0",
            "newest_older_ok_version": "1.0.0",
            "gap_range": ">1.0.0,<=2.0.0",
            "versions_in_gap": ["2.0.0"],
            "optional_packages": ["@demo/x64"],
        },
    ]
    assert report["never_available"] == [
        {
            "package": "never",
            "versions_checked": 1,
            "latest_version": "1.0.0",
            "pattern": "gap-direct",
        },
    ]
    assert report["ok_packages"] == ["available"]
    assert report["skipped_releases"] == {"direct": ["3.0.0-beta.1"]}
    assert report["deprecated_releases"] == {"available": ["1.0.0"]}
    assert report["errors"] == {"missing": "HTTP 503"}
    assert report["generated_utc"].endswith("+00:00")
    assert any(request.url.raw_path == b"/@demo%2Fx64" for request in requests)
    assert [
        request.headers["Accept"]
        for request in requests
        if request.url.path == "/available"
    ] == [
        finder.ABBREVIATED,
        "application/json",
    ]
    assert sum(request.url.path == "/helper" for request in requests) == 1
    assert sum(request.url.path == "/missing" for request in requests) == 3
    assert delay.call_count == len(requests) - 1 + 2


def test_required_optional_version_and_unavailable_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(finder, "sleep", Mock())
    responses = {
        "/parent": {"versions": {"1.0.0": manifest([], {"native": "1.5.0"})}},
        "/native": {"versions": {"1.0.0": {}, "2.0.0": {}}},
    }
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/native/1.5.0":
            return httpx.Response(404)
        return httpx.Response(200, json=responses[request.url.path])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        report = finder.discover(finder.Registry(client), ["parent"], TARGET)
    assert requests == ["/parent", "/native", "/native/1.5.0"]
    assert report["errors"] == {"native@1.5.0": "HTTP 404"}
    assert (
        report["never_available"] == report["candidates"] == report["ok_packages"] == []
    )


def test_cli_combines_package_file_and_positional_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "packages.txt"
    path.write_text("# comment\n@demo/native # optional\n", encoding="utf-8")
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"versions": {"1.0.0": manifest([])}})

    client = httpx.Client
    monkeypatch.setattr(
        finder.httpx,
        "Client",
        lambda **kwargs: client(
            **{**kwargs, "transport": httpx.MockTransport(respond)}
        ),
    )
    monkeypatch.setattr(finder, "sleep", Mock())
    monkeypatch.setattr(
        sys,
        "argv",
        ["finder", "--target", TARGET, "--packages-file", str(path), "demo"],
    )
    finder.main()
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert captured.err.splitlines() == [
        "demo: 1 versions examined, ok",
        "@demo/native: 1 versions examined, ok",
    ]
    assert set(report) == {
        "target",
        "generated_utc",
        "candidates",
        "never_available",
        "ok_packages",
        "skipped_releases",
        "deprecated_releases",
        "errors",
    }
    assert report["ok_packages"] == ["demo", "@demo/native"]
    assert [request.url.raw_path for request in requests] == [
        b"/demo",
        b"/@demo%2Fnative",
    ]
    assert all(
        request.headers["User-Agent"] == "ReproProof/npm-gap-finder"
        for request in requests
    )


@pytest.mark.parametrize("latest_ok", [True, False])
def test_stable_scan_stops_at_first_match(
    latest_ok: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    requests: list[str] = []
    packages = {
        "/parent": {
            "versions": {
                "3.0.0": manifest([], {"native": "^2"}),
                "2.0.0": manifest([], {"native": "1.0.0"}),
                "1.0.0": manifest([], {"unexpected": "1.0.0"}),
            }
        },
        "/native": {
            "versions": {
                "2.1.0": manifest(["ppc64"] if latest_ok else ["x64"]),
                "1.0.0": manifest(["ppc64"]),
            }
        },
    }

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(200, json=packages[request.url.path])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        report = finder.discover(finder.Registry(client, delay=0), ["parent"], TARGET)
    assert requests == ["/parent", "/native"]
    if latest_ok:
        assert report["ok_packages"] == ["parent"]
        assert report["candidates"] == []
        assert capsys.readouterr().err == "parent: 1 versions examined, ok\n"
    else:
        (candidate,) = report["candidates"]
        assert candidate["newest_older_ok_version"] == "2.0.0"
        assert candidate["gap_range"] == ">2.0.0,<=3.0.0"
        assert candidate["versions_in_gap"] == ["3.0.0"]
        assert capsys.readouterr().err == "parent: 2 versions examined, candidate\n"


def test_parallel_requests_match_sequential_results() -> None:
    def scan(workers: int) -> dict[str, object]:
        barrier = Barrier(2)

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/parent":
                return httpx.Response(
                    200,
                    json={
                        "versions": {
                            "1.0.0": manifest([], {"one": "1.0.0", "two": "1.0.0"}),
                        }
                    },
                )
            if workers > 1:
                barrier.wait(timeout=3)
            return httpx.Response(200, json={"versions": {"1.0.0": manifest(["x64"])}})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            report = finder.discover(
                finder.Registry(client, workers=workers, delay=0), ["parent"], TARGET
            )
        del report["generated_utc"]
        return report

    assert scan(4) == scan(1)


def test_retries_429_and_caches_the_success(monkeypatch: pytest.MonkeyPatch) -> None:
    delay = Mock()
    monkeypatch.setattr(finder, "sleep", delay)
    responses = iter(
        [
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, json={}),
        ]
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: next(responses))
    ) as client:
        registry = finder.Registry(client, delay=0)
        assert registry.package("demo") == registry.package("demo") == {}
        assert registry.errors == {}
    delay.assert_called_once_with(1)
