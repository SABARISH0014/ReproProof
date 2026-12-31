"""Tests for the private script. All folders and versions here are made up."""

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from test_fixed_versions import digest, index_json
from test_repair import FakeDocker

from reproproof import fixed_versions
from reproproof.environment import CommandResult
from reproproof.fixed_versions import load_fixed_versions
from scripts import make_fixed_versions as making

# Made-up cases in the place of the harder ones.
HARDER = {"first-case": "sample-one", "second-case": "sample-two"}
CASES = [*HARDER, *making.EASY]
SECRET = ("1.2.3", "helper-kit", "group", "hidden reason")


class Private:
    """Made-up results in the format of the measuring."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.first = tmp_path / "first"
        # The later results may be inside the folder of the first ones.
        self.later = self.first / "positions"
        self.easy = tmp_path / "easy"
        self.output = tmp_path / "output"
        self.cases = tmp_path / "cases"
        self.hashes = tmp_path / "hashes.json"
        self.cases.mkdir()
        listed = [{"id": k, "package": v, "pin": "1.0"} for k, v in HARDER.items()]
        (self.cases / "candidates.json").write_text(json.dumps({"cases": listed}))
        for folder in (self.first, self.later, self.easy):
            (folder / "index").mkdir(parents=True)
            (folder / "summary.json").write_text("{}")
        freeze = {}
        for package in (*HARDER.values(), "a-reserve"):
            freeze[package] = self.index(self.first, package)
        (self.cases / "freeze.json").write_text(json.dumps({"index": freeze}))
        packages = {
            name: self.index(self.easy, name) for name, _ in making.EASY.values()
        }
        (self.easy / "index.json").write_text(json.dumps({"packages": packages}))
        self.run(self.first, "first-case", "1.1", sample_one="1.1", helper_kit="1.2.3")
        self.run(self.later, "first-case", "1.9", sample_one="1.9", helper_kit="1.10")
        self.run(self.later, "first-case", "2.0", number=2, pytest="9.2.0")
        for case, (package, pin) in making.EASY.items():
            found: dict[str, Any] = {package: pin, "packaging": "25.0"}
            self.run(self.easy, case, pin, **found)
        self.not_installed(self.first, "second-case", "1.0")

    def index(self, folder: Path, package: str) -> dict[str, str]:
        data = index_json(package, ("1.0", "1.1"))
        (folder / "index" / f"{package}.json").write_bytes(data)
        return {"sha256": digest(data)}

    def save(self, folder: Path, case: str, version: str, name: str, run: Any) -> Path:
        path = folder / "runs" / case / version / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(run))
        return path

    def run(
        self, folder: Path, case: str, version: str, number: int = 1, **found: str
    ) -> Path:
        packages = [{"name": name, "version": value} for name, value in found.items()]
        run = {"case": case, "version": version, "packages": packages}
        return self.save(folder, case, version, f"run-{number}.json", run)

    def not_installed(self, folder: Path, case: str, version: str) -> None:
        run = {"case": case, "version": version, "packages": None}
        self.save(folder, case, version, "run-1.json", run)
        # Trouble outside the case is saved under another name and is not read.
        odd = {"case": "x", "version": "y", "packages": [{"name": "odd-kit"}]}
        self.save(folder, case, version, "run-1-not-measured-1.json", odd)

    def options(self) -> list[str]:
        return [
            *("--first", str(self.first)),
            *("--later", str(self.later)),
            *("--easy", str(self.easy)),
        ]

    def build(self) -> int:
        return making.main(["build", *self.options(), "--output", str(self.output)])

    def copy_hashes(self) -> None:
        self.hashes.write_bytes((self.output / making.HASHES_NAME).read_bytes())

    def check(self) -> int:
        return making.main(["check", *self.options(), "--fixed", str(self.output)])

    def limits(self, case: str) -> list[str]:
        return (self.output / "limits" / f"{case}.txt").read_text().splitlines()

    @property
    def reasons(self) -> str:
        return (self.output / making.REASONS).read_text("utf-8")

    def inputs(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for folder in (self.first, self.easy)
            for path in folder.rglob("*")
            if path.is_file()
        }


@pytest.fixture
def private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Private:
    made = Private(tmp_path)
    monkeypatch.setattr(making.measuring, "CASES", made.cases)
    monkeypatch.setattr(making, "HASHES", made.hashes)
    return made


def test_there_are_13_cases_and_the_easy_ones_match_the_repository() -> None:
    tested = making.tested_packages()
    assert len(tested) == 13 and making.EASY.keys() <= tested.keys()
    for case, (package, pin) in making.EASY.items():
        text = (making.CASE_ROOT / case / "project" / "requirements.txt").read_text()
        assert f"{package}=={pin}" in text and tested[case] == package


def test_the_hash_file_of_the_repository_has_only_names_and_hashes() -> None:
    document = json.loads(making.HASHES.read_bytes())
    tested = making.tested_packages()
    assert set(document) == {"cases"} and set(document["cases"]) == set(tested)
    freeze = json.loads((making.measuring.CASES / "freeze.json").read_bytes())["index"]
    limits = set()
    for case, entry in document["cases"].items():
        assert set(entry) == {"limits_sha256", "index_sha256"}
        assert set(entry["index_sha256"]) == {tested[case]}
        index = entry["index_sha256"][tested[case]]
        for value in (entry["limits_sha256"], index):
            assert re.fullmatch("[0-9a-f]{64}", value)
        if case not in making.EASY:
            # The data of the measuring, unchanged since the freeze.
            assert index == freeze[tested[case]]["sha256"]
        limits.add(entry["limits_sha256"])
    # The random lines make every file different, also for equal limits.
    assert len(limits) == len(tested) == 13


def test_build_makes_one_shared_list_without_the_tested_package(
    private: Private, capsys: pytest.CaptureFixture[str]
) -> None:
    before = private.inputs()
    assert private.build() == 0
    assert private.inputs() == before
    screen = capsys.readouterr()
    assert screen.out.count("\n") == 1 and not screen.err
    assert not any(text in screen.out for text in (*SECRET, *CASES))
    expected = {
        # 1.10 is higher than 1.2.3, and the oracle needs packaging 26.4.
        "helper-kit<=1.10",
        "orjson<=3.11.9",
        "ormsgpack<=1.4.0",
        "packaging<=26.4",
        "psutil<=5.9.7",
        "pytest<=9.2.0",
        "sample-one<=1.9",
    }
    for case, package in making.tested_packages().items():
        first, *lines = private.limits(case)
        assert re.fullmatch("# [0-9a-f]{64}", first)
        assert lines == sorted(
            line for line in expected if not line.startswith(f"{package}<=")
        )
    # The random line is new for every case and every run.
    firsts = {private.limits(case)[0] for case in CASES}
    assert len(firsts) == len(CASES)
    private.output = private.root / "again"
    assert private.build() == 0
    assert firsts.isdisjoint(private.limits(case)[0] for case in CASES)


def test_build_copies_only_the_index_data_of_the_tested_packages(
    private: Private,
) -> None:
    private.build()
    names = {path.stem for path in (private.output / "index").iterdir()}
    assert names == set(making.tested_packages().values())
    for name in HARDER.values():
        copied = (private.output / "index" / f"{name}.json").read_bytes()
        assert copied == (private.first / "index" / f"{name}.json").read_bytes()


def test_the_hash_file_has_only_hashes_and_fits_the_product(private: Private) -> None:
    private.build()
    text = (private.output / making.HASHES_NAME).read_text()
    assert "<=" not in text and not any(item in text for item in (*SECRET, "a-reserve"))
    document = json.loads(text)
    assert set(document) == {"cases"} and set(document["cases"]) == set(CASES)
    for case, entry in document["cases"].items():
        assert set(entry) == {"limits_sha256", "index_sha256"}
        assert set(entry["index_sha256"]) == {making.tested_packages()[case]}
        found = load_fixed_versions(
            private.output, case, private.output / making.HASHES_NAME
        )
        assert found.limits == (private.output / f"limits/{case}.txt").read_bytes()


@pytest.mark.parametrize("command", ["build", "check"])
@pytest.mark.parametrize("place", ["first", "later", "easy", "repository"])
def test_nothing_is_written_to_a_folder_that_is_only_read(
    private: Private, command: str, place: str, capsys: pytest.CaptureFixture[str]
) -> None:
    private.build()
    private.copy_hashes()
    before = private.inputs()
    root = making.ROOT if place == "repository" else getattr(private, place)
    private.output = root / "new-output"
    assert getattr(private, command)() == 1
    assert private.inputs() == before and not private.output.exists()
    assert "could not be saved" in capsys.readouterr().out


def test_an_old_output_folder_is_refused(private: Private) -> None:
    assert private.build() == 0
    before = private.limits("first-case")
    assert private.build() == 1
    assert private.limits("first-case") == before


def test_check_says_only_yes_or_no(
    private: Private, capsys: pytest.CaptureFixture[str]
) -> None:
    private.build()
    private.copy_hashes()
    capsys.readouterr()
    before = private.inputs()
    assert private.check() == 0
    screen = capsys.readouterr()
    assert screen.out.splitlines() == [
        *(f"{case}: yes" for case in CASES),
        "all covered",
    ]
    assert not screen.err and private.inputs() == before
    # A case whose versions never installed is not a defect. Only the file says so.
    assert private.reasons == (
        "second-case: note, this case has no package list of its own\n"
    )


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_bytes(text.replace(old, new).encode())


def matching(private: Private) -> None:
    """Give the changed limits their right hash again."""
    document = json.loads(private.hashes.read_bytes())
    data = (private.output / "limits" / "first-case.txt").read_bytes()
    document["cases"]["first-case"]["limits_sha256"] = digest(data)
    private.hashes.write_text(json.dumps(document))


LIMIT_DEFECTS = {
    "tested package": ("helper-kit<=1.10\n", "helper-kit<=1.10\nsample-one<=1.9\n"),
    "no limit": ("helper-kit<=1.10\n", ""),
    "another limit": ("helper-kit<=1.10\n", "helper-kit<=1.2.3\n"),
    "unknown package": ("helper-kit<=1.10\n", "helper-kit<=1.10\nnew-kit<=1.0\n"),
    "two limits": ("helper-kit<=1.10\n", "helper-kit<=1.10\nhelper-kit<=1.9\n"),
    "no upper limit": ("helper-kit<=1.10\n", "helper-kit==1.10\n"),
    "no random line": ("# ", "#"),
}


@pytest.mark.parametrize("defect", LIMIT_DEFECTS)
def test_check_finds_every_defect_of_the_limits(
    private: Private, defect: str, capsys: pytest.CaptureFixture[str]
) -> None:
    private.build()
    private.copy_hashes()
    edit(private.output / "limits" / "first-case.txt", *LIMIT_DEFECTS[defect])
    matching(private)
    assert_only_first_case(private, capsys)


@pytest.mark.parametrize("name", ["limits/first-case.txt", "index/sample-one.json"])
@pytest.mark.parametrize("missing", [True, False])
def test_check_finds_a_missing_or_changed_file(
    private: Private, name: str, missing: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    private.build()
    private.copy_hashes()
    path = private.output / name
    if missing:
        path.unlink()
    else:
        path.write_bytes(path.read_bytes() + b" ")
    assert_only_first_case(private, capsys)


def test_check_compares_the_limits_with_the_hash_of_the_repository(
    private: Private, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only the random line differs, so the limits themselves look right."""
    private.build()
    private.copy_hashes()
    first = private.limits("first-case")[0]
    path = private.output / "limits" / "first-case.txt"
    edit(path, first, "# " + "0" * 64)
    assert_only_first_case(private, capsys)


