"""Tests that no API key in a project, and no loaded key, reaches a container.

All keys here are made up. They are joined from parts, so that no file holds a whole key.
"""

import base64
import gzip
import io
import json
import pickle
import re
import sqlite3
import time
import traceback
import zipfile
import zlib
from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path
from random import Random
from typing import Any

import pytest
from ai_wire import GEMINI_KEY, GROQ_KEY, KEYS
from test_repair import IMAGE, MANIFEST, FakeDocker, FakeIndex
from typer.testing import CliRunner

from reproproof import cli
from reproproof.acquisition import acquire_local
from reproproof.adapters.python import ManifestParseError
from reproproof.ai_hiding import KEY_FORMATS
from reproproof.ai_keys import KeyFileError, load_keys
from reproproof.ai_provider import ApiKey, KeyRing
from reproproof.contracts import TargetSpec
from reproproof.environment import CommandResult
from reproproof.job_output import ARCHIVE, PackageError, write_source_zip
from reproproof.jobs import JobInputError, JobRequest, JobService
from reproproof.key_guard import (
    FORMATS,
    STARTS,
    KeyInProject,
    hide_keys,
    holds_api_key,
    packed_note,
    refuse_api_keys,
    visible,
)
from reproproof.repair import RepairReport, SuppliedValidation, repair_project
from reproproof.source_tree import read_regular_file
from scripts.repair_python import main as repair_script

