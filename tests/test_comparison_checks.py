"""Tests for the settings, the cases, `check` and `first-error` of the comparison.

No test uses the network or Docker. All folders, limits and versions here are made up.
"""

import json
import socket
import ssl
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_ai_command import Setup
from test_fixed_versions import digest, index_json
from test_repair import IMAGE, TARGET
from test_search_loop import pip_log

from reproproof import jobs
from reproproof.classifier import NO_DISTRIBUTIONS_RULE
from reproproof.environment import CommandResult
from reproproof.fixed_versions import FixedVersions, SavedIndex
from reproproof.jobs import JobInputError, JobRequest, JobService
from reproproof.python_index import IndexErrorResponse
from scripts import measure_harder_cases as measuring
from scripts import run_comparison
from scripts.comparison import cases as cases_module
from scripts.comparison import private
from scripts.comparison.cases import ComparisonCase, fixed_loader, load_cases
from scripts.comparison.check import Checker, Computer, Line
from scripts.comparison.first_error import First, first_errors, judge
from scripts.comparison.private import Stop, load_settings, only_one, write_template

AI_HOST = "ai.example"
PASSED = CommandResult(0)

# The settings


def settings_of(home: Path, **values: object) -> private.Settings:
    home.mkdir(exist_ok=True)
    text = "".join(f"{name} = {value}\n" for name, value in values.items())
    (home / private.SETTINGS).write_text("# comment\n\n" + text, "utf-8")
    return load_settings(home)


def test_the_template_is_written_once_and_read_back(tmp_path: Path) -> None:
    home = tmp_path / "home"
    with pytest.raises(Stop, match="settings"):
        load_settings(home)
    assert write_template(home)
    assert set(load_settings(home).values) == set(private.NAMES)
    (home / private.SETTINGS).write_text("output = X\n")
    assert not write_template(home)
    assert (home / private.SETTINGS).read_text() == "output = X\n"


def test_a_path_can_have_spaces_and_quotes(tmp_path: Path) -> None:
    folder = tmp_path / "with space"
    folder.mkdir()
    found = settings_of(tmp_path / "home", fixed_versions=f'"{folder}"')
    assert found.folder("fixed_versions") == folder.resolve()


@pytest.mark.parametrize("line", ["output", "outptu = x", "output = a\noutput = b"])
def test_a_line_that_is_not_understood_is_named_by_its_number(
    tmp_path: Path, line: str
) -> None:
    (tmp_path / private.SETTINGS).write_text(line)
    with pytest.raises(Stop, match=r"^Line [12] of the settings file"):
        load_settings(tmp_path)


def test_no_message_repeats_a_value(tmp_path: Path) -> None:
    inside = measuring.ROOT / "private-inside"
    found = settings_of(
        tmp_path / "home",
        output=inside,
        fixed_versions=tmp_path / "private-missing",
        first_results="private-relative",
        later_results="",
    )
    assert "private" not in repr(found)
    for call in (
        found.output,
        lambda: found.folder("fixed_versions"),
        lambda: found.folder("first_results"),
        lambda: found.folder("later_results"),
        found.key_file,
    ):
        with pytest.raises(Stop) as caught:
            call()
        assert "private" not in str(caught.value)
    assert not inside.exists()


def test_the_output_is_never_inside_a_folder_that_is_only_read(tmp_path: Path) -> None:
    found = settings_of(
        tmp_path / "home", first_results=tmp_path / "first", output=tmp_path / "first/x"
    )
    with pytest.raises(Stop, match="first_results"):
        found.output()
    assert not (tmp_path / "first").exists()


def test_only_one_command_runs_at_a_time(tmp_path: Path) -> None:
    with (
        only_one(tmp_path),
        pytest.raises(Stop, match="is running"),
        only_one(tmp_path),
    ):
        raise AssertionError
    with only_one(tmp_path):
        pass


def test_a_result_folder_is_never_used_twice(tmp_path: Path) -> None:
    made = [private.new_folder(tmp_path, "checks") for _ in range(12)]
    assert len(set(made)) == 12 and made == sorted(made)


