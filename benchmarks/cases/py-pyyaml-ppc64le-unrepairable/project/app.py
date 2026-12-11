"""Parse a small YAML mapping."""

import json

import yaml


def main() -> None:
    result = yaml.safe_load("answer: 42")
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
