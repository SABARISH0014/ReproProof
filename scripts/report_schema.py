"""Offline validation for the JSON Schema vocabulary used by the report schemas."""

import json
import math
import re
from pathlib import Path
from typing import Any

TYPES = {
    "object": dict,
    "array": list,
    "integer": int,
    "number": (int, float),
    "string": str,
    "boolean": bool,
    "null": type(None),
}
KEYWORDS = frozenset(
    {
        "$defs",
        "$ref",
        "title",
        "description",
        "default",
        "type",
        "const",
        "enum",
        "anyOf",
        "allOf",
        "if",
        "then",
        "else",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "contains",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "pattern",
    }
)


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("Duplicate JSON key")
        data[key] = value
    return data


def load_json(raw: bytes | str) -> Any:
    return json.loads(raw, object_pairs_hook=unique_object)


def _equal(left: Any, right: Any) -> bool:
    return left == right and (isinstance(left, bool) == isinstance(right, bool))


def matches_schema(
    value: Any, rule: dict[str, Any] | bool, root: dict[str, Any]
) -> bool:
    if isinstance(rule, bool):
        return rule
    if rule.keys() - KEYWORDS:
        raise ValueError("Unsupported report schema keyword")
    if "$ref" in rule:
        prefix, name = rule["$ref"].rsplit("/", 1)
        if prefix != "#/$defs" or not matches_schema(value, root["$defs"][name], root):
            return False
    if "type" in rule:
        allowed = TYPES[rule["type"]]
        if type(value) not in (allowed if isinstance(allowed, tuple) else (allowed,)):
            return False
    if "const" in rule and not _equal(value, rule["const"]):
        return False
    if "enum" in rule and not any(_equal(value, item) for item in rule["enum"]):
        return False
    if "anyOf" in rule and not any(
        matches_schema(value, part, root) for part in rule["anyOf"]
    ):
        return False
    if not all(matches_schema(value, part, root) for part in rule.get("allOf", [])):
        return False
    if "if" in rule:
        branch = "then" if matches_schema(value, rule["if"], root) else "else"
        if not matches_schema(value, rule.get(branch, True), root):
            return False
    if isinstance(value, dict):
        if not set(rule.get("required", ())) <= value.keys():
            return False
        properties = rule.get("properties", {})
        return all(
            matches_schema(
                item, properties.get(key, rule.get("additionalProperties", True)), root
            )
            for key, item in value.items()
        )
    if isinstance(value, list):
        return (
            rule.get("minItems", 0) <= len(value) <= rule.get("maxItems", math.inf)
            and all(
                matches_schema(item, rule.get("items", True), root) for item in value
            )
            and (
                "contains" not in rule
                or any(matches_schema(item, rule["contains"], root) for item in value)
            )
        )
    if isinstance(value, str):
        return rule.get("minLength", 0) <= len(value) <= rule.get(
            "maxLength", math.inf
        ) and ("pattern" not in rule or re.search(rule["pattern"], value) is not None)
    if type(value) in (int, float):
        return (type(value) is int or math.isfinite(value)) and rule.get(
            "minimum", -math.inf
        ) <= value <= rule.get("maximum", math.inf)
    return True


def validate_report_schema(raw: bytes | str, path: Path) -> None:
    schema = load_json(path.read_bytes())
    if not matches_schema(load_json(raw), schema, schema):
        raise ValueError("Report does not match its published JSON Schema")
