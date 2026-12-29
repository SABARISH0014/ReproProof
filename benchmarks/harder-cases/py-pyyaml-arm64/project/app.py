"""Change one value in a YAML document."""

import json
import sys

import yaml


def set_value(text: str, key: str, value: object) -> str:
    document = yaml.safe_load(text)
    document[key] = value
    return yaml.safe_dump(document)


if __name__ == "__main__":
    print(json.dumps(set_value(**json.load(sys.stdin))))
