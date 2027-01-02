"""No container of ours stays behind, whatever ends the step or the start."""

from collections.abc import Callable, Sequence
from pathlib import Path
from threading import Event

import pytest
from test_repair import (
    IMAGE,
    MANIFEST,
    TARGET,
    FakeDocker,
    FakeIndex,
    supplied_oracle,
)

from reproproof import jobs
from reproproof.acquisition import acquire_local
from reproproof.environment import (
    CLEANUP_PAUSE,
    CLEANUP_TIMEOUT,
    CommandResult,
    ProbeUnavailable,
    _remove_container,
    is_cleanup,
    probe_target,
)
from reproproof.execution import project_container
from reproproof.repair import RepairReport, repair_project

LOST = CommandResult(125, stderr=b"Cannot connect to the Docker daemon")
OTHERS = ("database", "reproproof-step-of-another-program")


class Daemon(FakeDocker):
    """Answers like Docker 29 and remembers each container and its state."""

    def __init__(self, passing: str | None = None, **options: object) -> None:
        super().__init__(passing, **options)  # type: ignore[arg-type]
        self.states = dict.fromkeys(OTHERS, "running")
        self.cleanups: list[tuple[str, float]] = []

    def __call__(
        self, argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        if argv[1] in ("kill", "rm"):
            name = argv[-1]
            self.cleanups.append((name, timeout))
            return self.clean(argv[1], name)
        result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
        if "--detach" in argv:
            self.states[argv[argv.index("--name") + 1]] = "running"
        return result

    def clean(self, command: str, name: str) -> CommandResult:
        state = self.states.get(name)
        if command == "kill" and state != "running":
            problem = "is not running" if state else "No such container"
            return CommandResult(1, stderr=f"{problem}: {name}".encode())
        if state is None:
            # Docker 29 says nothing and exits with 0.
            return CommandResult(0)
        del self.states[name]
        self.containers.pop(name, None)
        return CommandResult(0, f"{name}\n".encode())

    def left(self) -> list[str]:
        assert set(OTHERS) <= set(self.states), "touched a container of someone else"
        return [name for name in self.states if name not in OTHERS]


@pytest.fixture
def source(tmp_path: Path) -> Path:
    project = tmp_path / "source"
    project.mkdir()
    (project / MANIFEST).write_bytes(b"sample-widget==2.0\n")
    return project


def repair(
    source: Path,
    docker: Callable[..., CommandResult],
    clock: Callable[[], float] = lambda: 0.0,
    *,
    oracle: bool = False,
) -> RepairReport:
    return repair_project(
        source,
        TARGET,
        IMAGE,
        (MANIFEST,),
        source.parent / "output",
        executor=docker,
        index=FakeIndex(),
        clock=clock,
        step_timeout=10,
        wall_seconds=60,
        supplied_validation=supplied_oracle() if oracle else None,
    )


@pytest.mark.parametrize("step", ["install", "oracle"])
def test_the_time_of_the_job_ends_during_a_step(source: Path, step: str) -> None:
    now = [0.0]

    class Slow(Daemon):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
            if argv[1] == "exec" and ("pip" in argv) is (step == "install"):
                now[0] = 60.0
                return CommandResult(None, interruption="timeout")
            return result

    docker = Slow(baseline=CommandResult(0), oracle_results=[CommandResult(0)])
    report = repair(source, docker, lambda: now[0], oracle=True)
    assert report.outcome == "unavailable" and not report.result.verified
    assert report.attempts[-1].interruption == "wall-clock budget"
    assert docker.left() == []


@pytest.mark.parametrize("state", ["running", "created"])
def test_contact_is_lost_just_after_the_start(source: Path, state: str) -> None:
    class Lost(Daemon):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
            if "--detach" in argv:
                self.states[argv[argv.index("--name") + 1]] = state
                return LOST
            return result

    docker = Lost()
    report = repair(source, docker)
    assert report.outcome == "unavailable" and not docker.installs
    assert docker.left() == []


NAME = "reproproof-step-" + "0" * 32
UNCLEAR = "; Docker cleanup was not confirmed"
REMOVED = CommandResult(0, f"{NAME}\n".encode())
# Docker 29 prints nothing for a missing container, older versions print an error.
NEW_MISSING = CommandResult(0)
OLD_MISSING = CommandResult(1, stderr=f"Error: No such container: {NAME}".encode())
FAILS = CommandResult(1, stderr=b"removal is already in progress")
HANGS = CommandResult(None, interruption="timeout")


@pytest.mark.parametrize(
    ("answers", "started", "note"),
    [
        ([REMOVED], False, ""),
        ([REMOVED], True, ""),
        # A confirmed start: a missing container ended by itself.
        ([NEW_MISSING], True, ""),
        ([OLD_MISSING], True, ""),
        # An unclear start: Docker may still be creating it.
        ([NEW_MISSING, REMOVED], False, ""),
        ([OLD_MISSING, REMOVED], False, ""),
        ([NEW_MISSING, NEW_MISSING], False, ""),
        ([OLD_MISSING, OLD_MISSING], False, ""),
        ([NEW_MISSING, FAILS], False, UNCLEAR),
        ([OLD_MISSING, HANGS], False, UNCLEAR),
        ([FAILS, REMOVED], False, ""),
        ([HANGS, NEW_MISSING], False, ""),
        ([FAILS, FAILS], False, UNCLEAR),
        ([HANGS, HANGS], False, UNCLEAR),
        ([LOST, LOST], False, UNCLEAR),
        # A confirmed start gets one try, so that it costs a finished run no time.
        ([FAILS], True, UNCLEAR),
        ([HANGS], True, UNCLEAR),
        ([OSError()], True, "; Docker cleanup could not be started"),
        # Another name or a warning is no proof.
        ([CommandResult(0, b"other")], True, UNCLEAR),
        ([CommandResult(0, b"other"), FAILS], False, UNCLEAR),
        ([CommandResult(0, stderr=b"warning")] * 2, False, UNCLEAR),
        ([OSError(), OSError()], False, "; Docker cleanup could not be started"),
        ([OSError(), REMOVED], False, ""),
    ],
)
def test_what_counts_as_removed(
    pauses: list[float],
    answers: list[CommandResult | OSError],
    started: bool,
    note: str,
) -> None:
    waiting = list(answers)
    limits = []

    def docker(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        assert tuple(argv) == ("docker", "rm", "--force", NAME) and is_cleanup(argv)
        limits.append(timeout)
        answer = waiting.pop(0)
        if isinstance(answer, OSError):
            raise answer
        return answer

    assert _remove_container(docker, NAME, started=started) == note
    assert not waiting and pauses == [CLEANUP_PAUSE] * (len(answers) - 1)
    # decisions.md promises this upper limit.
    assert set(limits) == {CLEANUP_TIMEOUT} and sum(limits) + sum(pauses) <= 12


@pytest.mark.parametrize(
    "name",
    ["", "database", "reproproof-step-", f"{NAME}0", f"{NAME}\n", f"x{NAME}", "0" * 32],
)
def test_only_a_name_of_ours_is_removed(name: str) -> None:
    def docker(
        argv: Sequence[str], *, timeout: float, output_limit: int
    ) -> CommandResult:
        pytest.fail("a command was sent")

    with pytest.raises(ValueError, match="name of a container"):
        _remove_container(docker, name)


def test_a_container_that_appears_late_is_removed(
    source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    late: list[str] = []

    class Late(Daemon):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
            if "--detach" in argv:
                late.append(argv[argv.index("--name") + 1])
                del self.states[late[0]]
                return LOST
            return result

    docker = Late()
    monkeypatch.setattr(
        "reproproof.environment._pause",
        lambda _: docker.states.update({late[0]: "created"}),
    )
    assert repair(source, docker).outcome == "unavailable"
    assert late and docker.left() == [] and len(docker.cleanups) == 2


def test_an_unclear_cleanup_is_in_the_report(source: Path) -> None:
    class Gone(Daemon):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
            return LOST if "--detach" in argv else result

        def clean(self, command: str, name: str) -> CommandResult:
            return LOST

    docker = Gone()
    report = repair(source, docker)
    assert report.outcome == "unavailable"
    assert "Docker cleanup was not confirmed" in report.attempts[-1].logs
    assert "Docker cleanup was not confirmed" in report.result.execution.logs
    assert [limit for _, limit in docker.cleanups] == [CLEANUP_TIMEOUT] * 2


@pytest.mark.parametrize("seconds", [0.0, 30.0])
def test_a_cleanup_after_the_end_never_gives_a_repair(
    source: Path, seconds: float
) -> None:
    now = [0.0]

    class SlowCleanup(Daemon):
        def clean(self, command: str, name: str) -> CommandResult:
            if len(self.installs) == 3:
                now[0] += seconds
            return super().clean(command, name)

        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
            if "pip" in argv and len(self.installs) == 3:
                now[0] = 40.0
            return result

    docker = SlowCleanup("2.1", oracle_results=[CommandResult(0)] * 2)
    report = repair(source, docker, lambda: now[0], oracle=True)
    assert len(docker.installs) == 3 and docker.left() == []
    late = seconds > 0
    assert report.outcome == ("unavailable" if late else "repaired")
    assert report.result.verified is not late


def test_an_interrupt_during_the_cleanup_tries_again(source: Path) -> None:
    class Interrupted(Daemon):
        def clean(self, command: str, name: str) -> CommandResult:
            if len(self.cleanups) == 1:
                raise KeyboardInterrupt
            return super().clean(command, name)

    docker = Interrupted()
    copy = acquire_local(source)
    with (
        pytest.raises(KeyboardInterrupt),
        project_container(docker, IMAGE, TARGET, copy, timeout=5, lifetime=5),
    ):
        pass
    copy.cleanup()
    assert docker.left() == [] and len(docker.cleanups) == 2


@pytest.mark.parametrize(("code", "cleanups"), [(125, 1), (126, 0), (1, 0)])
def test_a_probe_that_docker_itself_ended_is_removed(code: int, cleanups: int) -> None:
    class Probe(Daemon):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
            if argv[1] == "run":
                if code == 125:
                    self.states[argv[argv.index("--name") + 1]] = "created"
                return CommandResult(code, stderr=b"unexpected EOF")
            return result

    docker = Probe()
    with pytest.raises(ProbeUnavailable) as caught:
        probe_target(docker, IMAGE, TARGET)
    assert caught.value.exit_code == code
    assert docker.left() == [] and len(docker.cleanups) == cleanups


def test_an_interrupt_during_an_unclear_start_tries_twice(
    source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    late: list[str] = []

    class Interrupted(Daemon):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            if "--detach" in argv:
                late.append(argv[argv.index("--name") + 1])
                raise KeyboardInterrupt
            return super().__call__(argv, timeout=timeout, output_limit=output_limit)

    docker = Interrupted()
    monkeypatch.setattr(
        "reproproof.environment._pause",
        lambda _: docker.states.update({late[0]: "created"}),
    )
    with pytest.raises(KeyboardInterrupt):
        repair(source, docker)
    assert late and docker.left() == [] and len(docker.cleanups) == 2


def test_a_cancelled_job_does_not_stop_the_real_cleanup_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = []

    def capture(argv: Sequence[str], **options: object) -> CommandResult:
        seen.append(options["cancelled"])
        return REMOVED

    monkeypatch.setattr(jobs, "_capture_process", capture)
    cancelled = Event()
    run = jobs.JobService()._command(cancelled, tail=True)
    run(("docker", "version"), timeout=1, output_limit=1)
    cancelled.set()
    assert _remove_container(run, NAME) == ""
    with pytest.raises(jobs.JobCancelled):
        run(("docker", "version"), timeout=1, output_limit=1)
    assert seen == [cancelled, None]


@pytest.mark.parametrize("answer", [HANGS, LOST])
def test_an_interrupt_during_the_cleanup_of_the_probe_tries_again(
    answer: CommandResult,
) -> None:
    class Interrupted(Daemon):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
            if argv[1] == "run":
                self.states[argv[argv.index("--name") + 1]] = "created"
                return answer
            return result

        def clean(self, command: str, name: str) -> CommandResult:
            if len(self.cleanups) == 1:
                raise KeyboardInterrupt
            return super().clean(command, name)

    docker = Interrupted()
    with pytest.raises(KeyboardInterrupt):
        probe_target(docker, IMAGE, TARGET)
    assert docker.left() == [] and len(docker.cleanups) == 2


def test_a_lost_answer_of_the_cleanup_does_not_change_a_repair(
    source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]

    class LostAnswer(Daemon):
        def __call__(
            self, argv: Sequence[str], *, timeout: float, output_limit: int
        ) -> CommandResult:
            result = super().__call__(argv, timeout=timeout, output_limit=output_limit)
            if "pip" in argv and len(self.installs) == 3:
                now[0] = 50.0
            return result

        def clean(self, command: str, name: str) -> CommandResult:
            result = super().clean(command, name)
            if len(self.installs) < 3:
                return result
            now[0] = max(now[0], 59.0)
            return LOST

    def pause(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr("reproproof.environment._pause", pause)
    docker = LostAnswer("2.1", oracle_results=[CommandResult(0)] * 2)
    report = repair(source, docker, lambda: now[0], oracle=True)
    assert docker.left() == [] and now[0] == 59.0
    assert report.outcome == "repaired" and report.result.verified
    assert "Docker cleanup was not confirmed" in report.attempts[-1].logs