ROOT = Path(__file__).resolve().parents[1]
NEW_GOOGLE_KEY = "AQ" + "." + "Ab8RN6MadeUp0Kq7Wn4Zt9Rb2Xc5Vd8Pf1Lh3Gj6TyUoPs2Df"
OPENROUTER_KEY = "sk-" + "or-v1-" + "3f9a7c1e5b2d8046f1a3c5e7092b4d6f" * 2
# A key of a provider whose format is not known here
PLAIN_KEY = "Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0"
AI_KEYS = {
    "old-google": GEMINI_KEY,
    "new-google": NEW_GOOGLE_KEY,
    "groq": GROQ_KEY,
    "openrouter": OPENROUTER_KEY,
}
KEY_FILE = f"GOOGLE_API_KEY={GEMINI_KEY}\nGROQ_API_KEY={GROQ_KEY}\n"
SETTINGS = ("GOOGLE_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    root.mkdir()
    (root / MANIFEST).write_bytes(b"sample-widget==2.0\n")
    return root


def put(project: Path, name: str, content: str | bytes) -> Path:
    path = project / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    return path


def request(project: Path, mode: str = "repair") -> JobRequest:
    return JobRequest(
        project.parent / "out",
        project=project,
        target="linux/arm64",
        image=IMAGE,
        mode=mode,  # type: ignore[arg-type]
    )


class WatchingDocker(FakeDocker):
    """Keeps every command, and every file that a new container can see."""

    def __init__(self) -> None:
        super().__init__("2.1")
        self.seen: list[bytes] = []
        self.sources: list[Path] = []

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        self.seen.extend(part.encode() for part in argv)
        for part in argv:
            source = re.search(r"source=(.*?),target=", part)
            if source is not None:
                self.sources.append(Path(source[1]))
                for path in Path(source[1]).rglob("*"):
                    self.seen.append(path.name.encode())
                    if path.is_file():
                        self.seen.append(path.read_bytes())
        return super().__call__(argv, timeout=timeout, output_limit=output_limit)


def refusal(project: Path, own_keys: KeyRing | None = None) -> str:
    """The message of a refusal, after checking that nothing was started or written."""
    docker, index = WatchingDocker(), FakeIndex()
    service = JobService(executor=docker, index=index, own_keys=own_keys)
    with pytest.raises(JobInputError) as failure:
        service.run(service.submit(request(project)))
    assert not docker.calls and not index.calls
    assert not (project.parent / "out").exists()
    return str(failure.value)


# Every way into a container


def test_no_key_of_the_user_reaches_a_container(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Command lines, settings, folders and files, with a key in every place around."""
    keys = (*AI_KEYS.values(), PLAIN_KEY)
    for name, key in zip(SETTINGS, AI_KEYS.values(), strict=False):
        monkeypatch.setenv(name, key)
    everything = "\n".join(f"GROQ_API_KEY={key}" for key in keys)
    put(project.parent, "keys.txt", everything)
    # These are skipped, so they do not matter.
    for name in (".env", ".env.local", ".git/config", ".venv/x.py", "a/.git/y"):
        put(project, name, everything)
    docker = WatchingDocker()
    service = JobService(executor=docker, index=FakeIndex(), own_keys=KEYS)
    report = service.run(service.submit(request(project)))
    assert report.outcome == "repaired"
    seen = b"\n".join(docker.seen)
    assert b"sample-widget" in seen and len(docker.sources) == 3
    assert not any(key.encode() in seen for key in keys)
    assert not KEYS.found_in(seen) and not holds_api_key(seen)
    # Each container gets one folder, a copy, and only settings with a fixed value.
    for argv, _, _ in docker.calls:
        options = argv[: argv.index(IMAGE)] if IMAGE in argv else argv
        assert sum(part == "--mount" for part in options) <= 1
        assert not {"-e", "-v", "--volume", "--env-file", "cp", "build"} & set(options)
        values = [options[i + 1] for i, x in enumerate(options) if x == "--env"]
        assert all("=" in value for value in values)
    assert all(not path.is_relative_to(project) for path in docker.sources)


@pytest.mark.parametrize("key", AI_KEYS.values(), ids=AI_KEYS)
@pytest.mark.parametrize(
    "name", ["keys.txt", "env", "my.env", "config/settings.py", "a/b/c/notes.md"]
)
def test_a_key_in_a_copied_file_is_refused_before_a_container(
    project: Path, name: str, key: str
) -> None:
    put(project, name, f"first line\nclient(api_key='{key}')\n")
    message = refusal(project)
    assert f"An API key is in the file {name}." in message
    assert "Remove the key" in message and "replace the key with the" in message
    assert message.endswith("No container was started.")
    assert key[8:] not in message


@pytest.mark.parametrize("name", SETTINGS)
@pytest.mark.parametrize(
    "line",
    [
        "{name}={key}",
        "export {name}='{key}'",
        "{name}: {key}",
        '  "{name}": "{key}",',
        'settings["{name}"] = "{key}"',
        'get("{name}", "{key}")',
        '{name}: str = "{key}"',
        "setx {name} {key}",
        "MY_{name}={key}",
        "{name} := {key}",
        "{name} ?= {key}",
        "- name: {name}\n  value: {key}",
        "- name: {name}\r\n  value: '{key}'",
        '{{"name": "{name}", "value": "{key}"}}',
        '<add key="{name}" value="{key}"/>',
        '{name}: Optional[str] = "{key}"',
        '{name}: str | None = "{key}"',
        '{name} = SecretStr("{key}")',
        "\\u0022{name}\\u0022: \\u0022{key}\\u0022",
    ],
)
def test_a_key_without_a_known_format_is_found_by_its_setting(
    project: Path, line: str, name: str
) -> None:
    text = line.format(name=name, key=PLAIN_KEY)
    assert not holds_api_key(PLAIN_KEY.encode())
    for form in (text, text.lower().replace(PLAIN_KEY.lower(), PLAIN_KEY)):
        put(project, "app.py", f"import x\n{form}\n")
        assert PLAIN_KEY not in refusal(project)


@pytest.mark.parametrize("name", ["groqApiKey", "GROQ_KEY", "GroqApiKey", "groq-key"])
def test_other_names_of_a_setting(name: str) -> None:
    found = holds_api_key(f'"{name}": "{PLAIN_KEY}"'.encode())
    assert found == (name != "groq-key")


def test_the_older_script_also_names_the_file(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    put(project, "keys.txt", GROQ_KEY)
    docker = WatchingDocker()
    arguments = ["--project", str(project), "--platform", "linux/arm64"]
    arguments += ["--image", IMAGE, "--output-dir", str(project.parent / "out")]
    code = repair_script(arguments, executor=docker, index=FakeIndex())
    printed = capsys.readouterr().out
    assert code == 2 and not docker.calls
    assert "An API key is in the file keys.txt. Remove the key" in printed
    assert GROQ_KEY[8:] not in printed


def test_cancelling_stops_the_search_at_the_next_file(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in range(8):
        put(project, f"{number}.txt", "x")
    docker = WatchingDocker()
    service = JobService(executor=docker, index=FakeIndex())
    job = service.submit(request(project))
    reads = []

    def read(path: Path, limit: int) -> bytes:
        reads.append(path)
        if len(reads) == 2:
            service.cancel(job)
        return read_regular_file(path, limit)

    monkeypatch.setattr("reproproof.key_guard.read_regular_file", read)
    assert service.run(job).outcome == "cancelled"
    assert len(reads) == 2 and not docker.calls


def test_a_tree_is_searched_once_unless_it_changed(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = []

    def read(path: Path, limit: int) -> bytes:
        reads.append(path.name)
        return read_regular_file(path, limit)

    monkeypatch.setattr("reproproof.key_guard.read_regular_file", read)
    service = JobService(executor=FakeDocker("2.1"), index=FakeIndex())
    assert service.run(service.submit(request(project))).outcome == "repaired"
    assert reads == [MANIFEST]


@pytest.mark.parametrize("change", ["other keys", "no keys before", "other tree"])
def test_a_tree_is_searched_again_for_other_keys(project: Path, change: str) -> None:
    put(project, "notes.txt", PLAIN_KEY)
    copy = acquire_local(project)
    tree = "0" * 64 if change == "other tree" else copy.source_tree_sha256
    copy.cleanup()
    before = {"other keys": KEYS, "no keys before": None, "other tree": OWN}[change]
    docker = WatchingDocker()
    with pytest.raises(KeyInProject, match="notes.txt"):
        repair(project, executor=docker, searched=(tree, before), own_keys=OWN)
    assert not docker.calls


def test_names_are_searched_also_in_a_known_tree(project: Path) -> None:
    """The hash of a tree does not change with an empty folder."""
    copy = acquire_local(project)
    copy.cleanup()
    (project / GROQ_KEY).mkdir()
    docker = WatchingDocker()
    with pytest.raises(KeyInProject):
        repair(project, executor=docker, searched=(copy.source_tree_sha256, None))
    assert not docker.calls


def repair(project: Path, **options: Any) -> RepairReport:
    """The function behind the job service, called directly."""
    options = {"executor": WatchingDocker(), "index": FakeIndex(), **options}
    target = TargetSpec(os="linux", cpu="arm64", runtime="python 3.12", abi="any")
    output = project.parent / "direct"
    return repair_project(project, target, IMAGE, (MANIFEST,), output, **options)


def test_the_repair_function_itself_refuses_a_key(project: Path) -> None:
    put(project, "keys.txt", GROQ_KEY)
    docker, index = WatchingDocker(), FakeIndex()
    with pytest.raises(KeyInProject):
        repair_project(
            project,
            TargetSpec(os="linux", cpu="arm64", runtime="python 3.12", abi="any"),
            IMAGE,
            (MANIFEST,),
            project.parent / "out",
            executor=docker,
            index=index,
        )
    assert not docker.calls and not index.calls
    assert not (project.parent / "out").exists()


@pytest.mark.parametrize("command", ["analyse", "repair"])
def test_both_commands_name_the_file_and_never_the_key(
    project: Path, command: str
) -> None:
    put(project, MANIFEST, f"sample-widget==2.0\n# {GROQ_KEY}\n")
    docker = WatchingDocker()
    arguments = [command, "--project", str(project), "--target", "linux/arm64"]
    arguments += ["--image", IMAGE, "--output-dir", str(project.parent / "out")]
    response = CliRunner().invoke(
        cli.app, arguments, obj=JobService(executor=docker, index=FakeIndex())
    )
    assert response.exit_code == 2 and not docker.calls
    assert f"An API key is in the file {MANIFEST}. Remove the key" in response.stderr
    assert GROQ_KEY[8:] not in response.output
    assert not (project.parent / "out").exists()


def test_the_advice_stays_in_the_message_for_a_long_path(project: Path) -> None:
    name = "/".join(["folder-with-a-name"] * 6) + "/keys.txt"
    put(project, name, GROQ_KEY)
    message = refusal(project)
    assert "in the file ..." in message and "/keys.txt. Remove the key" in message
    assert message.endswith("No container was started.")


@pytest.mark.parametrize("name", [f"{GROQ_KEY}.txt", f"{GROQ_KEY}/a.txt"])
def test_a_key_in_a_name_is_refused_without_showing_the_name(
    project: Path, name: str
) -> None:
    put(project, name, "x")
    message = refusal(project)
    assert "in the name of a file or folder" in message
    assert GROQ_KEY[8:] not in message


def test_an_error_report_with_local_values_cannot_hold_the_key(project: Path) -> None:
    put(project, "keys.txt", GROQ_KEY)
    with pytest.raises(KeyInProject) as failure:
        refuse_api_keys(project)
    trace = failure.tb
    frames = []
    while trace is not None:
        frames.append(trace.tb_frame)
        trace = trace.tb_next  # type: ignore[assignment]
    own = [frame for frame in frames if frame.f_code.co_name == "refuse_api_keys"]
    assert own and GROQ_KEY.encode() not in own[0].f_locals.values()
    assert GROQ_KEY not in str(failure.value)


# Kinds of files

ENCODINGS = {
    "utf-8": "utf-8",
    "utf-8 with a mark": "utf-8-sig",
    "utf-16 with a mark": "utf-16",
    "utf-16 little": "utf-16-le",
    "utf-16 big": "utf-16-be",
    "utf-32": "utf-32",
}


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
@pytest.mark.parametrize("encoding", ENCODINGS.values(), ids=ENCODINGS)
@pytest.mark.parametrize("line", [GEMINI_KEY, f"GROQ_API_KEY={PLAIN_KEY}"])
def test_every_text_encoding_is_searched(line: str, encoding: str, ending: str) -> None:
    for before in ("", "título für 鍵" + ending):
        data = f"{before}{line}{ending}end".encode(encoding)
        assert holds_api_key(data)
        assert not holds_api_key(f"{before}GROQ_API_KEY={ending}".encode(encoding))


@pytest.mark.parametrize("place", ["source", "output", "escaped"])
def test_notebooks_are_searched(project: Path, place: str) -> None:
    source = [f'API["GROQ_API_KEY"] = "{PLAIN_KEY}"\n'] if place == "source" else ["x"]
    text = {"output": f"a\n{GROQ_KEY}\tb", "escaped": json.dumps(f"\n{GROQ_KEY}")}
    cell = {
        "cell_type": "code",
        "source": source,
        "outputs": [{"text": text.get(place, "")}],
    }
    put(project, "work.ipynb", json.dumps({"cells": [cell]}))
    assert "work.ipynb" in refusal(project)


@pytest.mark.parametrize("place", ["start", "middle", "end"])
def test_the_largest_file_is_searched_completely(project: Path, place: str) -> None:
    size = 8 * 1024 * 1024
    line = f"\n{GROQ_KEY}\n".encode()
    before = {"start": 0, "middle": size // 2, "end": size - len(line)}[place]
    filler = b"0123 abc\n" * (size // 9 + 1)
    data = filler[:before] + line + filler[: size - len(line) - before]
    assert len(data) == size
    path = put(project, "large.log", data)
    assert "large.log" in refusal(project)
    # A larger file is refused as a whole, so nothing of it stays unsearched.
    path.write_bytes(data + b"x")
    assert "File size limit exceeded: large.log" in refusal(project)


def test_binary_files_are_searched(project: Path, tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    with sqlite3.connect(path) as database:
        database.execute("create table keys (name text, value text)")
        database.execute("insert into keys values (?, ?)", ("groq", GROQ_KEY))
    database.close()
    for data in (
        path.read_bytes(),
        b"\x7fELF\0\0\xff" + GROQ_KEY.encode() + b"\0next",
        b"MZ\x90\0" + f"word\0{GROQ_KEY}\0next".encode("utf-16-le"),
        b"MZ\x90" + f"word\0{GROQ_KEY}\0next".encode("utf-16-le"),
    ):
        put(project, "data.bin", data)
        assert "data.bin" in refusal(project)


WHOLE_KEYS = {**AI_KEYS, "openai": "sk-" + "Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0Qa"}


@pytest.mark.parametrize("key", WHOLE_KEYS.values(), ids=WHOLE_KEYS)
def test_a_letter_directly_before_a_key_does_not_hide_it(
    project: Path, key: str
) -> None:
    color = f"\x1b[32m{key}\x1b[0m"
    for content in (
        color.encode(),
        json.dumps({"text": [color]}).encode(),
        pickle.dumps({"key": key}),
        f"https://host.invalid/?key%3D{key}".encode(),
        f"Authorization: Bearer%20{key}".encode(),
        f"x(key=\\u0027{key}\\u0027)".encode(),
        f"prod_{key}".encode(),
        f"row{key}groq".encode(),
        f"{'a/folder' * 9}/{key}".encode(),
    ):
        path = put(project, "saved.dat", content)
        assert "saved.dat" in refusal(project), content
        with pytest.raises(PackageError, match="saved.dat"):
            write_source_zip(project, project.parent / ARCHIVE)
        path.unlink()


def test_pictures_and_ordinary_words_are_not_taken_for_keys() -> None:
    row = base64.b64encode(bytes(range(48))).decode()
    assert not holds_api_key(f"{row}{GEMINI_KEY}{row}".replace("_", "A").encode())
    for text in (
        "FAQ" + ".how-to-write-a-long-name-for-a-page-in-the-handbook-2026",
        "task-" + "0123456789abcdef9876543210fedcba",
        "git+https://host.invalid/x/flask-ant-design-admin-template-v2",
        "name: flask-ant-design-dashboard-Starter-2",
        "flask-proj-starter-template-for-docker-2026",
        "task-ant-migration-cleanup-2026-review",
        "https://host.invalid/issues/task-proj-1234-update-dependencies",
        "flask-admin-MultiTenant2-template-for-docker-2026-arm64",
        "flask-proj-MyCompanyDashboard2-v3-for-iOS17-and-x86-main-2026",
        "sk-svcacct-names-of-the-ServiceAccounts2-for-the-shop-2026",
        "flask-admin-material-dashboard-template-for-docker-2026",
        "sk-admin-dashboard-texts-for-the-slovak-version-2026-05",
        "flask-" + "or-v1-something-about-routes-2026",
        "SLOVAKIA" + "ZETATOUCHINGOTHERSBOTH",
        "EUR" + "ASIA" + "OMEGAMUSICALSYMBOL",
        "disk-" + "a1b2c3d4e5f60718293a4b5c6d7e8f90",
    ):
        assert not holds_api_key(text.encode())


def packed_file(kind: str) -> bytes:
    if kind == "zipapp":
        return b"#!/usr/bin/env python3\n" + packed_file("zip")
    if kind == "zip":
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("a.txt", "hello " * 50)
        return buffer.getvalue()
    if kind == "gzip":
        return gzip.compress(b"hello " * 50)
    if kind == "git object":
        return zlib.compress(b"blob 5\0hello", 1)
    return {"pdf": b"%PDF-1.7\n", "git pack": b"PACK\0\0\0\2"}[kind]


@pytest.mark.parametrize(
    "kind", ["zip", "zipapp", "gzip", "git object", "pdf", "git pack"]
)
def test_a_packed_file_is_named_in_the_result(project: Path, kind: str) -> None:
    put(project, "data/packed.bin", packed_file(kind))
    docker = WatchingDocker()
    service = JobService(executor=docker, index=FakeIndex())
    report = service.run(service.submit(request(project)))
    assert report.outcome == "repaired"
    note = "Not searched for API keys inside, because packed: data/packed.bin."
    assert report.reason.endswith(f". {note}")
    saved = json.loads((project.parent / "out" / "report.json").read_text("utf-8"))
    assert saved["reason"].endswith(note)


def test_the_note_stays_short_and_is_missing_without_packed_files() -> None:
    assert packed_note(()) == ""
    names = tuple(f"{i}.zip" for i in range(5))
    assert packed_note(names).endswith("0.zip, 1.zip, 2.zip and 2 more.")
    assert packed_note(names[:3]).endswith("0.zip, 1.zip, 2.zip.")


def test_a_file_that_cannot_be_read_stops_the_job(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(path: Path, limit: int) -> bytes:
        raise PermissionError(f"secret text {path}")

    monkeypatch.setattr("reproproof.key_guard.read_regular_file", fail)
    message = refusal(project)
    assert message == f"Could not search a file for API keys: {MANIFEST}"


# Harmless projects

HARMLESS = [
    "GROQ_API_KEY=your_key_here",
    "GROQ_API_KEY=your-groq-api-key-goes-here-1234",
    "GROQ_API_KEY=YourGroqApiKeyGoesHere1234",
    "GROQ_API_KEY=<paste your key here>",
    "GROQ_API_KEY=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    "GROQ_API_KEY=replace-me-before-you-deploy-this-1",
    "GROQ_API_KEY=",
    'GROQ_API_KEY=""',
    "GROQ_API_KEY=\nOTHER_SETTING=a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",
    "GROQ_API_KEY=${GROQ_API_KEY}",
    "GROQ_API_KEY: ${{ secrets.GROQ_API_KEY }}",
    "GROQ_API_KEY=$(cat /run/secrets/groq_api_key_2026_production)",
    "GROQ_API_KEY=/run/secrets/groq_api_key_2026_production",
    'GROQ_API_KEY = system.environ["GROQ_API_KEY"]',
    'groq_api_key = system.getenv("GROQ_API_KEY")',
    "groq_api_key=settings.providers.groq_production_2026.api_key",
    "GROQ_API_KEY=ProductionCredentialNameForThisService",
    "groq_api_key=loadvaluefromvault1234(name)",
    "groq_api_key = decrypt('gAAAAABm3uHk8sTqLw5eNz1vRy6oJ2cB')",
    "google_key: 1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74",
    "groq_api_key=load_the_secret_value_v2_from_vault1234(name)",
    'raise ValueError("GROQ_API_KEY is missing. See the_installation_guide_2026")',
    "gsk_" + "x" * 48,
    "gsk_" + "1234567890abcdefghijklmnopqrstuvwxyz",
    "AIza" + "X" * 35,
    "sk-or-v1-" + "your-openrouter-key-goes-here",
    "sk-proj-" + "replace-me-before-you-deploy",
    "AKIA" + "IOSFODNN7EXAMPLE",
    "a class named sk-estimator-id-1 and a task-0123456789abcdef0123456789abcdef",
    "--hash=sha256:" + sha256(b"a").hexdigest(),
    "integrity sha512-" + base64.b64encode(bytes(range(64))).decode(),
    "commit " + sha256(b"b").hexdigest()[:40],
    "id = 3f2504e0-4f89-41d3-9a0c-0305e82c3301",
]


@pytest.mark.parametrize("text", HARMLESS)
def test_harmless_text_is_not_refused(project: Path, text: str) -> None:
    put(project, "app.py", f"{text}\n")
    put(project, "README.md", f"Run this first:\n\n    {text}\n")
    put(project, "windows.txt", text.encode("utf-16"))
    assert refuse_api_keys(project, KEYS) == ()


def test_many_hashes_are_not_refused() -> None:
    hashes = "\n".join(
        f"    --hash=sha256:{sha256(bytes([i % 256, i // 256])).hexdigest()} \\"
        for i in range(20_000)
    )
    assert not holds_api_key(hashes.encode())


CASES = sorted(path.parent for path in ROOT.glob("benchmarks/cases/*/project"))


@pytest.mark.parametrize("case", CASES, ids=lambda path: path.name)
def test_benchmark_and_g2_projects_are_not_refused(case: Path, tmp_path: Path) -> None:
    copy = acquire_local(case / "project", workspace_parent=tmp_path)
    assert refuse_api_keys(copy.workspace, KEYS) == ()


def test_all_benchmark_projects_are_checked() -> None:
    names = {path.name for path in CASES}
    g2 = {path.name for path in (ROOT / "docs/evidence/g2").iterdir() if path.is_dir()}
    assert len(names) == 16 and len(g2) == 5 and g2 <= names


# The check at the end


@pytest.mark.parametrize(
    "text", [NEW_GOOGLE_KEY, f"GROQ_API_KEY={PLAIN_KEY}", GROQ_KEY]
)
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_the_check_at_the_end_uses_the_same_search(
    project: Path, text: str, encoding: str
) -> None:
    put(project, "late.txt", text.encode(encoding))
    with pytest.raises(PackageError, match="Credential-shaped source file: late.txt"):
        write_source_zip(project, project.parent / ARCHIVE)
    assert not (project.parent / ARCHIVE).exists()


def test_a_key_that_appears_during_the_repair_is_refused_at_the_end(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reproproof import jobs

    repair = jobs.repair_project

    def add_key(*args: object, **options: object) -> object:
        engine = repair(*args, **options)  # type: ignore[arg-type]
        output = args[4]
        assert isinstance(output, Path)
        (output / "project" / "late.txt").write_text(f"GROQ_API_KEY={PLAIN_KEY}")
        return engine

    monkeypatch.setattr(jobs, "repair_project", add_key)
    service = JobService(executor=FakeDocker("2.1"), index=FakeIndex())
    report = service.run(service.submit(request(project)))
    assert report.reason == "Credential-shaped source file: late.txt"
    assert not (project.parent / "out" / ARCHIVE).exists()


# The loaded keys

OWN = KeyRing({"other": ApiKey(PLAIN_KEY)})


@pytest.mark.parametrize(
    "content",
    [
        f"value = '{PLAIN_KEY}'",
        PLAIN_KEY.encode("utf-16"),
        f"{PLAIN_KEY[:15]}\n{PLAIN_KEY[15:]}",
        json.dumps(f"\n{PLAIN_KEY[:15]}\n{PLAIN_KEY[15:]}"),
        json.dumps("\n".join(PLAIN_KEY[i : i + 10] for i in (0, 10, 20))),
        base64.b64encode(PLAIN_KEY.encode()),
        b"\xff%41\\\0" + PLAIN_KEY.encode() + b"\0%",
    ],
    ids=["plain", "utf-16", "wrapped", "escaped", "short lines", "base64", "binary"],
)
def test_a_loaded_key_is_refused_wherever_it_stands(
    project: Path, content: str | bytes
) -> None:
    put(project, "notes.txt", content)
    assert refuse_api_keys(project) == ()
    message = refusal(project, own_keys=OWN)
    assert "An API key is in the file notes.txt." in message
    assert PLAIN_KEY[:10] not in message


def test_the_repair_function_searches_for_the_loaded_keys(project: Path) -> None:
    put(project, "notes.txt", PLAIN_KEY)
    docker = WatchingDocker()
    with pytest.raises(KeyInProject, match="notes.txt"):
        repair(project, executor=docker, own_keys=OWN)
    assert not docker.calls


@pytest.mark.parametrize("kind", [PackageError, ManifestParseError])
def test_no_message_of_a_job_holds_a_loaded_key(
    project: Path, monkeypatch: pytest.MonkeyPatch, kind: type[ValueError]
) -> None:
    """The last protection, for a place that nobody thought of."""

    def fail(*_: object) -> None:
        raise kind(f"Bad text: {PLAIN_KEY}")

    monkeypatch.setattr("reproproof.jobs._check_manifest", fail)
    service = JobService(executor=FakeDocker(), index=FakeIndex(), own_keys=OWN)
    try:
        text = service.run(service.submit(request(project))).model_dump_json()
    except JobInputError as error:
        text = "".join(traceback.format_exception(error))
    assert PLAIN_KEY not in text and "An API key is in the name" in text


# The findings of the first Codex review

OPENAI_BODY = "G7mK2pR9_St4V6nBy-Q3cL8wHd_J5xM2rUk-P8zD4aNe"
AQ_KEY = "AQ" + "." + "Nf3Tz8Hq1Ks6Yb9Dm4Wd7Uc2Vj5Lg0Pa8Xe3Bo6Ti1FnRw5"


def test_the_made_up_keys_have_nothing_in_common() -> None:
    """Otherwise the search for the loaded key also finds the other one."""
    assert holds_api_key(AQ_KEY.encode()) and not OWN.found_in(AQ_KEY)
    assert OWN.found_in(PLAIN_KEY) and not holds_api_key(PLAIN_KEY.encode())


@pytest.mark.parametrize("kind", ["admin", "svcacct"])
@pytest.mark.parametrize("before", ["OPENAI_API_KEY=", "key = ", "\x1b[32m", "row"])
def test_openai_keys_with_short_parts_are_refused(
    project: Path, kind: str, before: str
) -> None:
    put(project, "config.txt", f"{before}sk-{kind}-{OPENAI_BODY}\n")
    assert "config.txt" in refusal(project)
    (project / "config.txt").unlink()
    put(project, f"sk-{kind}-{OPENAI_BODY}.zip", packed_file("zip"))
    assert OPENAI_BODY not in refusal(project)


@pytest.mark.parametrize(
    "text",
    [
        "REGION" + "AKIA" + "ZQ7WN4KT9RB2XC5V",
        "CustomerDeploymentVersionAndRegionFieldCode"
        + "AIza"
        + "SyQp7N8qkWr4Ub6vRt9HfG2Dn3mK7a",
        sha256(b"a").hexdigest() + GEMINI_KEY,
        "sk-admin-dashboard-texts-for-the-slovak-version-2026-05-"
        + "sk-"
        + "59a8537ae04bc716ceda8b69fe2a67c3",
        "gsk_" + "x" * 30 + "-" + GROQ_KEY,
        "AIza" + "X" * 30 + "-" + GEMINI_KEY,
    ],
)
def test_text_before_a_key_does_not_hide_it(project: Path, text: str) -> None:
    put(project, "notes.txt", text)
    assert "notes.txt" in refusal(project)


@pytest.mark.parametrize("encoding", ENCODINGS.values(), ids=ENCODINGS)
def test_a_loaded_key_is_found_in_wrapped_json_of_any_encoding(
    project: Path, encoding: str
) -> None:
    key = "R9w7Ta4Nk2Yc8Lp3Jf6Qh5Ds1Mx4Vb0"
    wrapped = "\n".join(key[i : i + 8] for i in range(0, len(key), 8))
    put(project, "notes.json", json.dumps(wrapped).encode(encoding))
    own = KeyRing({"other": ApiKey(key)})
    assert "notes.json" in refusal(project, own_keys=own)


@pytest.mark.parametrize("place", ["file", "file name", "command", "loaded key"])
def test_supplied_validation_files_and_commands_are_searched(
    project: Path, place: str
) -> None:
    key = PLAIN_KEY if place == "loaded key" else AQ_KEY
    name = f"{key}.py" if place == "file name" else "oracle.py"
    content = f"# {key}\n" if place in ("file", "loaded key") else "pass\n"
    command = ("python", name, *((key,) if place == "command" else ()))
    docker = WatchingDocker()
    validation = SuppliedValidation((command,), 0, ((name, content.encode()),))
    with pytest.raises(KeyInProject, match="supplied validation") as failure:
        repair(project, executor=docker, supplied_validation=validation, own_keys=OWN)
    assert not docker.calls and key not in str(failure.value)


def add_late(monkeypatch: pytest.MonkeyPatch, name: str, content: str) -> None:
    """Put a file into the repaired project after the runs."""

    def late(*args: Any, **options: Any) -> RepairReport:
        engine = repair_project(*args, **options)
        (args[4] / "project" / name).write_text(content)
        return engine

    monkeypatch.setattr("reproproof.jobs.repair_project", late)


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("late.txt", base64.b64encode(PLAIN_KEY.encode()).decode()),
        (f"{AQ_KEY}.txt", AQ_KEY),
        (f"{AQ_KEY}.txt", "x"),
        (f"{PLAIN_KEY}.txt", "x"),
    ],
    ids=["loaded key", "name and content", "name", "loaded key as a name"],
)
def test_the_check_at_the_end_finds_and_hides_the_same_keys(
    project: Path, monkeypatch: pytest.MonkeyPatch, name: str, content: str
) -> None:
    add_late(monkeypatch, name, content)
    service = JobService(executor=FakeDocker("2.1"), index=FakeIndex(), own_keys=OWN)
    report = service.run(service.submit(request(project)))
    assert report.outcome == "unavailable"
    assert not (project.parent / "out" / ARCHIVE).exists()
    for path in (project.parent / "out").iterdir():
        text = path.read_text("utf-8")
        assert AQ_KEY not in text and PLAIN_KEY not in text
    (project / name).write_text(content)
    with pytest.raises(PackageError) as failure:
        write_source_zip(project, project.parent / ARCHIVE, own_keys=OWN)
    assert AQ_KEY not in str(failure.value) and PLAIN_KEY not in str(failure.value)


@pytest.mark.parametrize("key", [AQ_KEY, PLAIN_KEY], ids=["known", "loaded"])
@pytest.mark.parametrize("problem", ["too large", "locked"])
def test_an_error_before_the_search_does_not_show_a_key_in_a_name(
    project: Path, monkeypatch: pytest.MonkeyPatch, key: str, problem: str
) -> None:
    size = 8 * 1024 * 1024 + 1 if problem == "too large" else 1
    put(project, f"{key}.txt", b"x" * size)

    def locked(path: Path, limit: int) -> bytes:
        if key in path.name:
            raise PermissionError(13, "denied", str(path))
        return read_regular_file(path, limit)

    if problem == "locked":
        monkeypatch.setattr("reproproof.acquisition.read_regular_file", locked)
    message = refusal(project, own_keys=OWN)
    assert "in the name of a file or folder" in message and key not in message
    with pytest.raises(KeyInProject) as failure:
        repair(project, own_keys=OWN)
    service = JobService(executor=FakeDocker(), index=FakeIndex(), own_keys=OWN)
    with pytest.raises(JobInputError) as refused:
        service.run(service.submit(request(project)))
    errors: list[BaseException | None] = [failure.value, refused.value]
    while errors:
        error = errors.pop()
        if error is not None:
            assert key not in str(error)
            errors += [error.__cause__, error.__context__]


# The findings of the second Codex review


@pytest.mark.parametrize("start", ["AKIA", "ASIA"])
def test_starts_that_share_letters_do_not_hide_a_key(project: Path, start: str) -> None:
    text = "X" + start[:3] + start + "ZQWNTLRBXCVHJFP7"
    put(project, "rows.txt", text)
    assert "rows.txt" in refusal(project)
    with pytest.raises(PackageError, match="rows.txt"):
        write_source_zip(project, project.parent / ARCHIVE)


class PrintingDocker(WatchingDocker):
    """Every install fails and prints a text."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
        if argv[1] == "exec" and "install" in argv:
            return CommandResult(1, stderr=self.text.encode())
        return result


def printed_texts(key: str) -> dict[str, str]:
    return {
        "whole": f"RuntimeError: rejected credential {key}",
        "color code": f"{key[:9]}\x1b[31m{key[9:]}",
        "invisible": f"{key[:9]}\u200b{key[9:]}",
    }


@pytest.mark.parametrize("form", ["whole", "color code", "invisible"])
@pytest.mark.parametrize("key", [AQ_KEY, PLAIN_KEY], ids=["known", "loaded"])
def test_a_key_that_a_program_prints_is_not_in_the_report(
    project: Path, key: str, form: str
) -> None:
    docker = PrintingDocker(f"first line\n{printed_texts(key)[form]}\nlast line\n")
    service = JobService(executor=docker, index=FakeIndex(), own_keys=OWN)
    report = service.run(service.submit(request(project)))
    texts = [path.read_text("utf-8") for path in (project.parent / "out").iterdir()]
    texts.append(report.model_dump_json())
    assert all(key not in visible(text) for text in texts)
    logs = (project.parent / "out/logs.txt").read_text("utf-8")
    assert "first line" in logs and "last line" in logs and "[line hidden" in logs


def test_a_loaded_key_over_several_lines_hides_the_whole_text() -> None:
    wrapped = "\n".join(PLAIN_KEY[i : i + 8] for i in range(0, 30, 8))
    text = f"first\n{wrapped}\nlast"
    assert hide_keys({"a": [text, 1]}, OWN) == {
        "a": ["[text hidden: it held an API key]", 1]
    }
    assert hide_keys(text) == text


def test_the_script_does_not_print_a_key_of_a_program(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = ["--project", str(project), "--platform", "linux/arm64"]
    arguments += ["--image", IMAGE, "--allow", MANIFEST]
    arguments += ["--output-dir", str(project.parent / "direct")]
    text = f"first line\nrejected credential {AQ_KEY}\n"
    repair_script(arguments, executor=PrintingDocker(text), index=FakeIndex())
    printed = capsys.readouterr()
    assert AQ_KEY not in printed.out + printed.err
    assert "[line hidden" in printed.out and "first line" in printed.out


@pytest.mark.parametrize("sign", ["\u200b", "\u2060", "\ufeff", "\u00ad"])
@pytest.mark.parametrize("key", [AQ_KEY, PLAIN_KEY], ids=["known", "loaded"])
@pytest.mark.parametrize("size", [1, 8 * 1024 * 1024 + 1], ids=["small", "large"])
def test_invisible_characters_in_a_name_do_not_hide_a_key(
    project: Path, sign: str, key: str, size: int
) -> None:
    put(project, f"{key[:1]}{sign}{key[1:]}.txt", b"x" * size)
    service = JobService(executor=FakeDocker(), index=FakeIndex(), own_keys=OWN)
    with pytest.raises(JobInputError, match="in the name of a file") as failure:
        service.run(service.submit(request(project)))
    lines = traceback.format_exception(failure.value)
    assert key not in visible("".join(lines))


@pytest.mark.parametrize("git", [False, True])
@pytest.mark.parametrize("name", ["keys.txt", ".env", "a/b/keys.txt"])
def test_a_key_file_inside_the_project_is_refused(
    project: Path, name: str, git: bool
) -> None:
    if git:
        (project / ".git").mkdir()
    path = put(project, name, KEY_FILE)
    with pytest.raises(KeyFileError, match="inside") as failure:
        load_keys(path, project=project)
    assert str(path) not in str(failure.value)
    outside = put(project.parent, "keys.txt", KEY_FILE)
    assert load_keys(outside, project=project).key("groq").reveal() == GROQ_KEY


def other_spellings(path: Path) -> list[str]:
    text = str(path)
    return [
        text.swapcase(),
        text.replace("\\", "/"),
        "\\\\?\\" + text,
        str(path.parent / "x" / ".." / path.name),
        str(path.parent / "." / path.name),
    ]


@pytest.mark.skipif("sys.platform != 'win32'", reason="Windows paths")
def test_other_spellings_of_a_windows_path_are_refused(project: Path) -> None:
    path = put(project, "Sub Folder/keys.txt", KEY_FILE)
    for key_file in (str(path), *other_spellings(path)):
        for folder in (str(project), *other_spellings(project)):
            with pytest.raises(KeyFileError, match="inside the project"):
                load_keys(Path(key_file), project=Path(folder))


def test_a_relative_path_into_the_project_is_refused(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(project, "keys.txt", KEY_FILE)
    monkeypatch.chdir(project)
    for key_file, folder in (("keys.txt", "."), ("../source/keys.txt", "../source")):
        with pytest.raises(KeyFileError, match="inside the project"):
            load_keys(Path(key_file), project=Path(folder))


@pytest.mark.parametrize("linked", ["written", "resolved"])
def test_both_ends_of_a_link_must_be_outside_the_project(
    project: Path, monkeypatch: pytest.MonkeyPatch, linked: str
) -> None:
    """A made-up link, because not every account may create one."""
    inside = put(project, "keys.txt", KEY_FILE)
    outside = put(project.parent, "keys.txt", KEY_FILE)
    path, target = (inside, outside) if linked == "written" else (outside, inside)
    monkeypatch.setattr(Path, "resolve", lambda _: target)
    with pytest.raises(KeyFileError, match="inside the project"):
        load_keys(path, project=project)


@pytest.mark.parametrize("where", ["file", "folder"])
def test_a_real_link_into_the_project_is_refused(project: Path, where: str) -> None:
    inside = put(project, "sub/keys.txt", KEY_FILE)
    link = project.parent / "link"
    try:
        link.symlink_to(inside if where == "file" else inside.parent, where == "folder")
    except OSError:
        pytest.skip("This account may not create links")
    path = link if where == "file" else link / "keys.txt"
    with pytest.raises(KeyFileError, match="inside the project"):
        load_keys(path, project=project)


@pytest.mark.skipif("sys.platform != 'win32'", reason="Windows folder links")
def test_a_windows_folder_link_into_the_project_is_refused(project: Path) -> None:
    import _winapi

    inside = put(project, "sub/keys.txt", KEY_FILE)
    into, around = project.parent / "into", project.parent / "around"
    _winapi.CreateJunction(str(inside.parent), str(into))  # type: ignore[attr-defined,unused-ignore]
    _winapi.CreateJunction(str(project), str(around))  # type: ignore[attr-defined,unused-ignore]
    for path, folder in ((into / "keys.txt", project), (inside, around)):
        with pytest.raises(KeyFileError, match="inside the project"):
            load_keys(path, project=folder)


def test_a_missing_project_folder_is_refused(project: Path) -> None:
    path = put(project.parent, "keys.txt", KEY_FILE)
    for folder in (project / "missing", project / MANIFEST):
        with pytest.raises(KeyFileError, match="project folder"):
            load_keys(path, project=folder)


# The rules themselves

SAMPLES = [
    *AI_KEYS.values(),
    "sk-" + "ant-" + "a1B2" * 8,
    "sk-" + "proj-" + "Zq7Wn4Kt9Rb2Xc5Vd8Pf",
    "sk-" + "Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0Qa",
    "sk-" + "svcacct-" + "Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0Qa",
    *(
        f"sk-{kind}-" + "Zq7Wn4Kt9Rb2-Xc5Vd8Pf1Lh3Gj6_My0QaWsEdRfTgYh"
        for kind in ("svcacct", "admin")
    ),
    *(f"gh{letter}_" + "Zq7Wn4Kt9Rb2Xc5Vd8Pf" for letter in "pousr"),
    "github" + "_pat_" + "Zq7Wn4Kt9Rb2Xc5Vd8Pf",
    *(f"{start}IA" + "ZQ7WN4KT9RB2XC5V" for start in ("AK", "AS")),
    *(f"xox{letter}-" + "9182736450-Zq7Wn4Kt9" for letter in "bp"),
    "pypi" + "-AgE" + "Zq7Wn4Kt9Rb2Xc5Vd8Pf" * 2,
    "npm" + "_" + "Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0QaWsEd",
    "hf" + "_" + "Zq7Wn4Kt9Rb2Xc5Vd8Pf1Lh3Gj6My0",
    "glpat" + "-" + "Zq7Wn4Kt9Rb2Xc5Vd8Pf",
]


@pytest.mark.parametrize("sample", SAMPLES)
def test_every_known_format_is_found(sample: str) -> None:
    for text in (sample, f"a={sample}\n", f'x("{sample}")', f"\\n{sample}\\n"):
        assert holds_api_key(text.encode())
    assert not holds_api_key(f"Q{sample}"[:12].encode())


def test_a_key_after_a_placeholder_is_found() -> None:
    filler = "gsk_" + "x" * 48
    assert holds_api_key(f"{filler}\n{GROQ_KEY}".encode())
    assert holds_api_key(
        f"GROQ_API_KEY=your_key_here_1\nGROQ_API_KEY={PLAIN_KEY}".encode()
    )


def test_the_samples_reach_every_format_and_every_start() -> None:
    """A new format in ai_hiding needs a sample here and its start in STARTS."""
    assert len(FORMATS) == len(KEY_FORMATS) + 2
    for rule in FORMATS:
        assert any(rule.search(sample.encode()) for sample in SAMPLES)
    for start in STARTS:
        assert any(sample.encode().startswith(start) for sample in SAMPLES)


def test_large_and_hostile_files_are_searched_quickly() -> None:
    size = 512 * 1024
    samples = [
        bytes(range(256)) * (size // 256),
        b"groq_" * (size // 5),
        b"key" * (size // 3),
        b"A" * size,
        b"\0\\n%" * (size // 4),
        *(start * (size // len(start)) for start in STARTS),
        (b"AIza" + b"x" * 40 + b"-") * (size // 45),
        b"groq_api_key " * (size // 13),
        (b"groq_api_key=" + b"a-" * 300) * (size // 613),
        b"gsk_" + b"x" * size,
        (b"GROQ_API_KEY:" + b" " * 30 + b"=" + b" " * 21 + b"x\n") * (size // 66),
        (b"gsk_" + b"x" * 90 + b"-") * (size // 95),
        (b"sk-admin-" + b"texts-for-the-page-" * 4) * (size // 85),
    ]
    started = time.process_time()
    for data in samples:
        holds_api_key(data)
    assert time.process_time() - started < 20


def test_a_large_binary_file_is_searched_quickly() -> None:
    """Three letters such as "key" stand in such a file by chance."""
    data = Random(1).randbytes(8 * 1024 * 1024)
    assert b"key" in data.lower()
    started = time.process_time()
    assert not holds_api_key(data)
    # About one second. A slow computer may need more.
    assert time.process_time() - started < 4
