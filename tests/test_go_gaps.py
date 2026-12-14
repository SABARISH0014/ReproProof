import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from scripts import find_go_gaps as finder


@pytest.fixture(autouse=True)
def sleep(monkeypatch: pytest.MonkeyPatch) -> Mock:
    pause = Mock()
    monkeypatch.setattr(finder.time, "sleep", pause)
    return pause


@pytest.mark.parametrize(
    ("manifest", "expected"),
    [
        ("module example.com/test\n// go 1.30\n", "1.16"),
        ("module example.com/test\n go\t1.22.3 // minimum\n", "1.22.3"),
        ("go 1.21\ntoolchain go1.23.2 // recommended\n", "1.23.2"),
        ("go 1.22\ntoolchain default\n", "1.22"),
        ("go 1.22\ntoolchain go1.21.0\n", "1.22"),
        ("require (\n go v1.1.0\n)\ngo 1.22\n", "1.22"),
    ],
)
def test_minimum_go(manifest: str, expected: str) -> None:
    assert finder.minimum_go(manifest) == (expected, finder.go_version(expected))


def test_go_version_order() -> None:
    version = finder.go_version
    assert version("1.9") == (1, 9, 0, 0)
    assert version("1.10") == (1, 10, 0, 0)
    assert version("1.22") == (1, 22, -3, 0)
    assert version("1.22.1") == (1, 22, 1, 0)
    assert version("go1.21.0") == (1, 21, 0, 0)
    assert version("go1.21rc1") == (1, 21, -1, 1)
    assert version("1.021") is None


def proxy(responses: Iterator[tuple[str, int, str]]) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        path, status, content = next(responses)
        assert request.method == "GET"
        assert request.url.scheme == "https"
        assert request.url.host == "proxy.golang.org"
        assert request.url.path == path
        assert not request.url.query
        assert request.headers["User-Agent"] == finder.USER_AGENT
        return httpx.Response(status, text=content)

    return httpx.Client(transport=httpx.MockTransport(handle))


def test_case_encoding_semver_filtering_and_early_stop(sleep: Mock) -> None:
    module = "github.com/BurntSushi/toml"
    path = "/github.com/!burnt!sushi/toml/@v/"
    skipped = [
        "v2.0.0-rc.1",
        "v3.0.0-20261012000000-abcdef123456",
        "v3.0.1-0.20261012000000-abcdef123456",
        "v3.0.1-rc.1.0.20261012000000-abcdef123456",
    ]
    responses = iter(
        [
            (
                path + "list",
                200,
                "\n".join(["v1.9.0", *skipped, "v1.10.0+incompatible"]),
            ),
            (path + "v1.10.0+incompatible.mod", 200, "go 1.21\n"),
        ]
    )
    with proxy(responses) as client:
        report = finder.discover(
            finder.Registry(client), [module], "go1.21.0", (1, 21, 0, 0)
        )
    assert next(responses, None) is None
    assert report["ok_packages"] == [module]
    assert report["skipped_releases"] == {module: skipped}
    sleep.assert_called_once_with(0.2)


