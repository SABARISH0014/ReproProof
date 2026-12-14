import io
import json
import urllib.error
import urllib.request
import zipfile
from email.message import Message
from pathlib import Path
from typing import ClassVar
from unittest.mock import Mock

import pytest

from scripts import find_maven_gaps as maven


def metadata(*versions: str) -> bytes:
    entries = "".join(f"<version>{version}</version>" for version in versions)
    return f"<metadata><versioning><versions>{entries}</versions></versioning></metadata>".encode()


def class_header(java: int) -> bytes:
    return b"\xca\xfe\xba\xbe\x00\x00" + (44 + java).to_bytes(2, "big")


def jar(entries: dict[str, bytes]) -> bytes:
    contents = io.BytesIO()
    with zipfile.ZipFile(contents, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return contents.getvalue()


def test_metadata_parsing() -> None:
    assert maven.metadata_versions(metadata("1.2.0", "1.10.0", "1.2.0")) == [
        "1.2.0",
        "1.10.0",
    ]


@pytest.mark.parametrize(
    "prolog",
    [
        '<!DOCTYPE metadata SYSTEM "file:///blocked">',
        '<!DOCTYPE metadata [<!ENTITY entry "1.0.0">]>',
        '<!ENTITY entry "1.0.0">',
    ],
)
def test_rejects_xml_declarations(prolog: str) -> None:
    with pytest.raises(ValueError, match="DOCTYPE and entity"):
        maven.metadata_versions(prolog.encode() + metadata("1.0.0"))


@pytest.mark.parametrize(
    "tag",
    [
        "1.0-alpha2",
        "1.0-BETA-2",
        "1.0RC1",
        "1.0-M2",
        "1.0-milestone",
        "1.0-SNAPSHOT",
        "1.0-ea",
        "1.0-preview5",
        "1.0-b08",
    ],
)
def test_prerelease_filter(tag: str) -> None:
    fetcher = Mock(return_value=metadata(tag, "1.0.Final"))
    scan = maven.inspect_package(maven.Registry(fetcher, delay=0), "g:a", 11, 1, False)
    assert scan.skipped == [tag]
    assert fetcher.call_args.args[0].endswith("/1.0.Final/a-1.0.Final.jar")


def test_version_order_and_prerelease_opt_in() -> None:
    versions = [
        "1.2.0",
        "1.10.0-rc.2",
        "1.10.0-RC10",
        "1.10.0.Final",
        "1.10.0-sp.1",
        "2.0.0-M1",
    ]
    fetcher = Mock(
        side_effect=[metadata(*versions), *[jar({"A.class": class_header(21)})] * 6]
    )
    scan = maven.inspect_package(maven.Registry(fetcher, delay=0), "g:a", 11, 10, True)
    assert not scan.skipped
    assert [release.version for release in scan.releases] == [
        "2.0.0-M1",
        "1.10.0-sp.1",
        "1.10.0.Final",
        "1.10.0-RC10",
        "1.10.0-rc.2",
        "1.2.0",
    ]


def test_jar_max_class_level_and_sample_limit() -> None:
    entries = {
        "META-INF/versions/99/Foo.class": class_header(99),
        "module-info.class": class_header(98),
        "pkg/package-info.class": class_header(97),
        "pkg/First.class": class_header(11),
        "pkg/Second.class": class_header(17),
        **{f"pkg/Sample{index}.class": class_header(8) for index in range(28)},
        "pkg/OutsideSample.class": class_header(99),
    }
    assert maven.jar_java(jar(entries)) == 17
    assert (
        maven.jar_java(jar({"module-info.class": class_header(17), "notice": b"text"}))
        is None
    )


def test_unreadable_and_oversize_jars(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="Invalid class header"):
        maven.jar_java(jar({"Broken.class": b"BADMAGIC"}))
    with pytest.raises(zipfile.BadZipFile):
        maven.jar_java(b"not a zip")
    monkeypatch.setattr(maven, "JAR_LIMIT", 8)
    with pytest.raises(ValueError, match="exceeds 8 bytes"):
        maven.jar_java(b"too large")


def test_urllib_stream_cap_and_get_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response(io.BytesIO):
        headers: ClassVar[dict[str, str]] = {}

    data = Response(b"0123456789abcdef")
    read = Mock(wraps=data.read)
    monkeypatch.setattr(data, "read", read)
    opener = Mock()
    opener.open.return_value = data
    factory = Mock(return_value=opener)
    monkeypatch.setattr(maven.urllib.request, "build_opener", factory)
    url = maven.CENTRAL + "org/example/a/1/a-1.jar"
    with pytest.raises(ValueError, match="exceeds 10 bytes"):
        maven.fetch(url, 10)
    request = opener.open.call_args.args[0]
    assert request.full_url == url
    assert request.get_method() == "GET"
    assert request.get_header("User-agent") == "ReproProof-gap-finder"
    read.assert_called_once_with(11)
    proxy, redirect = factory.call_args.args
    assert proxy.proxies == {}
    assert isinstance(redirect, maven.NoRedirect)
    assert (
        redirect.redirect_request(
            request, None, 302, "Found", {}, "https://elsewhere.test"
        )
        is None
    )


def test_coordinates_preserve_case_and_reject_traversal() -> None:
    assert maven.package_path("Com.Example:SomeArtifact") == (
        "Com/Example/SomeArtifact",
        "SomeArtifact",
    )
    assert maven.package_path("com.example:someartifact") == (
        "com/example/someartifact",
        "someartifact",
    )
    assert maven.package_path("com..example:artifact") is None
    assert maven.package_path("com.example:../artifact") is None


def test_classification_early_stop_bound_and_cache(
    capsys: pytest.CaptureFixture[str],
) -> None:
    levels: dict[str, dict[str, int | None]] = {
        "ok": {"3": 11},
        "gap": {"3": 21, "2": 11},
        "limited": {"3": 21, "2": 17, "1": 11},
        "empty": {"3": None},
        "partial": {"3": 21, "2": None},
    }
    requests: list[str] = []

    def fetch(url: str, limit: int) -> bytes:
        requests.append(url)
        assert url.startswith(maven.CENTRAL + "org/example/")
        artifact, *parts = url.removeprefix(maven.CENTRAL + "org/example/").split("/")
        if parts == ["maven-metadata.xml"]:
            assert limit == maven.METADATA_LIMIT
            return metadata("1", "2", "3", "4-rc1")
        assert limit == maven.JAR_LIMIT
        version, filename = parts
        assert filename == f"{artifact}-{version}.jar"
        java = levels[artifact][version]
        return jar({} if java is None else {"Main.class": class_header(java)})

    packages = [f"org.example:{name}" for name in levels]
    registry = maven.Registry(fetch, delay=0)
    report = maven.discover(registry, packages, 11, limit=2, workers=4)
    assert report["errors"] == []
    assert report["ok_packages"] == [
        {
            "package": "org.example:ok",
            "versions_checked": 1,
            "latest_version": "3",
            "latest_java": 11,
        }
    ]
    assert report["candidates"] == [
        {
            "package": "org.example:gap",
            "versions_checked": 2,
            "latest_version": "3",
            "latest_java": 21,
            "pattern": "gap-runtime",
            "newest_older_ok_version": "2",
            "newest_older_ok_java": 11,
            "gap_range": ">2,<=3",
        }
    ]
    assert report["never_available"] == [
        {
            "package": "org.example:limited",
            "versions_checked": 2,
            "latest_version": "3",
            "latest_java": 21,
        }
    ]
    assert [row["package"] for row in report["unknown"]] == [
        "org.example:empty",
        "org.example:partial",
    ]
    assert report["skipped_releases"] == {package: ["4-rc1"] for package in packages}
    assert capsys.readouterr().err.splitlines() == [
        "org.example:ok: 1 versions examined, ok",
        "org.example:gap: 2 versions examined, candidate",
        "org.example:limited: 2 versions examined, never_available",
        "org.example:empty: 1 versions examined, unknown",
        "org.example:partial: 2 versions examined, unknown",
    ]
    assert len(requests) == 13
    count = len(requests)
    assert registry.java_level("org.example:gap", "org/example/gap", "gap", "3") == (
        21,
        None,
    )
    assert len(requests) == count


def test_http_errors_do_not_abort_other_artifacts() -> None:
    def fetch(url: str, limit: int) -> bytes:
        if "/JarMissing/" in url and url.endswith(".jar"):
            raise urllib.error.HTTPError(url, 404, "missing", Message(), None)
        if "/MetadataMissing/" in url:
            raise urllib.error.HTTPError(url, 503, "unavailable", Message(), None)
        if url.endswith(".xml"):
            return metadata("1.0.0")
        return jar({"Main.class": class_header(11)})

    report = maven.discover(
        maven.Registry(fetch, delay=0),
        ["com:JarMissing", "com:MetadataMissing", "com:Valid"],
        11,
    )
    assert report["errors"] == [
        {"package": "com:JarMissing", "version": "1.0.0", "error": "HTTP 404"},
        {"package": "com:MetadataMissing", "error": "HTTP 503"},
    ]
    assert report["ok_packages"][0]["package"] == "com:Valid"


def test_shared_request_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Mock(return_value=10.0)
    sleep = Mock()
    monkeypatch.setattr(maven.time, "monotonic", clock)
    monkeypatch.setattr(maven.time, "sleep", sleep)
    registry = maven.Registry(Mock(return_value=b""), delay=0.25)
    registry.read("a", 20)
    registry.read("b", 20)
    sleep.assert_called_once_with(0.25)


def test_cli_json_and_image_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "ARG BASE_IMAGE=maven:3.10.2-eclipse-temurin-17-noble\n", encoding="utf-8"
    )
    packages = tmp_path / "packages.txt"
    packages.write_text("# comment\n example:Artifact # inline\n", encoding="utf-8")
    monkeypatch.setattr(maven, "DOCKERFILE", dockerfile)
    monkeypatch.setattr(
        "sys.argv",
        [
            "finder",
            "example:Artifact",
            "--packages-file",
            str(packages),
            "--max-versions",
            "1",
            "--workers",
            "2",
            "--delay",
            "0",
        ],
    )
    fake = Mock(
        side_effect=[metadata("1.0.0", "2.0.0"), jar({"Main.class": class_header(21)})]
    )
    monkeypatch.setattr(maven, "fetch", fake)
    maven.main()
    streams = capsys.readouterr()
    report = json.loads(streams.out)
    assert streams.out == json.dumps(report, separators=(",", ":")) + "\n"
    assert set(report) == {
        "java",
        "generated_utc",
        "candidates",
        "never_available",
        "ok_packages",
        "unknown",
        "skipped_releases",
        "errors",
    }
    assert report["java"] == 17
    assert report["never_available"][0]["package"] == "example:Artifact"
    assert fake.call_count == 2
    assert streams.err == "example:Artifact: 1 versions examined, never_available\n"
    monkeypatch.setattr(maven, "DOCKERFILE", tmp_path / "missing")
    assert maven.default_java() == 21