@pytest.mark.parametrize("file_changed", [True, False])
def test_check_compares_the_index_data_with_both_sources(
    private: Private, file_changed: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """Changed data with a fitting hash, or only a wrong hash in the repository."""
    private.build()
    private.copy_hashes()
    data = index_json("sample-one", ("7.0",))
    if file_changed:
        (private.output / "index" / "sample-one.json").write_bytes(data)
    document = json.loads(private.hashes.read_bytes())
    document["cases"]["first-case"]["index_sha256"] = {"sample-one": digest(data)}
    private.hashes.write_text(json.dumps(document))
    assert_only_first_case(private, capsys)


def test_check_finds_a_hash_of_another_package(
    private: Private, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every hash fits its file, but the job would get no data of its own package."""
    private.build()
    private.copy_hashes()
    document = json.loads(private.hashes.read_bytes())
    cases = document["cases"]
    cases["first-case"]["index_sha256"] = cases["second-case"]["index_sha256"]
    private.hashes.write_text(json.dumps(document))
    assert_only_first_case(private, capsys)


def test_check_finds_a_file_that_a_job_would_refuse(
    private: Private,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private.build()
    private.copy_hashes()
    files = (private.output / "limits").iterdir()
    size = max(path.stat().st_size for path in files)
    monkeypatch.setattr(fixed_versions, "MAX_LIMITS_BYTES", size)
    assert private.check() == 0
    monkeypatch.setattr(fixed_versions, "MAX_LIMITS_BYTES", size - 1)
    assert private.check() == 1
    assert "a job would refuse the files" in private.reasons


@pytest.mark.parametrize(
    "words", [["easy", "--bad", "kit==9.2"], ["kit==9.2"], ["build", "--first"], []]
)
def test_wrong_options_are_not_repeated_on_the_screen(
    words: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    if words[:1] == ["easy"]:
        words = [*words, "--output", "somewhere"]
    with pytest.raises(SystemExit) as stop:
        making.main(words)
    screen = capsys.readouterr()
    assert stop.value.code == 2 and not screen.out
    assert screen.err == "The options are not right. Start the script with --help.\n"


@pytest.mark.parametrize("command", ["build", "easy"])
def test_a_folder_with_files_keeps_its_notes(
    private: Private, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    private.output.mkdir()
    (private.output / making.REASONS).write_text("older notes")
    (private.output / "other.txt").write_text("a file")
    options = private.options() if command == "build" else []
    assert making.main([command, *options, "--output", str(private.output)]) == 1
    assert private.reasons == "older notes"
    assert "must be new or empty" in capsys.readouterr().out
    if command == "build":
        # Also if an input folder is wrong as well.
        options[1] = "relative/first"
        assert making.main(["build", *options, "--output", str(private.output)]) == 1
        assert private.reasons == "older notes"


def test_check_refuses_an_unknown_case(private: Private) -> None:
    private.build()
    private.copy_hashes()
    document = json.loads(private.hashes.read_bytes())
    document["cases"]["other-case"] = document["cases"]["first-case"]
    private.hashes.write_text(json.dumps(document))
    assert private.check() == 1 and "unknown case" in private.reasons


def test_the_highest_version_without_its_local_part(private: Private) -> None:
    found: dict[str, Any] = {"helper-kit": "1.11+cpu", "packaging": "27.1"}
    private.run(private.first, "first-case", "1.1", **found)
    private.build()
    lines = private.limits("second-case")
    assert "helper-kit<=1.11" in lines and "packaging<=27.1" in lines


def test_an_installed_run_without_a_list_is_only_noted_in_the_file(
    private: Private, capsys: pytest.CaptureFixture[str]
) -> None:
    run = {"case": "first-case", "version": "1.1", "packages": None, "installed": True}
    private.save(private.first, "first-case", "1.1", "run-1.json", run)
    private.build()
    private.copy_hashes()
    capsys.readouterr()
    assert private.check() == 0
    assert "note" not in capsys.readouterr().out
    assert "first-case 1.1: note, installed" in private.reasons


def test_check_finds_a_case_that_the_repository_does_not_name(
    private: Private, capsys: pytest.CaptureFixture[str]
) -> None:
    private.build()
    private.copy_hashes()
    document = json.loads(private.hashes.read_bytes())
    del document["cases"]["first-case"]
    private.hashes.write_text(json.dumps(document))
    assert_only_first_case(private, capsys)


def assert_only_first_case(
    private: Private, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert private.check() == 1
    screen = capsys.readouterr()
    assert screen.out.splitlines() == [
        "first-case: no",
        *(f"{case}: yes" for case in CASES[1:]),
        "not all covered",
    ]
    assert not screen.err and "first-case: " in private.reasons


def damage(private: Private, how: str) -> None:
    if how == "changed index":
        path = private.first / "index" / "sample-one.json"
        path.write_bytes(path.read_bytes() + b" ")
    elif how == "unfinished":
        (private.later / "summary.json").unlink()
    elif how == "unreadable run":
        path = private.run(private.first, "first-case", "1.1", helper_kit="1.2.3")
        path.write_text('{"group": "hidden reason", 1.2.3')
    elif how == "odd version":
        private.run(private.first, "first-case", "1.1", helper_kit="hidden reason")
    else:
        run = {"case": "second-case", "version": "1.2.3", "packages": None}
        private.save(private.first, "first-case", "1.1", "run-1.json", run)


@pytest.mark.parametrize("command", ["build", "check"])
@pytest.mark.parametrize(
    "how", ["changed index", "unfinished", "unreadable run", "odd version", "swapped"]
)
def test_a_failure_shows_no_reason_on_the_screen(
    private: Private, command: str, how: str, capsys: pytest.CaptureFixture[str]
) -> None:
    if command == "check":
        private.build()
        private.copy_hashes()
    damage(private, how)
    capsys.readouterr()
    assert getattr(private, command)() == 1
    screen = capsys.readouterr()
    assert screen.out == "Stopped. The reason is in reasons.txt in the output folder.\n"
    assert not screen.err and "Traceback" in private.reasons
    # The user can start again with the same folder after the repair.
    if command == "build":
        assert {path.name for path in private.output.iterdir()} == {making.REASONS}


def test_a_stop_while_the_reason_is_saved_shows_nothing(
    private: Private,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def stop(*_: Any) -> None:
        raise KeyboardInterrupt

    damage(private, "unfinished")
    monkeypatch.setattr(making.measuring, "write", stop)
    stopped = None
    try:
        stopped = private.build()
    except KeyboardInterrupt:
        pytest.fail("Python would show the hidden reason")
    assert stopped == 1 and "could not be saved" in capsys.readouterr().out


# The easy cases


class EasyDocker(FakeDocker):
    """Install everything, except the given versions."""

    def __init__(self, failing: dict[str, CommandResult] | None = None) -> None:
        super().__init__()
        self.failing = failing or {}
        self.steps: list[tuple[str, ...]] = []
        self.targets: list[str] = []

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] == "run":
            self.targets.append(argv[argv.index("--platform") + 1])
        if argv[1] != "exec":
            return super().__call__(argv, timeout=timeout, output_limit=output_limit)
        self.steps.append(tuple(argv[3:]))
        text = (self.containers[argv[2]] / "requirements.txt").read_text()
        name, _, version = text.splitlines()[0].partition("==")
        if "list" in argv:
            return CommandResult(
                0, json.dumps([{"name": name, "version": version}]).encode()
            )
        self.installs.append(f"{name}=={version}")
        return self.failing.get(self.installs[-1], CommandResult(0))


def fetch(package: str) -> bytes:
    # Versions around the pins of the three cases.
    versions = ("1.4.0", "1.4.1", "1.5.0", "3.11.9", "3.11.10", "5.9.7", "5.9.8", "6.0")
    return index_json(package, versions)


def test_easy_saves_every_version_of_the_shared_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output, docker = tmp_path / "easy", EasyDocker()
    making.easy(output, docker, fetch)
    screen = capsys.readouterr().out
    assert screen.splitlines() == [f"{case}: saved" for case in making.EASY]
    # The control gets only its own pin, on its own target.
    assert [item for item in docker.installs if "orjson" in item] == ["orjson==3.11.9"]
    assert docker.targets[-1] == "linux/ppc64le"
    others = [item for item in docker.installs if "orjson" not in item]
    assert "psutil==5.9.7" not in others and "psutil==6.0" in others
    assert len(others) == len(set(others)) == 14
    assert all("pytest" not in step and "-c" not in step for step in docker.steps)
    assert all("--only-binary=:all:" in s for s in docker.steps if "install" in s)
    assert not docker.containers
    saved = json.loads((output / "index.json").read_bytes())["packages"]
    for package, _ in making.EASY.values():
        data = (output / "index" / f"{package}.json").read_bytes()
        assert data == fetch(package) and saved[package]["sha256"] == digest(data)


def test_build_reads_what_easy_wrote(private: Private) -> None:
    private.easy = private.root / "new-easy"
    making.easy(private.easy, EasyDocker(), fetch, say=lambda _: None)
    assert private.build() == 0
    private.copy_hashes()
    assert private.check() == 0
    assert "psutil<=6.0" in private.limits("first-case")


@pytest.mark.parametrize(
    "trouble",
    [
        CommandResult(125, startup_failed=True),
        CommandResult(137),
        CommandResult(1, stderr=b"WARNING: Retrying (Retry(total=0, connect=None))"),
    ],
)
def test_easy_saves_nothing_after_trouble_with_docker_or_the_network(
    tmp_path: Path, trouble: CommandResult
) -> None:
    output = tmp_path / "easy"
    with pytest.raises(making.Problem):
        making.easy(output, EasyDocker({"psutil==5.9.8": trouble}), fetch)
    assert not output.exists()


def test_easy_never_downloads_a_missing_image(tmp_path: Path) -> None:
    calls = []

    def missing(argv: Sequence[str], **_: Any) -> CommandResult:
        calls.append(argv[1])
        return CommandResult(1)

    with pytest.raises(making.Problem, match="image is not on this computer"):
        making.easy(tmp_path / "easy", missing, fetch)
    assert calls == ["image"]


def test_a_version_that_does_not_install_is_no_trouble(tmp_path: Path) -> None:
    missing = b"ERROR: No matching distribution found for psutil==5.9.8"
    docker = EasyDocker({"psutil==5.9.8": CommandResult(1, stderr=missing)})
    output = tmp_path / "easy"
    making.easy(output, docker, fetch, say=lambda _: None)
    case = next(case for case, (name, _) in making.EASY.items() if name == "psutil")
    run = json.loads((output / f"runs/{case}/5.9.8/run-1.json").read_bytes())
    assert run["installed"] is False and run["packages"] is None


def test_a_failure_of_easy_shows_no_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*_: Any, **__: Any) -> CommandResult:
        raise OSError("hidden reason")

    monkeypatch.setattr(making, "easy", broken)
    assert making.main(["easy", "--output", str(tmp_path / "easy")]) == 1
    assert "hidden" not in capsys.readouterr().out
    assert "hidden reason" in (tmp_path / "easy" / making.REASONS).read_text()
