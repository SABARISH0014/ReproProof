"""Classify a local failure log without starting a repair."""

import argparse
import json
import ntpath
import os
import stat
import sys
from dataclasses import asdict
from pathlib import Path, PureWindowsPath
from typing import cast, get_args

from reproproof.classifier import MAX_LOG_BYTES, classify, redact
from reproproof.contracts import Ecosystem


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument(
        "--ecosystem",
        choices=get_args(Ecosystem),
        default="python",
    )
    args = parser.parse_args(argv)
    try:
        isreserved = getattr(ntpath, "isreserved", None)
        reserved = (
            isreserved(args.log.name)
            if isreserved
            else PureWindowsPath(args.log.name).is_reserved()
        )
        if reserved or not stat.S_ISREG(args.log.lstat().st_mode):
            print("Log path must be a regular file", file=sys.stderr)
            return 2
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(args.log, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                print("Log path must be a regular file", file=sys.stderr)
                return 2
            stream.seek(max(0, info.st_size - MAX_LOG_BYTES - 1))
            data = stream.read(MAX_LOG_BYTES + 1)
    except OSError as error:
        print(f"Could not read the log: {error.strerror}", file=sys.stderr)
        return 2
    payload = asdict(classify(data, cast(Ecosystem, args.ecosystem)))
    print(
        json.dumps(
            {
                key: redact(value) if isinstance(value, str) else value
                for key, value in payload.items()
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