def test_an_old_temporary_file_is_never_written_through(tmp_path: Path) -> None:
    other = tmp_path / "other.json"
    other.write_text("keep")
    # A hard link needs no right of its own on Windows.
    (tmp_path / "result.json.tmp").hardlink_to(other)
    private.save(tmp_path / "result.json", {"private": 1})
    assert other.read_text() == "keep"
    assert json.loads((tmp_path / "result.json").read_bytes()) == {"private": 1}


def test_nothing_private_is_saved_in_the_repository() -> None:
    path = measuring.ROOT / "private-inside.json"
    with pytest.raises(measuring.MeasuringStopped):
        private.save(path, {})
    assert not path.exists() and not path.with_name(path.name + ".tmp").exists()


# The cases


def test_the_13_cases_and_their_time_limits() -> None:
    cases = load_cases()
    kinds = [case.kind for case in cases]
    assert (len(cases), kinds.count("harder"), kinds.count("easy")) == (13, 10, 2)
    for case in cases:
        harder = case.kind == "harder"
        assert case.step_timeout == (120 if harder else None)
        assert case.install_seconds == (60 if case.kind == "easy" else 120)
        assert (case.folder / "case.json").is_file()
    assert {case.target.cpu for case in cases} == {"arm64", "ppc64le"}


def copied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    import shutil

    harder, usual = tmp_path / "harder-cases", tmp_path / "cases"
    shutil.copytree(measuring.CASES, harder)
    usual.mkdir()
    for name in cases_module.OTHERS:
        shutil.copytree(jobs.CASE_ROOT / name, usual / name)
    monkeypatch.setattr(measuring, "CASES", harder)
    monkeypatch.setattr(cases_module, "CASE_ROOT", usual)
    return harder, usual


@pytest.mark.parametrize("place", ["harder", "added", "usual", "oracle"])
def test_a_changed_case_stops_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    harder, usual = copied(tmp_path, monkeypatch)
    assert len(load_cases()) == 13
    folder = min(path for path in harder.iterdir() if path.is_dir())
    path = {
        "harder": folder / "project" / "requirements.txt",
        "added": folder / "project" / "added.txt",
        "usual": usual / "py-psutil-arm64-repair/project/requirements.txt",
        "oracle": usual / "py-psutil-arm64-repair/oracle.py",
    }[place]
    with path.open("ab") as stream:
        stream.write(b"\n# changed\n")
    with pytest.raises(Stop):
        load_cases()


# The harder cases in the job service


def harder_request(tmp_path: Path) -> JobRequest:
    case = next(case for case in load_cases() if case.kind == "harder")
    return JobRequest(tmp_path / "output", case=case.folder / "case.json")


def test_only_python_code_can_open_the_harder_cases(tmp_path: Path) -> None:
    request = harder_request(tmp_path)
    for service in (JobService(), Setup(tmp_path, {}).service):
        with pytest.raises(JobInputError, match="benchmarks/cases"):
            service.submit(request)
    service = JobService(more_cases=measuring.CASES)
    service.submit(request)
    # The usual cases still work there, and any other folder is still refused.
    usual = jobs.CASE_ROOT / "py-psutil-arm64-repair" / "case.json"
    JobService(more_cases=measuring.CASES).submit(
        JobRequest(tmp_path / "output", case=usual)
    )
    other = tmp_path / "cases" / "py-psutil-arm64-repair" / "case.json"
    other.parent.mkdir(parents=True)
    other.write_bytes(usual.read_bytes())
    with pytest.raises(JobInputError):
        JobService(more_cases=measuring.CASES).submit(
            JobRequest(tmp_path / "output", case=other)
        )


# check


class Machine(Computer):
    power, free, awake = True, 11 * 1000**3, True

    def on_power(self) -> bool:
        return self.power

    def free_bytes(self, path: Path) -> int:
        return self.free

    def stay_awake(self, wanted: bool) -> bool:
        return self.awake


