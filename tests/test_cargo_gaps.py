import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from scripts import find_cargo_gaps as cargo


def release(num: str, msrv: str | None, *, yanked: bool = False) -> dict[str, object]:
    return {
        "num": num,
        "rust_version": msrv,
        "yanked": yanked,
        "created_at": "2026-01-01T00:00:00Z",
    }


def test_compiler_version() -> None:
    assert (
        cargo.compiler_version("1.70") == cargo.compiler_version("1.70.0") == (1, 70, 0)
    )
    assert cargo.compiler_version("1.9") == (1, 9, 0)
    assert cargo.compiler_version("1.10") == (1, 10, 0)
    assert cargo.compiler_version("1.70.1") == (1, 70, 1)
    assert cargo.compiler_version("1.70-nightly") is None


def test_filters_unknown_and_stops_on_latest_ok() -> None:
    def response(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "crates.io"
        assert request.headers["User-Agent"] == cargo.USER_AGENT
        assert not request.url.query
        assert request.url.path in (
            "/api/v1/crates/filter/versions",
            "/api/v1/crates/unknown/versions",
        )
        versions = (
            [release("1.0.0", None)]
            if "/unknown/" in request.url.path
            else [
                release("1.0.0", "1.70.0"),
                release("2.0.0-rc.1", "1.80"),
                release("3.0.0", "1.90", yanked=True),
            ]
        )
        return httpx.Response(
            200, json={"versions": versions, "meta": {"next_page": 2}}
        )

    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        report = cargo.discover(cargo.Registry(client), ["filter"], "1.70", (1, 70, 0))
        unknown = cargo.discover(
            cargo.Registry(client), ["unknown"], "1.70", (1, 70, 0)
        )
        included = cargo.discover(
            cargo.Registry(client),
            ["filter"],
            "1.70",
            (1, 70, 0),
            include_yanked=True,
            include_prereleases=True,
        )
    assert report["ok_packages"] == ["filter"]
    assert report["skipped_releases"] == {"filter": ["2.0.0-rc.1", "3.0.0"]}
    assert unknown["unknown_msrv"] == ["unknown"]
    assert unknown["candidates"] == unknown["never_available"] == []
    assert included["skipped_releases"] == {}
    assert included["candidates"][0]["versions_in_gap"] == ["2.0.0-rc.1", "3.0.0"]


def test_pagination_walkdown_limit_errors_and_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep = Mock()
    monkeypatch.setattr(cargo.time, "sleep", sleep)
    requests: list[str] = []

    def response(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        crate = request.url.path.split("/")[-2]
        if crate == "broken":
            return httpx.Response(503)
        if crate == "limited":
            return httpx.Response(
                200,
                json={
                    "versions": [release("2.0.0", "1.10"), release("1.0.0", "1.9")],
                    "meta": {"next_page": 2},
                },
            )
        if not request.url.query:
            return httpx.Response(
                200,
                json={
                    "versions": [release("3.0.0", None), release("4.0.0", "1.10")],
                    "meta": {"next_page": "?page=2&per_page=2"},
                },
            )
        assert request.url.params["page"] == "2"
        return httpx.Response(
            200,
            json={
                "versions": [release("1.0.0", "1.8"), release("2.0.0", "1.9")],
                "meta": {"next_page": 3},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        registry = cargo.Registry(client)
        result = cargo.discover(registry, ["paged", "broken"], "1.9", (1, 9, 0))
        limited = cargo.discover(registry, ["limited"], "1.9", (1, 9, 0), limit=1)
    assert requests == [
        f"{cargo.REGISTRY}/api/v1/crates/paged/versions",
        f"{cargo.REGISTRY}/api/v1/crates/paged/versions?page=2&per_page=2",
        f"{cargo.REGISTRY}/api/v1/crates/broken/versions",
        f"{cargo.REGISTRY}/api/v1/crates/limited/versions",
    ]
    assert [call.args for call in sleep.call_args_list] == [(1.0,)] * 3
    assert result["candidates"] == [
        {
            "package": "paged",
            "pattern": "gap-runtime",
            "latest_version": "4.0.0",
            "latest_msrv": "1.10",
            "newest_older_ok_version": "2.0.0",
            "newest_older_ok_msrv": "1.9",
            "gap_range": ">2.0.0,<=4.0.0",
            "versions_in_gap": ["4.0.0"],
        }
    ]
    assert result["unknown_msrv"] == ["paged"]
    assert result["errors"] == {"broken": "HTTP 503"}
    assert limited["never_available"] == [
        {
            "package": "limited",
            "versions_checked": 1,
            "latest_version": "2.0.0",
            "latest_msrv": "1.10",
        }
    ]


def test_cli_compact_output(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    package_file = tmp_path / "crates.txt"
    package_file.write_text("# comment\nclap # duplicate\nserde\n", encoding="utf-8")
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "ARG BASE_IMAGE=rust:1.70.0-slim-bookworm\n", encoding="utf-8"
    )
    monkeypatch.setattr(cargo, "RUST_DOCKERFILE", dockerfile)
    monkeypatch.setattr(cargo.time, "sleep", Mock())
    monkeypatch.setattr(
        "sys.argv", ["finder", "clap", "--packages-file", str(package_file)]
    )
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"versions": [release("1.0.0", "1.70")]}
            )
        )
    )
    factory = Mock(return_value=client)
    monkeypatch.setattr(cargo.httpx, "Client", factory)
    cargo.main()
    streams = capsys.readouterr()
    result = json.loads(streams.out)
    assert streams.out == json.dumps(result, separators=(",", ":")) + "\n"
    assert set(result) == {
        "rustc",
        "generated_utc",
        "candidates",
        "never_available",
        "ok_packages",
        "unknown_msrv",
        "skipped_releases",
        "errors",
    }
    assert result["rustc"] == "1.70.0"
    assert result["ok_packages"] == ["clap", "serde"]
    assert streams.err.splitlines() == [
        "clap: 1 versions examined, ok",
        "serde: 1 versions examined, ok",
    ]
    assert factory.call_args.kwargs["trust_env"] is False
    assert factory.call_args.kwargs["follow_redirects"] is False
