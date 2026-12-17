# ReproProof contracts v1

`JobSpec` binds the ecosystem, requested `TargetSpec`, source tree and input
checksums, budget, requested execution mode, and edit allowlist. Job IDs
start with an ASCII letter or digit and have at most 64 characters. The
remaining characters may also include periods, underscores, and hyphens.
Target OS, CPU, runtime, and ABI are all required. OS, CPU, and ABI allow
64 characters. Runtime allows 128. All four accept ASCII letters, digits,
spaces, and `._-()[]+`. CPU and runtime also accept `/`, `:`, and `,`.
Each requested target field accepts the exact lowercase wildcard `any`. Each
observed field accepts `unknown` for an unmeasured value. An unknown observation satisfies
only a wildcard request. Requested execution is `native`, `emulated`, or
`any`. An environment profile adds the observed target, execution mode,
and provenance.

The schema allows integer budgets from 1 to 86,400 seconds, 1 to 262,144 MB,
0 to 1,000 provider calls, and 0 to 10,000,000 tokens. Configuration will
enforce per-job quotas. Allowlist entries are project-relative paths with
forward slashes.
They exclude traversal, control and non-ASCII characters, Windows device
names, segments ending in a dot or space, and case-insensitive duplicates.

`DependencyGraph` records constraints, optional resolved versions, dependency
kinds, and edges. `RepairCandidate` records the strategy and checksum-bound
manifest or lockfile edits. Replace and create require replacement text.
Create requires a null baseline checksum. Delete requires a baseline
checksum and omits replacement text. Evidence references record a subject,
target, and verdict.

`ExecutionResult` reports the terminal state, checksums, requested and actual
execution modes, logs, diff, tests, and artifact digests. Success requires exit
zero, nonblank logs, all reported tests passing, a matching observed target,
and known execution that honors the request. Failure requires a nonzero exit
code or a failure class. Cancelled results allow a null or nonzero exit code
and require a null failure class. Unavailable results have a null exit code
and failure class. Failure classes are open strings. `RepairResult` binds
execution to the originating job and matches its ID, checksums, and requested
target and execution mode. A verified repair requires successful execution,
candidate paths that exactly match the case-sensitive job allowlist, passing
validation with at least one check, and at least one `supports` evidence item.
That item's target must accept the observed execution target, and the job's
requested target must accept the item's target. Supporting evidence must
specify at least one target field other than `any`.

Any `contradicts` item whose target accepts the observed execution target
blocks verification, even when another item supports the repair. An
all-`any` contradiction applies to every target. A contradiction about a
different concrete target and an `inconclusive` item both allow verification
when the other requirements are met.

All strings and lists are bounded. Logs, diffs, and replacements have a
maximum length of 1,048,576 characters. Other free-form strings allow up to
4,096 characters unless their field has a tighter limit. Allowlists, edits,
provenance, and repair evidence allow up to 256 entries. Dependency and edge
lists allow up to 4,096.
Tests, validation issues, and artifact digests allow up to 1,024.

| State | Legal next states |
| --- | --- |
| queued | running, failure, unavailable, cancelled |
| running | success, failure, unavailable, cancelled |
| success, failure, unavailable, cancelled | terminal |

Adapters detect and parse manifests, probe runtime and ABI, collect registry
evidence, and provide install, build, and test commands as argument lists.
Runtime probing and command planning receive the project path and target.
Every `CommandPlan` has at least one install command. Its `test_status` is
`declared` when it contains one or more test commands, or `none_detected`
when its test list is empty. This lets validation report a missing test
oracle. A plan alone provides no validation check. Verified repairs still
require passing validation with at least one check.
Adapters apply allowed edits to copies. Create requires a missing file, and
replace and delete require a file that matches the baseline checksum.
Runner backends verify the observed target and authenticate dispatch through
their transport. The job envelope consists of the typed `JobSpec` and
dispatch metadata. Credential patterns match case-insensitively. A match in
the envelope rejects the job with `CredentialRejected`. JobSpec construction
surfaces this as a model validation error, and the dispatch validator raises
the distinct error directly.
The input blob is an immutable, checksummed archive. Envelope scanning covers
only the job and metadata. M18 will cover archive content.
Status includes a progress event count and UTC update time. Both values
stay the same or increase across polls and the cancellation response. The
terminal state stays stable through collection. Backends provide artifact
bytes for digest verification and remove status when a job is cleaned up.

The offline [conformance kit](../src/reproproof/conformance.py) accepts a
disposable baseline and runner event and dispatch hooks. The adapter report
records a reason if Windows denies symlink creation privilege. The other
edit probes still run. Its reference
adapters parse golden baseline manifests. Runtime, registry, execution,
and transport checks use test doubles. Live install, build, and test
verification belongs to the product adapters and runners.

The v1 freeze covers schema bytes, valid and invalid examples, and the
transition table. A deliberate contract change requires a decision entry
and refreshed contract files. Regenerate schemas and transitions from the
repository root with the locked environment.

```powershell
python -c "import json; from pathlib import Path; from reproproof.contracts import CONTRACTS, TRANSITIONS, contract_schema_bytes; from reproproof.interfaces import CommandPlan; root=Path('docs/contracts/v1'); [root.joinpath(model.__name__ + '.schema.json').write_bytes(contract_schema_bytes(model)) for model in (*CONTRACTS, CommandPlan)]; root.joinpath('transitions.json').write_bytes((json.dumps(TRANSITIONS, indent=2, sort_keys=True) + '\n').encode())"
```

The contract tests compare regenerated bytes, accept each valid example,
and match each invalid example against its recorded diagnostic.