class Docker:
    """Answers the commands of the check."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.answers: dict[str, CommandResult] = {}
        self.left = [b"", b""]

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        self.calls.append(tuple(argv))
        kind = self.kind(argv)
        if kind in self.answers:
            return self.answers[kind]
        if kind == "ps":
            return CommandResult(0, self.left.pop(0))
        if kind.startswith("image"):
            return CommandResult(0, kind.split()[1].encode() + b"\n")
        return CommandResult(
            0,
            {
                "version": b"linux\n",
                "online": b"online\n",
                "run arm64": b"aarch64\n",
                "run ppc64le": b"ppc64le\n",
                "rm": argv[-1].encode(),
            }[kind],
        )

    def kind(self, argv: Sequence[str]) -> str:
        if argv[1] == "image":
            arm = next(case.image for case in load_cases())
            return "image arm64" if argv[-1] == arm else "image ppc64le"
        if argv[1] == "run":
            if "HTTPSConnection" in argv[-1]:
                return "online"
            return f"run {argv[argv.index('--platform') + 1].split('/')[1]}"
        return argv[1]


class Opened:
    def close(self) -> None:
        pass


class Outside:
    """Every part of the check with a good answer, until a test changes one."""

    def __init__(self) -> None:
        self.docker, self.machine, self.time = Docker(), Machine(), 0.0
        # Seconds, or an error, for each host and kind of address.
        self.net: dict[tuple[str, int], float | OSError] = {}
        self.missing: set[int] = set()
        self.index: Any = lambda note: self
        self.asked: list[tuple[str, float]] = []
        self.checker = Checker(
            self.docker,
            self.machine,
            resolve=self.resolve,
            attempt=self.attempt,
            index=lambda note: self.index(note),
            now=lambda: self.time,
        )

    def releases(self, package: str, *, timeout: float) -> None:
        self.asked.append((package, timeout))

    def resolve(self, host: str, *rest: object) -> list[tuple[Any, ...]]:
        return [
            (family, 0, 0, "", (host, 443))
            for family in (socket.AF_INET6, socket.AF_INET)
            if family not in self.missing
        ]

    def attempt(
        self, address: tuple[Any, ...], host: str, context: object, seconds: float
    ) -> Opened:
        assert seconds == 5
        found = self.net.get((host, address[0]), 0.1)
        if isinstance(found, OSError):
            raise found
        self.time += found
        return Opened()

    def all(self, tmp_path: Path, fixed: Any = lambda name: None) -> list[Line]:
        return self.checker.all(AI_HOST, tmp_path, load_cases, fixed)


def bad(lines: list[Line]) -> list[str]:
    return [line.name for line in lines if not line.ok]


def test_a_good_check_has_every_line(tmp_path: Path) -> None:
    outside = Outside()
    lines = outside.all(tmp_path)
    assert bad(lines) == []
    hosts = ("pypi.org", "files.pythonhosted.org", AI_HOST)
    assert [line.name for line in lines] == [
        "Power supply is connected",
        "At least 10 GB are free",
        "No sleep mode while a command runs",
        "Files of the cases",
        "Limits and index data",
        *(f"{kind} to {host}" for host in hosts for kind in ("IPv4", "IPv6")),
        "Package index",
        "Docker answers",
        "No container of ours is left",
        "Image for arm64",
        "Image for ppc64le",
        "Container for arm64 starts",
        "Container reaches the package index",
        "Container for ppc64le starts",
        "Containers are removed again",
    ]
    assert outside.asked == [("pip", 10.0)]
    runs = [argv for argv in outside.docker.calls if argv[1] == "run"]
    assert len(runs) == 3
    for argv in runs:
        assert {"--rm", "--pull=never", "--cap-drop=ALL", "--read-only"} <= set(argv)
        assert "--privileged" not in argv
        assert argv[argv.index("--user") + 1] == "65532:65532"
        assert argv[argv.index("--name") + 1].startswith("reproproof-")


@pytest.mark.parametrize("host", ["pypi.org", "files.pythonhosted.org", AI_HOST])
@pytest.mark.parametrize("family", [socket.AF_INET, socket.AF_INET6])
@pytest.mark.parametrize(
    "trouble",
    [TimeoutError(), ConnectionRefusedError(), ssl.SSLCertVerificationError()],
)
def test_one_dead_kind_of_address_is_not_ok(
    host: str, family: int, trouble: OSError
) -> None:
    """Also dead IPv6 with a working IPv4."""
    outside = Outside()
    outside.net[host, family] = trouble
    kind = "IPv4" if family == socket.AF_INET else "IPv6"
    lines = outside.checker.connection(AI_HOST)
    assert bad(lines) == [f"{kind} to {host}"]
    (line,) = [line for line in lines if not line.ok]
    wrong = isinstance(trouble, ssl.SSLCertVerificationError)
    assert line.note == ("wrong certificate" if wrong else "no answer")


def test_a_slow_connection_is_not_ok() -> None:
    outside = Outside()
    outside.net[AI_HOST, socket.AF_INET] = 4.9
    assert bad(outside.checker.connection(AI_HOST)) == []
    outside.net[AI_HOST, socket.AF_INET] = 5.0
    assert bad(outside.checker.connection(AI_HOST)) == [f"IPv4 to {AI_HOST}"]


def test_a_network_without_ipv6_is_ok_and_one_without_ipv4_is_not() -> None:
    outside = Outside()
    outside.missing = {socket.AF_INET6}
    assert bad(outside.checker.connection(AI_HOST)) == []
    outside.missing = {socket.AF_INET}
    assert len(bad(outside.checker.connection(AI_HOST))) == 3


def test_a_failed_or_slow_name_lookup_is_not_ok() -> None:
    outside, real = Outside(), socket.gaierror()

    def failed(host: str, *rest: object) -> list[tuple[Any, ...]]:
        raise real

    def slow(host: str, *rest: object) -> list[tuple[Any, ...]]:
        outside.time += 5.0
        return outside.resolve(host)

    for resolve in (failed, slow):
        outside.checker.resolve = resolve
        assert len(bad(outside.checker.connection(AI_HOST))) == 3


def test_a_slow_package_index_is_not_ok() -> None:
    outside = Outside()

    def slow(package: str, *, timeout: float) -> None:
        outside.time += 10.0

    outside.releases = slow  # type: ignore[method-assign]
    assert not outside.checker.package_index().ok


def test_the_package_index_is_asked_once_and_directly() -> None:
    outside = Outside()

    def lost(package: str, *, timeout: float) -> None:
        outside.asked.append((package, timeout))
        raise IndexErrorResponse("wrong certificate", temporary=True)

    outside.releases = lost  # type: ignore[method-assign]
    assert not outside.checker.package_index().ok
    assert len(outside.asked) == 1


def test_ipv4_that_replaced_ipv6_is_not_ok() -> None:
    outside = Outside()

    def index(note: Any) -> Any:
        note("pypi.org", 5.0)
        return outside

    outside.index = index
    assert not outside.checker.package_index().ok


DOCKER = [
    ("version", CommandResult(1), "Docker answers"),
    ("version", CommandResult(None, interruption="timeout"), "Docker answers"),
    ("ps", CommandResult(0, b"reproproof-step-1\n"), "No container of ours is left"),
    ("ps", CommandResult(1), "No container of ours is left"),
    ("image arm64", CommandResult(1), "Image for arm64"),
    ("image ppc64le", CommandResult(0, b"arm64"), "Image for ppc64le"),
    ("online", CommandResult(1), "Container reaches the package index"),
    ("run ppc64le", CommandResult(0, b"aarch64"), "Container for ppc64le starts"),
]


@pytest.mark.parametrize(("kind", "result", "name"), DOCKER)
def test_every_docker_problem_is_not_ok(
    tmp_path: Path, kind: str, result: CommandResult, name: str
) -> None:
    outside = Outside()
    outside.docker.answers[kind] = result
    assert bad(outside.all(tmp_path)) == [name]
    if not kind.startswith(("run", "online")):
        # Nothing starts as long as something else is wrong. An image is never pulled.
        assert not [argv for argv in outside.docker.calls if argv[1] == "run"]


def test_a_container_that_stays_is_not_ok(tmp_path: Path) -> None:
    outside = Outside()
    outside.docker.left = [b"", b"reproproof-check-1"]
    assert bad(outside.all(tmp_path)) == ["Containers are removed again"]


@pytest.mark.parametrize(
    "answer",
    [
        CommandResult(None, interruption="timeout"),
        # Docker lost contact, maybe after it had created the container.
        CommandResult(125, stderr=b"unexpected EOF"),
    ],
)
def test_a_container_that_hangs_is_stopped(
    tmp_path: Path, answer: CommandResult
) -> None:
    outside = Outside()
    outside.docker.answers["online"] = answer
    assert bad(outside.all(tmp_path)) == ["Container reaches the package index"]
    (killed,) = [argv for argv in outside.docker.calls if argv[1] == "rm"]
    assert killed[3] in [
        argv[argv.index("--name") + 1]
        for argv in outside.docker.calls
        if argv[1] == "run"
    ]


def test_the_computer_and_the_files(tmp_path: Path) -> None:
    outside = Outside()
    outside.machine.power, outside.machine.awake = False, False
    outside.machine.free = 10 * 1000**3 - 1

    def changed(name: str) -> None:
        raise Stop("changed")

    assert bad(outside.all(tmp_path, changed)) == [
        "Power supply is connected",
        "At least 10 GB are free",
        "No sleep mode while a command runs",
        "Limits and index data",
    ]
    lines = outside.checker.all(AI_HOST, tmp_path, lambda: changed(""), changed)  # type: ignore[func-returns-value, arg-type, return-value]
    assert "Files of the cases" in bad(lines)


def test_a_network_that_fails_only_in_containers_is_seen_around_a_job() -> None:
    outside = Outside()
    outside.docker.answers["online"] = CommandResult(1)
    lines = outside.checker.around_job(AI_HOST, load_cases())
    assert bad(lines) == ["Container reaches the package index"]
    # Also if the job left a container.
    outside.docker.left = [b"reproproof-step-1"]
    assert "Container reaches the package index" in bad(
        outside.checker.around_job(AI_HOST, load_cases())
    )


def test_the_short_check_around_a_job() -> None:
    outside, cases = Outside(), load_cases()
    assert bad(outside.checker.around_job(AI_HOST, cases)) == []
    outside.net["pypi.org", socket.AF_INET6] = TimeoutError()
    outside.docker.left = [b"reproproof-step-1"]
    assert bad(outside.checker.around_job(AI_HOST, cases)) == [
        "IPv6 to pypi.org",
        "No container of ours is left",
    ]
    outside.docker.answers["version"] = CommandResult(1)
    assert "Docker answers" in bad(outside.checker.around_job(AI_HOST, cases))


# first-error


def small_case(tmp_path: Path, name: str, kind: Any = "harder") -> ComparisonCase:
    project = tmp_path / "cases" / name / "project"
    project.mkdir(parents=True)
    (project / "requirements.txt").write_text(f"{name}==2.0\nother-kit==1.0\n")
    return ComparisonCase(name, kind, project.parent, TARGET, IMAGE)


def conflict(name: str = "with-limit") -> CommandResult:
    """What pip 25.0.1 writes about a conflict, with or without a part of a limit."""
    path = Path(__file__).parent / f"fixtures/pip_limits/real-real-conflict-{name}"
    output, errors = (
        Path(f"{path}.{name}.log").read_bytes() for name in ("stdout", "stderr")
    )
    return CommandResult(1, output, errors)


class Installs:
    """Answers the install of each case, with and without limits, in order."""

    def __init__(self, **answers: list[CommandResult]) -> None:
        self.answers = answers
        self.order: list[str] = []
        self.commands: list[tuple[str, ...]] = []
        self.containers: dict[str, str] = {}
        self.seconds: list[float] = []

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] == "run":
            mount = argv[argv.index("--mount") + 1]
            workspace = Path(mount.split("source=")[1].split(",target=")[0])
            package = (workspace / "requirements.txt").read_text().split("==")[0]
            way = "with" if any("PIP_CONSTRAINT" in arg for arg in argv) else "without"
            self.containers[argv[argv.index("--name") + 1]] = (
                f"{package.replace('-', '_')}_{way}"
            )
        elif argv[1] == "exec":
            self.commands.append(tuple(argv[3:]))
            self.seconds.append(timeout)
            key = self.containers[argv[2]]
            self.order.append(key)
            waiting = self.answers[key]
            return waiting.pop(0) if len(waiting) > 1 else waiting[0]
        else:
            assert argv[1] == "rm"
            self.containers.pop(argv[3])
        return PASSED


def fixed(name: str) -> FixedVersions:
    return FixedVersions(b"helper<=1.0\n", "0" * 64, SavedIndex({}), {})


def failure(name: str = "alpha-kit") -> CommandResult:
    return CommandResult(1, stderr=pip_log(name))


LOST = CommandResult(None, interruption="timeout")


def judged(
    tmp_path: Path, installs: Installs, *cases: ComparisonCase
) -> tuple[bool, list[str], Any]:
    said: list[str] = []
    folder = tmp_path / "result"
    passed = first_errors(cases, fixed, installs, folder, said.append, "a hash")
    assert not installs.containers
    return passed, said, json.loads((folder / "result.json").read_bytes())


def test_equal_first_errors_and_a_control_that_installs(tmp_path: Path) -> None:
    installs = Installs(
        alpha_kit_with=[failure()],
        alpha_kit_without=[failure()],
        beta_kit_with=[PASSED],
        beta_kit_without=[PASSED],
    )
    cases = (
        small_case(tmp_path, "alpha-kit"),
        small_case(tmp_path, "beta-kit", "control"),
    )
    passed, said, saved = judged(tmp_path, installs, *cases)
    assert passed and saved["passed"]
    assert said == ["alpha-kit: same", "beta-kit: same"]
    # Only installs ran: no test, no oracle and no second version.
    assert len(installs.commands) == 4
    for command in installs.commands:
        assert command[:5] == ("python", "-m", "pip", "install", "--user")
        assert "--only-binary=:all:" in command


@pytest.mark.parametrize(
    ("limited", "free"),
    [
        (failure("other-kit"), failure()),
        (CommandResult(1, stderr=b"error: something else"), failure()),
        (PASSED, failure()),
        (failure(), PASSED),
        # Nothing fails, although this case should.
        (PASSED, PASSED),
        (conflict(), failure()),
    ],
)
def test_another_first_error_blocks_the_comparison(
    tmp_path: Path, limited: CommandResult, free: CommandResult
) -> None:
    installs = Installs(alpha_kit_with=[limited], alpha_kit_without=[free])
    passed, said, saved = judged(tmp_path, installs, small_case(tmp_path, "alpha-kit"))
    assert not passed and not saved["passed"]
    assert said == ["alpha-kit: different"]


def test_a_conflict_with_a_part_of_a_limit_is_recognised(tmp_path: Path) -> None:
    """The project has a conflict of its own, and a limit has a part in it too."""
    installs = Installs(
        alpha_kit_with=[conflict()], alpha_kit_without=[conflict("no-limits")]
    )
    judged(tmp_path, installs, small_case(tmp_path, "alpha-kit"))
    path = tmp_path / "result" / "installs" / "alpha-kit.json"
    saved = {item["way"]: item for item in json.loads(path.read_bytes())}
    assert saved["with"]["limited"] and not saved["without"]["limited"]


@pytest.mark.parametrize("field", ["result", "kind", "rule", "packages"])
def test_every_compared_field_decides_alone(tmp_path: Path, field: str) -> None:
    case = small_case(tmp_path, "alpha-kit")
    first = First("failed", "kind", "rule", ("alpha-kit",), "exact", log="one")
    # The rest is only noted for the user.
    other = replace(first, precision="none", limited=True, log="two")
    assert judge(case, {"with": first, "without": other})[0] == "same"
    changed: dict[str, Any] = {field: ("beta",) if field == "packages" else "other"}
    found = {"with": replace(first, **changed), "without": first}
    assert judge(case, found)[0] == "different"


def test_each_install_has_the_time_of_its_case(tmp_path: Path) -> None:
    kinds = {"harder": 120.0, "easy": 60.0, "control": 120.0}
    installs = Installs(
        **{f"{kind}_{way}": [PASSED] for kind in kinds for way in ("with", "without")}
    )
    judged(tmp_path, installs, *(small_case(tmp_path, kind, kind) for kind in kinds))
    wanted = [found for found in kinds.values() for _ in range(2)]
    # The product takes off the time since the start, which Windows shows as zero.
    assert installs.seconds == pytest.approx(wanted, abs=1.0)
    assert all(a <= b for a, b in zip(installs.seconds, wanted, strict=True))


@pytest.mark.parametrize("other", [b"", b"error: something else"])
def test_two_failures_that_nobody_can_name_are_not_the_same(
    tmp_path: Path, other: bytes
) -> None:
    installs = Installs(
        alpha_kit_with=[CommandResult(1)],
        alpha_kit_without=[CommandResult(1, stderr=other)],
    )
    case = small_case(tmp_path, "alpha-kit")
    assert judged(tmp_path, installs, case)[:2] == (False, ["alpha-kit: no answer"])


def no_versions(*names: str) -> CommandResult:
    """pip's words if a package has no usable file at all."""
    return CommandResult(
        1,
        stderr=b"".join(
            pip_log(name).replace(b"2.1, 2.2", b"none") + b"\n" for name in names
        ),
    )


