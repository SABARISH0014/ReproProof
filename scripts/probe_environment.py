"""Probe a locally available pinned Python image without pulling it."""

import argparse
import sys

from reproproof.environment import (
    CommandExecutor,
    ProbeUnavailable,
    probe_target,
    subprocess_executor,
)
from reproproof.targets import resolve_python_target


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
        target, image = resolve_python_target(args.platform, args.image)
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
