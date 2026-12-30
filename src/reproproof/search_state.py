"""Immutable edits and the bridge to the v1 Python requirements candidate."""

import hashlib
import io
import json
import re
import unicodedata
from dataclasses import dataclass, field, replace
from itertools import islice
from typing import Any, Literal, Self

from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from reproproof.adapters.python import (
    REQUIREMENT_LIMIT,
    ROW_LIMIT,
    parse_requirement,
    requirement_rows,
)
from reproproof.classifier import redact
from reproproof.contracts import ManifestEdit, RepairCandidate

StateKey = tuple[tuple[str, str], ...]
# The origin of every edit that an AI model suggested.
AI_RULE = "ai.suggested-pin"
# The origin of an edit that the rules and an AI model both proposed.
BOTH_RULE = "hybrid.rule-and-ai"
RULE_ID = re.compile(r"[a-z][a-z0-9._-]{0,63}")


def _safe_constraint(text: str) -> None:
    if any(
        char == "\\" or char.isspace() or unicodedata.category(char).startswith("C")
        for char in text
    ):
        raise ValueError("Unsafe characters in constraint destination")


def _unique_rules(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    rules: dict[str, Any] = {}
    for key, value in pairs:
        if key in rules:
            raise ValueError("Duplicate rule provenance key")
        rules[key] = value
    return rules


def normalize_constraint(text: str) -> str:
    return str(SpecifierSet("" if text.strip() == "*" else text))


def validate_rule_id(value: str) -> None:
    if not RULE_ID.fullmatch(value) or redact(value) != value:
        raise ValueError("Expected a rule ID of at most 64 characters")


@dataclass(frozen=True)
class ConstraintEdit:
    package: str
    from_constraint: str
    to_constraint: str
    source_rule: str

    def __post_init__(self) -> None:
        if any(
            len(text) > REQUIREMENT_LIMIT
            for text in (self.package, self.from_constraint, self.to_constraint)
        ):
            raise ValueError("Constraint edit exceeds the requirement size limit")
        _safe_constraint(self.to_constraint)
        validate_rule_id(self.source_rule)
        object.__setattr__(
            self, "package", canonicalize_name(self.package.strip(), validate=True)
        )
        for name in ("from_constraint", "to_constraint"):
            object.__setattr__(self, name, normalize_constraint(getattr(self, name)))
        if self.from_constraint == self.to_constraint:
            raise ValueError("A constraint edit requires a change")


def _editable_line(line: str) -> tuple[str, str]:
    # Extras, markers and comments are outside this lossless bridge's edit subset.
    dependency = parse_requirement(line.strip(), "runtime")
    if dependency is None or any(char in line for char in "#;["):
        raise ValueError("Expected a plain requirement line")
    return dependency.name, normalize_constraint(dependency.constraint)


def can_edit_requirement(line: str) -> bool:
    try:
        _editable_line(line)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class SearchState:
    """Net edits relative to one immutable baseline, scoped to a single search."""

    edits: tuple[ConstraintEdit, ...] = field(compare=False)
    key: StateKey = field(init=False)

    def __post_init__(self) -> None:
        bounded = tuple(islice(self.edits, ROW_LIMIT + 1))
        if len(bounded) > ROW_LIMIT:
            raise ValueError("State exceeds the requirement row limit")
        edits = tuple(sorted(bounded, key=lambda edit: edit.package))
        if len({edit.package for edit in edits}) != len(edits):
            raise ValueError("A state can edit each package at most once")
        object.__setattr__(self, "edits", edits)
        object.__setattr__(
            self, "key", tuple((edit.package, edit.to_constraint) for edit in edits)
        )

    @property
    def strategy(self) -> Literal["rule", "agentic", "hybrid"]:
        """Follow the origin of the edits, so that no caller can give a wrong name."""
        origins = {edit.source_rule for edit in self.edits}
        if not origins & {AI_RULE, BOTH_RULE}:
            return "rule"
        return "agentic" if origins == {AI_RULE} else "hybrid"

    def to_candidate(self, baseline: str, *, candidate_id: str) -> RepairCandidate:
        candidate = self._encode(baseline, candidate_id=candidate_id)
        if self.from_candidate(candidate, baseline).edits != self.edits:
            raise ValueError("Candidate failed to round-trip typed edits")
        return candidate

    def _encode(self, baseline: str, *, candidate_id: str) -> RepairCandidate:
        if not self.edits:
            raise ValueError("An empty state has no candidate")
        pending = {edit.package: edit for edit in self.edits}
        lines = list(io.StringIO(baseline))
        changed: set[str] = set()
        expected_rows = []
        for source, text, kind in requirement_rows(baseline):
            dependency = parse_requirement(text, kind) if text is not None else None
            if dependency is None or dependency.name not in pending:
                expected_rows.append((source, text, kind))
                continue
            assert source.line_number is not None
            index = source.line_number - 1
            line = lines[index]
            if source.text != line.rstrip("\r\n"):
                raise ValueError("Expected a plain requirement line")
            package, constraint = _editable_line(line)
            edit = pending[package]
            if package in changed or constraint != edit.from_constraint:
                raise ValueError("Constraint edit does not identify one baseline line")
            _safe_constraint(edit.to_constraint)
            ending = line[len(line.rstrip("\r\n")) :]
            replacement = package + edit.to_constraint
            lines[index] = replacement + ending
            expected_rows.append((replace(source, text=replacement), replacement, kind))
            changed.add(package)
        if changed != pending.keys():
            raise ValueError("Constraint edit does not identify one baseline line")
        output = "".join(lines)
        if list(requirement_rows(output)) != expected_rows:
            raise ValueError("Candidate changed the parsed manifest rows")
        return RepairCandidate(
            candidate_id=candidate_id,
            strategy=self.strategy,
            rationale=json.dumps(
                {edit.package: edit.source_rule for edit in self.edits}, sort_keys=True
            ),
            edits=(
                ManifestEdit(
                    path="requirements.txt",
                    op="replace",
                    before_sha256=hashlib.sha256(baseline.encode()).hexdigest(),
                    replacement=output,
                ),
            ),
        )

    @classmethod
    def from_candidate(cls, candidate: RepairCandidate, baseline: str) -> Self:
        """Decode candidates emitted by this bridge and verify the baseline and edit."""
        if len(candidate.edits) != 1:
            raise ValueError("Expected one rule-based manifest replacement")
        payload = candidate.edits[0]
        if (
            payload.path != "requirements.txt"
            or payload.op != "replace"
            or payload.before_sha256 != hashlib.sha256(baseline.encode()).hexdigest()
            or payload.replacement is None
        ):
            raise ValueError("Candidate does not match the baseline manifest")
        rules = json.loads(candidate.rationale, object_pairs_hook=_unique_rules)
        if not isinstance(rules, dict) or not all(
            isinstance(value, str) for value in rules.values()
        ):
            raise ValueError("Expected rule provenance by package")
        before_lines = list(io.StringIO(baseline))
        after_lines = list(io.StringIO(payload.replacement))
        if len(before_lines) != len(after_lines):
            raise ValueError("Candidate must preserve the manifest line count")
        edits = []
        for before, after in zip(before_lines, after_lines, strict=True):
            if before == after:
                continue
            package, old = _editable_line(before)
            new_package, new = _editable_line(after)
            if package != new_package or package not in rules:
                raise ValueError("Expected a constraint-only edit with rule provenance")
            edits.append(ConstraintEdit(package, old, new, rules[package]))
        state = cls(tuple(edits))
        if candidate.strategy != state.strategy:
            raise ValueError("Expected one rule-based manifest replacement")
        expected = state._encode(baseline, candidate_id=candidate.candidate_id)
        if expected.edits != candidate.edits or json.loads(expected.rationale) != rules:
            raise ValueError("Candidate does not match the baseline and typed edits")
        return state