def test_prerelease_sort_walkdown_and_limit(sleep: Mock) -> None:
    module = "example.com/pkg/v2"
    path = f"/{module}/@v/"
    limited = "example.com/limited"
    responses = iter(
        [
            (path + "list", 200, "v2.1.0\nv2.2.0-rc.2\nv2.2.0-rc.10\nv2.0.0\n"),
            (path + "v2.2.0-rc.10.mod", 200, "go 1.22\ntoolchain go1.25.0\n"),
            (path + "v2.2.0-rc.2.mod", 200, "go 1.23\n"),
            (path + "v2.1.0.mod", 200, "go 1.22\n"),
            (f"/{limited}/@v/list", 200, "v1.0.0\nv1.1.0\n"),
            (f"/{limited}/@v/v1.1.0.mod", 200, "go 1.22.1\n"),
        ]
    )
    with proxy(responses) as client:
        registry = finder.Registry(client, delay=0.5)
        report = finder.discover(
            registry, [module], "1.22", (1, 22, -3, 0), include_prereleases=True
        )
        capped = finder.discover(registry, [limited], "1.22", (1, 22, -3, 0), limit=1)
    assert next(responses, None) is None
    assert report["candidates"] == [
        {
            "module": module,
            "pattern": "gap-runtime",
            "latest_version": "v2.2.0-rc.10",
            "latest_go": "1.25.0",
            "newest_older_ok_version": "v2.1.0",
            "newest_older_ok_go": "1.22",
            "gap_range": ">v2.1.0,<=v2.2.0-rc.10",
            "versions_in_gap": ["v2.2.0-rc.2", "v2.2.0-rc.10"],
        }
    ]
    assert capped["never_available"] == [
        {
            "module": limited,
            "latest_version": "v1.1.0",
            "latest_go": "1.22.1",
            "versions_checked": 1,
        }
    ]
    assert [call.args for call in sleep.call_args_list] == [(0.5,)] * 5


def test_errors_are_recorded_and_incomplete_scans_are_unknown() -> None:
    responses = iter(
        [
            ("/example.com/missing/@v/list", 404, "missing"),
            ("/example.com/gone/@v/list", 410, "gone"),
            ("/example.com/partial/@v/list", 200, "v1.1.0\nv1.0.0"),
            ("/example.com/partial/@v/v1.1.0.mod", 200, "go 1.23"),
            ("/example.com/partial/@v/v1.0.0.mod", 410, "gone"),
            ("/example.com/bad/@v/list", 200, "v1.0.0"),
            ("/example.com/bad/@v/v1.0.0.mod", 200, "go not-a-version"),
        ]
    )
    with proxy(responses) as client:
        report = finder.discover(
            finder.Registry(client),
            [
                "example.com/missing",
                "example.com/gone",
                "example.com/partial",
                "example.com/bad",
                "example.com/../private",
            ],
            "1.22",
            (1, 22, -3, 0),
        )
    assert next(responses, None) is None
    assert report["errors"] == {
        "example.com/missing": "HTTP 404",
        "example.com/gone": "HTTP 410",
        "example.com/partial@v1.0.0": "HTTP 410",
        "example.com/bad@v1.0.0": "Invalid go directive",
        "example.com/../private": "Invalid Go module path",
    }
    assert report["never_available"] == report["candidates"] == []


def test_transport_error() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("mock timeout", request=request)

    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        result = finder.discover(
            finder.Registry(client), ["example.com/fail"], "1.22", (1, 22, -3, 0)
        )
    assert result["errors"] == {"example.com/fail": "ReadTimeout"}


def test_cli_output(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("ARG BASE_IMAGE=golang:1.22.3-bookworm\n", encoding="utf-8")
    packages = tmp_path / "modules.txt"
    packages.write_text("# comment\nexample.com/demo # duplicate\n", encoding="utf-8")
    monkeypatch.setattr(finder, "GO_DOCKERFILE", dockerfile)
    monkeypatch.setattr(
        "sys.argv", ["finder", "example.com/demo", "--packages-file", str(packages)]
    )
    responses = iter(
        [
            ("/example.com/demo/@v/list", 200, "v1.0.0"),
            ("/example.com/demo/@v/v1.0.0.mod", 200, "module example.com/demo\n"),
        ]
    )
    factory = Mock(return_value=proxy(responses))
    monkeypatch.setattr(finder.httpx, "Client", factory)
    finder.main()
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert next(responses, None) is None
    assert output.out == json.dumps(report, separators=(",", ":")) + "\n"
    assert set(report) == {
        "go",
        "generated_utc",
        "candidates",
        "never_available",
        "ok_packages",
        "skipped_releases",
        "errors",
    }
    assert report["go"] == "1.22.3"
    assert report["ok_packages"] == ["example.com/demo"]
    assert output.err == "example.com/demo: 1 versions examined, ok\n"
    assert factory.call_args.kwargs["trust_env"] is False
    assert factory.call_args.kwargs["follow_redirects"] is False