UNNAMED = CommandResult(1, stderr=b"error: something else")


@pytest.mark.parametrize(
    ("limited", "free", "answer"),
    [
        (no_versions("alpha-kit"), no_versions("alpha-kit"), "same"),
        (no_versions("alpha-kit"), no_versions("other-kit"), "different"),
        (no_versions("alpha-kit"), UNNAMED, "no answer"),
        (UNNAMED, no_versions("alpha-kit"), "no answer"),
        (UNNAMED, UNNAMED, "no answer"),
    ],
)
def test_no_versions_available_is_a_clear_failure(
    tmp_path: Path, limited: CommandResult, free: CommandResult, answer: str
) -> None:
    installs = Installs(alpha_kit_with=[limited], alpha_kit_without=[free])
    passed, said, _ = judged(tmp_path, installs, small_case(tmp_path, "alpha-kit"))
    assert said == [f"alpha-kit: {answer}"] and passed == (answer == "same")


def test_no_versions_available_without_a_package_is_no_answer(tmp_path: Path) -> None:
    case = small_case(tmp_path, "alpha-kit")
    named = First("failed", "unknown", NO_DISTRIBUTIONS_RULE, ("alpha-kit",))
    unnamed = replace(named, packages=())
    assert judge(case, {"with": named, "without": named})[0] == "same"
    for first, second in ((unnamed, unnamed), (named, unnamed), (unnamed, named)):
        assert judge(case, {"with": first, "without": second})[0] == "no answer"


