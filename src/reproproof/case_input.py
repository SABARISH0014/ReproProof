"""Read only explicitly selected, in-repository benchmark metadata and oracle files."""

import hashlib
import os
import re
from collections.abc import Callable
from pathlib import Path

from reproproof.cases import CaseSpec
from reproproof.contracts import TargetSpec
from reproproof.repair import SuppliedValidation
from reproproof.source_tree import is_link, read_regular_file

# The part of the version that a target names.
RUNTIMES = {
    "python": re.compile(r"(?:python )?(3\.\d{1,3})(?:\.\d+)?"),
    "node": re.compile(r"(?:node )?(\d{1,3})(?:\.\d+){0,2}"),
}


class CaseInputError(ValueError):
    pass


def case_settings(
    path: Path,
    case_root: Path,
    *,
    read: Callable[[Path, int], bytes] = read_regular_file,
    linked: Callable[[os.stat_result], bool] = is_link,
    absolute: Callable[[Path], str] = os.path.abspath,
) -> tuple[Path, TargetSpec, str, tuple[str, ...], SuppliedValidation]:
    root = case_root.resolve()
    if str(path).replace("\\", "/").startswith("//"):
        raise CaseInputError(
            "Case input must be a local benchmarks/cases/<id>/case.json path"
        )
    path = Path(absolute(path))
    if (
        path.name != "case.json"
        or path.parent.parent != root
        or linked(path.parent.lstat())
        or linked(path.lstat())
        or path.resolve() != path
    ):
        raise CaseInputError("Case input must be benchmarks/cases/<id>/case.json")
    spec = CaseSpec.model_validate_json(read(path, 64 * 1024))
    pattern = RUNTIMES.get(spec.ecosystem)
    runtime = pattern.fullmatch(spec.target.runtime) if pattern else None
    if spec.id != path.parent.name or runtime is None:
        raise CaseInputError(
            "Case input must describe the selected Python case or npm case"
        )
    if spec.target.label != f"{spec.target.os}/{spec.target.cpu}":
        raise CaseInputError("The case platform label does not match its target")
    if spec.target.image is None or spec.pins.runner_image_digest is None:
        raise CaseInputError("The case has no digest-pinned runner image")
    reference, _, existing = spec.target.image.partition("@")
    digest = spec.pins.runner_image_digest
    if existing and existing != digest:
        raise CaseInputError("The case runner image digests disagree")
    repository, colon, suffix = reference.rpartition(":")
    if colon and "/" not in suffix:
        reference = repository
    files = []
    available = 1024 * 1024
    for name in spec.oracle.files:
        data = read(path.parent / name, available)
        if hashlib.sha256(data).hexdigest() != spec.pins.oracle_sha256[name]:
            raise CaseInputError(
                "A declared oracle file does not match its pinned digest"
            )
        available -= len(data)
        files.append((name, data))
    target = TargetSpec(
        os=spec.target.os,
        cpu=spec.target.cpu,
        runtime=f"{spec.ecosystem} {runtime[1]}",
        abi="any",
    )
    validation = SuppliedValidation(
        (tuple(spec.oracle.command),), spec.oracle.expected_exit_status, tuple(files)
    )
    return (
        path.parent / "project",
        target,
        f"{reference}@{digest}",
        tuple(spec.allowed_edits),
        validation,
    )
