import json
import platform
import shutil
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Annotated

import typer

from reproproof import __version__
from reproproof.ai_keys import KeyFileError, load_keys
from reproproof.ai_notice import privacy_notice
from reproproof.contracts import JobState
from reproproof.environment import ProbeUnavailable
from reproproof.execution import InstallPolicy
from reproproof.job_output import clean_text
from reproproof.jobs import JobInputError, JobRequest, JobService

EXIT_HELP = (
    "Exit codes: 0 success or compatible, 1 baseline failed or not repaired, "
    "2 input error, 3 unavailable, 4 internal error, 130 cancelled."
)
app = typer.Typer(invoke_without_command=True, no_args_is_help=True, help=EXIT_HELP)


def environment_facts() -> dict[str, str | bool]:
    return {
        "os": platform.system(),
        "architecture": platform.machine(),
        "python_version": platform.python_version(),
        "git": shutil.which("git") is not None,
        "docker": shutil.which("docker") is not None,
        "node": shutil.which("node") is not None,
    }


@app.callback()
def main(
    version: Annotated[bool, typer.Option("--version", is_eager=True)] = False,
) -> None:
    if version:
        typer.echo(__version__)
        raise typer.Exit()


@app.command(
    epilog="Exit codes: 0 ready, 1 check failed, 2 input error, 4 internal error, 130 cancelled."
)
def doctor(
    context: typer.Context,
    target: Annotated[
        list[str] | None,
        typer.Option("--target", help="Pinned Linux platform, repeatable"),
    ] = None,
    image: Annotated[
        str | None,
        typer.Option("--image", help="Digest-pinned image for exactly one --target"),
    ] = None,
    machine: Annotated[
        bool, typer.Option("--json", help="Write the readiness report as JSON")
    ] = False,
) -> None:
    """Check readiness using cached images and the isolated runtime probe."""
    try:
        report = _service(context).doctor(target or [], image)
    except JobInputError as error:
        typer.echo(clean_text(str(error)), err=True)
        raise typer.Exit(2) from error
    except KeyboardInterrupt as error:
        typer.echo("Doctor cancelled.", err=True)
        raise typer.Exit(130) from error
    except Exception as error:
        raise _internal_error() from error
    if machine:
        typer.echo(report.model_dump_json())
    else:
        for check in report.checks:
            label = f"{check.check} {check.target}" if check.target else check.check
            hint = f" Hint: {check.hint}" if check.hint else ""
            typer.echo(f"{check.status} {label}: {check.reason}.{hint}")
        typer.echo("Summary: ready" if report.ready else "Summary: checks failed")
    raise typer.Exit(0 if report.ready else 1)


def _service(context: typer.Context) -> JobService:
    return context.obj if isinstance(context.obj, JobService) else JobService()


def _internal_error() -> typer.Exit:
    typer.echo("Internal error.", err=True)
    return typer.Exit(4)


@app.command(epilog=EXIT_HELP)
def detect(
    context: typer.Context,
    output: Annotated[Path, typer.Option("--output", dir_okay=False)],
    target: Annotated[
        str | None, typer.Option("--target", help="Linux platform, e.g. linux/arm64")
    ] = None,
    image: Annotated[
        str | None, typer.Option("--image", help="Override the digest-pinned image")
    ] = None,
    machine: Annotated[
        bool, typer.Option("--json", help="Write the target profile JSON to stdout")
    ] = False,
) -> None:
    """Write a target environment profile. With no target, write legacy host facts."""
    try:
        if target is None and image is None:
            with output.open("x", encoding="utf-8") as stream:
                json.dump(environment_facts(), stream, indent=2)
                stream.write("\n")
            return
        if target is None:
            raise JobInputError("--image requires --target")
        profile = _service(context).detect(target, output, image)
    except ProbeUnavailable as error:
        typer.echo(clean_text(f"Execution environment unavailable. {error}"), err=True)
        raise typer.Exit(3) from error
    except (OSError, JobInputError) as error:
        typer.echo(clean_text(str(error)), err=True)
        raise typer.Exit(2) from error
    except KeyboardInterrupt as error:
        typer.echo("Detection cancelled.", err=True)
        raise typer.Exit(130) from error
    except Exception as error:
        raise _internal_error() from error
    if machine:
        typer.echo(profile.model_dump_json())
    typer.echo(clean_text(f"Probed image {profile.image}"), err=True)


Project = Annotated[
    Path | None, typer.Option("--project", help="Local Python project directory")
]
Case = Annotated[
    Path | None,
    typer.Option("--case", help="In-repo Python case.json for benchmark runs"),
]
Target = Annotated[
    str | None, typer.Option("--target", help="Linux platform, for example linux/arm64")
]
Image = Annotated[
    str | None, typer.Option("--image", help="Override the digest-pinned image")
]
Profile = Annotated[
    Path | None, typer.Option("--profile", help="Fresh environment profile from detect")
]
Output = Annotated[
    Path,
    typer.Option("--output-dir", help="New directory for the report and any package"),
]
Policy = Annotated[InstallPolicy, typer.Option("--install-policy")]
StepTimeout = Annotated[
    int | None, typer.Option("--step-timeout", help="Per-command budget in seconds")
]
TotalTimeout = Annotated[
    int, typer.Option("--total-timeout", help="Job wall-clock budget in seconds")
]
Machine = Annotated[
    bool, typer.Option("--json", help="Emit only the JSON report on stdout")
]