def test_a_control_that_fails_is_different(tmp_path: Path) -> None:
    installs = Installs(alpha_kit_with=[failure()], alpha_kit_without=[failure()])
    case = small_case(tmp_path, "alpha-kit", "control")
    assert judged(tmp_path, installs, case)[:2] == (False, ["alpha-kit: different"])


def test_only_an_install_without_an_answer_is_repeated(tmp_path: Path) -> None:
    installs = Installs(
        alpha_kit_with=[LOST, LOST, failure()], alpha_kit_without=[failure()]
    )
    case = small_case(tmp_path, "alpha-kit")
    assert judged(tmp_path, installs, case)[:2] == (True, ["alpha-kit: same"])
    assert installs.order == [
        "alpha_kit_with",
        "alpha_kit_without",
        "alpha_kit_with",
        "alpha_kit_with",
    ]


@pytest.mark.parametrize(
    "lost",
    [
        LOST,
        CommandResult(137),
        CommandResult(125),
        CommandResult(
            1,
            stderr=b"WARNING: Retrying (Retry(total=0, connect=None, read=None, "
            b"redirect=None, status=None)) after connection broken by 'NewConnection"
            b"Error': /simple/alpha-kit/\n"
            + pip_log("alpha-kit").replace(b"2.1, 2.2", b"none"),
        ),
    ],
)
def test_no_answer_after_two_repeats_blocks_as_well(
    tmp_path: Path, lost: CommandResult
) -> None:
    installs = Installs(alpha_kit_with=[lost], alpha_kit_without=[failure()])
    case = small_case(tmp_path, "alpha-kit")
    assert judged(tmp_path, installs, case)[:2] == (False, ["alpha-kit: no answer"])
    assert installs.order.count("alpha_kit_with") == 3


