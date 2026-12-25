"""Render a checked requirements edit and a byte-preserving unified diff."""

import io
from collections.abc import Collection
from dataclasses import dataclass
from difflib import unified_diff

from reproproof.adapters.python import READ_LIMIT
from reproproof.search_structures import SearchNode

DESTINATION = "requirements.txt"


class PatchLineEndingError(ValueError):
    """The manifest cannot be represented by the supported patch format."""


class PatchAllowlistError(ValueError):
    """The supplied patch allowlist is malformed."""


def is_edit_allowlist(value: object) -> bool:
    return isinstance(value, (tuple, frozenset, list)) and all(
        isinstance(path, str) for path in value
    )


@dataclass(frozen=True)
class RecordedPatch:
    updated_text: str
    diff: str


def record_patch(
    root_text: str,
    node: SearchNode,
    *,
    allowed_edits: Collection[str],
    destination: str = DESTINATION,
) -> RecordedPatch:
    if not is_edit_allowlist(allowed_edits):
        raise PatchAllowlistError("Expected an allowlist of file paths")
    if destination != DESTINATION or destination not in allowed_edits:
        raise ValueError("Patch destination is not allowed")
    if len(root_text) > READ_LIMIT or len(root_text.encode("utf-8")) > READ_LIMIT:
        raise ValueError("Root manifest exceeds the manifest size limit")
    crlf_count = root_text.count("\r\n")
    if root_text.count("\r") != crlf_count:
        raise PatchLineEndingError("Lone CR line endings are unsupported")
    if 0 < crlf_count < root_text.count("\n"):
        raise PatchLineEndingError("Mixed LF and CRLF line endings are unsupported")
    updated = root_text
    current = node
    while current.parent is not None:
        # Check each intermediate state against the same root manifest. This
        # preserves original spelling on lines subsequently reverted.
        candidate = current.state.to_candidate(root_text, candidate_id=current.node_id)
        if current is node:
            replacement = candidate.edits[0].replacement
            assert replacement is not None
            updated = replacement
        current = current.parent

    return RecordedPatch(updated, manifest_diff(root_text, updated))


def manifest_diff(before: str, after: str) -> str:
    """Return the patch text that a search records for an edited manifest."""
    lines = unified_diff(
        list(io.StringIO(before)),
        list(io.StringIO(after)),
        fromfile=f"a/{DESTINATION}",
        tofile=f"b/{DESTINATION}",
    )
    return "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in lines
    )