def _at_terminal() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


def _accept(notice: str) -> bool:
    """Show the notice and ask. Only a person at a terminal can say yes.

    `typer.confirm` writes a space to stdout, where only the report may be.
    """
    typer.echo(notice, err=True)
    if not _at_terminal():
        typer.echo("Nobody can answer here, because this is no terminal.", err=True)
        return False
    typer.echo("Send this data? [y/N]: ", nl=False, err=True)
    return sys.stdin.readline().strip().lower() in ("y", "yes")


def _run_job(
    context: typer.Context,
    request: JobRequest,
    machine: bool,
    accept: Callable[[], bool] = lambda: True,
) -> None:
    service = _service(context)
    try:
        job_id = service.submit(request)
        typer.echo(clean_text(f"Image {service.image(job_id)}"), err=True)
        if not accept():
            service.cancel(job_id)
            typer.echo("Stopped. Nothing was run or sent.", err=True)
            raise typer.Exit(130)
        report = service.run(job_id)
    except JobInputError as error:
        typer.echo(clean_text(str(error)), err=True)
        raise typer.Exit(2) from error
    except KeyboardInterrupt as error:
        raise typer.Exit(130) from error
    except typer.Exit:
        raise
    except Exception as error:
        raise _internal_error() from error
    if machine:
        typer.echo(report.model_dump_json())
    typer.echo(clean_text(f"{report.outcome}. {report.reason}"), err=True)
    if report.fallback is not None:
        reasons = ", ".join(report.fallback.reasons)
        typer.echo(
            f"Single-pass method used instead of the search: {reasons}.", err=True
        )
    if report.ai is not None:
        chosen = ", ".join(
            dict.fromkeys(f"{item.provider} {item.model}" for item in report.ai.chosen)
        )
        typer.echo(
            clean_text(
                f"AI: suggestion by {chosen or 'nobody'}, {report.ai.requests} requests, "
                f"{report.ai.tokens} tokens, "
                f"{'switched' if report.ai.switched else 'no switch'}."
            ),
            err=True,
        )
    typer.echo(
        "Wrote repaired-source.zip and report."
        if report.archive_sha256
        else "Wrote report only. No repaired-source ZIP was produced.",
        err=True,
    )
    raise typer.Exit(
        {
            JobState.SUCCESS: 0,
            JobState.FAILURE: 1,
            JobState.UNAVAILABLE: 3,
            JobState.CANCELLED: 130,
        }[report.state]
    )


@app.command(epilog=EXIT_HELP)
def analyse(
    context: typer.Context,
    output: Output,
    project: Project = None,
    case: Case = None,
    target: Target = None,
    image: Image = None,
    profile: Profile = None,
    install_policy: Policy = "wheel-only",
    step_timeout: StepTimeout = None,
    total_timeout: TotalTimeout = 600,
    machine: Machine = False,
) -> None:
    """Run and classify the baseline locally without searching for candidates."""
    _run_job(
        context,
        JobRequest(
            output=output,
            project=project,
            case=case,
            target=target,
            image=image,
            profile=profile,
            mode="analyse",
            install_policy=install_policy,
            step_timeout=step_timeout,
            total_timeout=total_timeout,
        ),
        machine,
    )


@app.command(epilog=EXIT_HELP)
def repair(
    context: typer.Context,
    output: Output,
    project: Project = None,
    case: Case = None,
    target: Target = None,
    image: Image = None,
    profile: Profile = None,
    install_policy: Policy = "wheel-only",
    step_timeout: StepTimeout = None,
    total_timeout: TotalTimeout = 600,
    allow: Annotated[
        list[str] | None, typer.Option("--allow", help="Allowed edit path; repeatable")
    ] = None,
    strategy: Annotated[
        str, typer.Option("--strategy", help="rule, or ai with --key-file")
    ] = "rule",
    key_file: Annotated[
        Path | None,
        typer.Option("--key-file", help="File with your AI keys, outside any project"),
    ] = None,
    machine: Machine = False,
) -> None:
    """Repair a local Python project and publish a verified result."""
    accept: Callable[[], bool] = lambda: True
    if key_file is not None or strategy == "ai":
        try:
            if strategy != "ai":
                raise JobInputError("--key-file is only for --strategy ai")
            if key_file is None:
                raise JobInputError("--strategy ai needs --key-file")
            keys = load_keys(key_file, project=project)
            service = _service(context)
            service.use_keys(keys)
        except (JobInputError, KeyFileError) as error:
            typer.echo(str(error), err=True)
            raise typer.Exit(2) from None
        context.obj = service
        accept = partial(_accept, privacy_notice(keys.providers))

    _run_job(
        context,
        JobRequest(
            output=output,
            project=project,
            case=case,
            target=target,
            image=image,
            profile=profile,
            allowed_edits=tuple(allow or ()),
            strategy=strategy,
            install_policy=install_policy,
            step_timeout=step_timeout,
            total_timeout=total_timeout,
        ),
        machine,
        accept,
    )
