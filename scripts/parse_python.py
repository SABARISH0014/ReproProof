"""Print the offline Python manifest parse report."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from reproproof.adapters.python import ManifestParseError, PythonAdapter


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    args = parser.parse_args(argv)
    adapter = PythonAdapter()
    try:
        manifest = adapter.detect(args.project)
        if manifest is None:
            raise ManifestParseError("No Python manifest found")
        report = adapter.parse(args.project, manifest)
    except ManifestParseError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "graph": report.graph.model_dump(mode="json"),
                "requirements": [asdict(item) for item in report.requirements],
                "unsupported": [asdict(item) for item in report.unsupported],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