def test_a_container_that_stays_stops_first_error(tmp_path: Path) -> None:
    class Stays(Installs):
        def __call__(self, argv: Sequence[str], **options: Any) -> CommandResult:
            if argv[1] == "rm":
                return CommandResult(1)
            return super().__call__(argv, **options)

    installs = Stays(alpha_kit_with=[failure()], alpha_kit_without=[failure()])
    with pytest.raises(Stop, match="could not be removed"):
        judged(tmp_path, installs, small_case(tmp_path, "alpha-kit"))


# The commands


def test_the_command_shows_no_reason_and_needs_a_good_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside, said = Outside(), []  # type: ignore[var-annotated]
    outside.docker.left = [b"", b"", b"reproproof-step-1"]
    home, folder = tmp_path / "home", tmp_path / "fixed"
    folder.mkdir()
    settings_of(home, output=tmp_path / "output", fixed_versions=folder)
    case = small_case(tmp_path, "alpha-kit")
    installs = Installs(
        alpha_kit_with=[failure("private-kit")], alpha_kit_without=[failure()]
    )
    monkeypatch.setattr(run_comparison, "fixed_loader", lambda path: fixed)
    monkeypatch.setattr(run_comparison, "first_errors", _with(first_errors, [case]))
    command = run_comparison.Command(
        home=home,
        executor=installs,
        computer=outside.machine,
        checker=outside.checker,
        say=said.append,
    )
    assert run_comparison.main(["first-error"], command) == 1
    assert "alpha-kit: different" in said
    for text in ("private-kit", "2.0", "helper", str(tmp_path)):
        assert text not in "\n".join(said)
    installs.order.clear()
    # A container is left now, so the check fails and no install starts.
    assert run_comparison.main(["first-error"], command) == 1
    assert installs.order == []
    assert len(list((tmp_path / "output" / "checks").iterdir())) == 2


