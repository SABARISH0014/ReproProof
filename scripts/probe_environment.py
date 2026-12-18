"""Probe a locally available pinned Python image without pulling it."""

import argparse
import json
import re
import sys
from pathlib import Path

from reproproof.contracts import TargetSpec
from reproproof.environment import (
    CommandExecutor,
    ProbeUnavailable,
    probe_target,
    subprocess_executor,
)

ROOT = Path(__file__).resolve().parents[1]
TOOLCHAIN = ROOT / "docker/toolchains/python/Dockerfile"
EVIDENCE = ROOT / "docs/evidence"


def _toolchain() -> tuple[str, str]:
    match = re.search(
        r"^ARG BASE_IMAGE=(python):(\d+\.\d+)\.\d+-slim$",
        TOOLCHAIN.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if match is None:
        raise ValueError(
            "Could not read the Python base image from the toolchain Dockerfile"
        )
    return match[1], f"python {match[2]}"


def _default_image(repository: str, architecture: str) -> str:
    if architecture in {"arm64", "amd64"}:
        path = EVIDENCE / f"s4_python_{architecture}.json"
        digest = json.loads(path.read_bytes())["base_digest"]
        return f"{repository}@{digest}"
    if architecture == "ppc64le":
        path = EVIDENCE / "s5b_verify_py-orjson-ppc64le-compatible.json"
        runner = json.loads(path.read_bytes())["runner_image"]
        return f"{repository}@{runner.split('@', 1)[1]}"
    raise ValueError("No recorded Python pin for this platform; provide --image")


def main(
    argv: list[str] | None = None,
    *,
    executor: CommandExecutor = subprocess_executor,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--image", help="Digest-pinned image (defaults to the recorded platform pin)"
    )
    parser.add_argument(
        "--platform", required=True, help="Canonical Linux platform, e.g. linux/arm64"
    )
    args = parser.parse_args(argv)
    try:
        repository, runtime = _toolchain()
        os_name, _, cpu = args.platform.partition("/")
        target = TargetSpec(os=os_name, cpu=cpu, runtime=runtime, abi="any")
        image = args.image or _default_image(repository, cpu)
        profile = probe_target(executor, image, target)
    except ProbeUnavailable as error:
        print(error.profile.model_dump_json(indent=2))
        print(f"Unavailable: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, IndexError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(profile.model_dump_json(indent=2))
    if not target.accepts(profile.observed) or any(
        item.verdict != "supports" for item in profile.provenance
    ):
        print("Probe did not confirm the requested target", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