def _with(real: Any, chosen: list[ComparisonCase]) -> Any:
    return lambda cases, *rest: real(chosen, *rest)


def test_a_wrong_option_is_not_repeated(capsys: pytest.CaptureFixture[str]) -> None:
    for arguments in (["C:/private-folder"], ["check", "C:/private-folder"]):
        with pytest.raises(SystemExit):
            run_comparison.main(arguments)
    screen = capsys.readouterr()
    assert "private-folder" not in screen.out + screen.err


def test_an_unknown_error_shows_only_its_kind(tmp_path: Path) -> None:
    said: list[str] = []

    class Broken(run_comparison.Command):
        def run(self, name: str, trial: bool = False) -> bool:
            raise RuntimeError("private words")

    command = Broken(home=tmp_path, say=said.append)
    assert run_comparison.main(["check"], command) == 1
    assert said == ["Stopped by an error of the script: RuntimeError."]


def test_missing_limits_stop_without_a_live_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashes = tmp_path / "hashes.json"
    monkeypatch.setattr(cases_module, "FIXED_HASHES", hashes)
    folder = tmp_path / "fixed"
    for name in ("limits", "index"):
        (folder / name).mkdir(parents=True)
    index = index_json("alpha-kit", ("1.0",))
    (folder / "limits" / "one.txt").write_bytes(b"x<=1\n")
    (folder / "index" / "alpha-kit.json").write_bytes(index)
    entry = {
        "limits_sha256": digest(b"x<=1\n"),
        "index_sha256": {"alpha-kit": digest(index)},
    }
    hashes.write_text(json.dumps({"cases": {"one": entry}}))
    assert fixed_loader(folder)("one").limits == b"x<=1\n"
    (folder / "limits" / "one.txt").write_bytes(b"x<=2\n")
    for name in ("one", "two"):
        with pytest.raises(Stop):
            fixed_loader(folder)(name)
    assert replace(small_case(tmp_path, "one"), kind="easy").install_seconds == 60
