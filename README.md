# A Middleware for Cross-Architecture Interoperability for Software Implementation

ReproProof is the working name and the repository name. The project is a
Python 3.12 middleware and CLI that will detect dependency incompatibilities
for a target OS, CPU and runtime, repair supported manifests, and validate the
result. It requires Python 3.12 or newer. The sections below say which parts
exist today.

## Status

**Days 0 to 31 are complete, and the latest version tag is v0.2.0.** The CLI provides
`detect`, `analyse`, `repair`, and `doctor`. Python repair uses wheels only and has the
strategies `rule`, `ai` and `hybrid`. The AI part uses three providers and switches
between them. G1, G2, G3 and G4 passed, G4 with limits:
[G1](docs/gates/g1.md), [G2](docs/gates/g2.md), [G3](docs/gates/g3.md),
[pilot for G4](docs/reports/comparison-pilot.md).

**Day 0 (G0 preparation) is complete.** Details and evidence links are in
[docs/g0-signoff.md](docs/g0-signoff.md).

| Spike | Status | Summary |
| --- | --- | --- |
| S1 | passed | Live AI tool-call loops with Gemini and Groq |
| S2 | passed | Python on native arm64 and five emulated Linux CPUs |
| S3 | passed | Checksum-verified dispatch fixture on Linux, Windows and macOS runners |
| S4 | passed | Toolchain fixtures in 12 of 12 cells; Rust amd64 verified on a native runner |
| S5 | passed | Independent verification of all 16 golden cases, including two native arm64 Python repairs. |
| S6 | passed | Laptop hosting through a quick tunnel, including an authenticated test |
| S7 | partly | Timings and a projection exist. Limits: no matched native/emulated pair, and the AI latency comes from synthetic tool loops |
| S8 | passed | Clean-clone scaffold check |

**Day 2: the v1 contracts and the conformance kit are frozen.** See
[docs/contracts.md](docs/contracts.md).

**Day 3: local source acquisition and the Python adapter support offline parsing and bounded edits.**

**Day 4: the Python adapter can use an injected Linux container probe for pinned images already available locally.**

**Day 5: the offline failure classifier labels Python and pip diagnostics for later repair search.**

**Day 6: `scripts/repair_python.py` tries bounded Python pin repairs against a locally cached Linux image.**

**Day 7: the CLI can detect a Linux target, analyse a local Python project, and package a verified repair.**

**Day 8: doctor checks local runner readiness, and the G1 tools record and check CLI acceptance evidence.** See [the G1 gate](docs/gates/g1.md).

**Day 18, part 1: `repair` uses the bounded rule search.** An older single-pass
method covers a few lines that the search cannot edit. See [the G2 gate](docs/gates/g2.md).

**Day 32: `repair` also accepts npm projects.** If npm refuses a direct dependency for the
target, a bounded search looks for another version and updates the lockfile.

**Not built yet:**
- Repair for Cargo, Go, Maven and C++, AI repair for npm, and the product runners for Windows and macOS.
- The HTTPS API. `scripts/probe_hosting.py` is a Day 0 probe only.
- The website.

## Repository layout

| Path | Contents |
| --- | --- |
| [src/reproproof/](src/reproproof/) | CLI (`cli.py`), golden case metadata (`cases.py`), v1 contracts (`contracts.py`), adapter and runner interfaces (`interfaces.py`), conformance kit (`conformance.py`), shared credential patterns (`credential_patterns.py`) |
| [benchmarks/cases/](benchmarks/cases/) | 17 golden cases across six ecosystems (Python, npm, Cargo, Go, Maven, C++ with Conan) and two CPU architectures (linux/arm64, linux/ppc64le). See [benchmarks/README.md](benchmarks/README.md). |
| [scripts/](scripts/) | Bootstrap, offline checks, the case verifier, gap finders and Day 0 probes |
| [docs/evidence/](docs/evidence/) | Day 0 evidence files |
| [docs/contracts/](docs/contracts/) | v1 JSON Schemas, valid and invalid examples, and `transitions.json` |
| [tests/](tests/) | Offline test suite |
| [.github/workflows/](.github/workflows/) | CI and the dispatch probe workflow |

## Install

Run from the repository root.

```sh
python scripts/bootstrap.py
```

Activate the environment on Linux or macOS with `source .venv/bin/activate`, or on Windows PowerShell with `& .\.venv\Scripts\Activate.ps1`.

Use `python scripts/bootstrap.py --locked` to install the CI dependency lock
with hash verification and install the editable project without dependency
resolution or build isolation.

If a virtual environment is already active, install directly with `python -m pip install -e ".[dev]"`.

### Regenerate the CI dependency lock

From the repository root, run this in Bash with Python 3.12 and uv 0.13.14. The command uses any existing lock as the starting point for version selection.

```bash
export UV_CUSTOM_COMPILE_COMMAND=$(cat <<'COMMAND'
printf '%s\n' hatchling editables | uv pip compile pyproject.toml - --extra dev --universal --python-version 3.12 --generate-hashes --no-annotate --quiet -o "${LOCK_OUTPUT:-requirements-ci.txt}"
COMMAND
)
bash -e -o pipefail -c "$UV_CUSTOM_COMPILE_COMMAND"
```

## Test

```sh
python -m ruff check .
python -m mypy src tests scripts fixtures
python -m pytest
```

CI runs these checks and the offline evidence checks below.

| Check | What it proves |
| --- | --- |
| `python -m ruff check .` | Lint rules pass. |
| `python -m mypy src tests scripts fixtures` | Static types check. |
| `python -m pytest` | The offline test suite passes, including the contract and conformance kit tests. Sockets are disabled. |
| `python scripts/check_golden_cases.py` | Golden case pins, isolation and coverage are consistent, without running oracles or Docker. |
| `python scripts/check_g0_signoff.py` | The G0 sign-off page is consistent with its evidence files and contains no credentials or private identifiers. |
| `python scripts/check_g1_signoff.py --allow-missing` | Present evidence must pass offline validation, including completeness checks. An absent evidence directory is reported as pending. |
| `python scripts/verify_clean_clone.py` | A disposable Git clone (default: `main` from origin) bootstraps with `--locked` and passes ruff, mypy, the golden case check and pytest. It writes a JSON report. |

## Run

```sh
reproproof --version
reproproof doctor
reproproof detect --output env.json
```

## Day 0 AI probe

Install the dev extras and set the variables in [.env.example](.env.example) through your environment or an ignored `.env` in the repository root. Replace the model placeholders with tool-capable IDs available on your free Gemini project and free Groq organization. Use credentials from those free accounts.

```sh
python scripts/probe_ai.py
python scripts/probe_ai.py --inject-failure
```

The live probe writes one JSON report per provider to `docs/evidence/` and exits with status 1 unless both loops succeed. The offline command writes separate simulated 429 and timeout reports for Gemini.

Gemini quotas apply to a project and vary by model. Record the active requests per minute, input tokens per minute, and requests per day for your selected model from [Gemini rate limits](https://aistudio.google.com/docs/rate-limits).

Groq quotas apply to an organization. Check the exact model limits in the Groq account console. The probe records rate-limit headers when available. Groq's request-limit header reports requests per day, and its token-limit header reports tokens per minute. [Groq rate limits](https://console.groq.com/docs/rate-limits)

## Local Python CLI

```powershell
reproproof doctor --target linux/arm64
reproproof detect --target linux/arm64 --output environment.json
reproproof analyse --project .\project --profile environment.json --output-dir analysis --json
reproproof repair --project .\project --profile environment.json --output-dir repair --json
```

Use a cached pinned image. The CLI resolves pins for Linux arm64, amd64, and
ppc64le and accepts a digest-pinned `--image` override. A saved profile is
valid for up to 24 hours. Its checksum and target are checked before a
fresh probe. Use
`--target` for a run without a saved profile. For the in-repo benchmarks,
`--case benchmarks/cases/<id>/case.json` supplies the project, image,
target and edit allowlist. Repair also runs the case's declared oracle.

The output directory must be new, outside the project, with existing
parents free of symlinks and junctions. A verified repair writes a ZIP, dependency diff, run instructions,
JSON and HTML reports, logs, and checksums. Other terminal outcomes write
the JSON report and logs with their checksum manifest. `--json` keeps stdout
reserved for the JSON report and sends human-readable status to stderr.

Doctor uses the cached pins for all three supported platforms by default.
Supply repeatable `--target` options to check fewer platforms. Doctor checks
Docker, the isolated runtime probe, and a writable temporary directory with
at least 512 MiB free. It checks no package index and pulls no images. Use
`doctor --json` for a machine-readable readiness report.
With exactly one `--target`, `--image repository@sha256:DIGEST` selects a
different cached image, including for Linux riscv64 and s390x.

| Exit | Meaning |
| --- | --- |
| 0 | Ready, successful analysis, verified repair, or compatible baseline |
| 1 | Failed doctor check, failed baseline, or project not repaired |
| 2 | Invalid input |
| 3 | Execution or publication unavailable |
| 4 | Internal error |
| 130 | Cancelled |

Wheel-only installation and rule-based search are the defaults.

A repair is checked fully only by a supplied oracle, which must pass in two clean
runs. Without one the repair is published as limited validation, and the exit code
is still 0. The command then says "limited repair, not verified", and the reports
and `RUN.txt` say so too. In `report.json`, `verified` is true only for a full check, and
`repair_validation` is `full` or `limited`. This is report format v2. Format v1, used
until 30 December 2026, set `verified` for both, so never compare the two.
`repair_method` tells whether the search or the single-pass method made the repair.

`--strategy ai` and `--strategy hybrid` need `--key-file` and ask for your consent
before every run. `hybrid` tries the rules first and asks the AI only if they need
help. Its report names who proposed each change.

## Golden cases and known fixes

- Known fixes and negative-control patches are kept outside the repository.
  Only the independent verifier reads them, from a directory passed with
  `--fixes-dir` or `REPROPROOF_GOLDEN_FIXES`.
- The repository tracks only the SHA-256 hashes of those patches, in
  [benchmarks/fixes-manifest.json](benchmarks/fixes-manifest.json).
- Repair agents and candidate generation receive a copy of the selected
  case's `project/` and its failure output. The `--case` benchmark runner
  reads in-repo case metadata and hash-checked oracle files for validation.
  Candidate search receives no oracle data.

## Contracts

The v1 contracts are frozen. Adapters and runners must pass the conformance
kit in [src/reproproof/conformance.py](src/reproproof/conformance.py). A
contract change needs a [docs/decisions.md](docs/decisions.md) entry and
regenerated schemas and transitions. The command is in
[docs/contracts.md](docs/contracts.md).

## Security and cost

- Secrets belong only in a local `.env`, which is gitignored.
  [.env.example](.env.example) lists the variable names.
- The project uses free tiers only. There is no paid fallback.
- Tests make no network calls: pytest runs with sockets disabled.
- The case verifier and the toolchain and CPU probes run Docker containers
  with memory, CPU and process-count limits.

## Contributing

Agents and contributors follow [AGENTS.md](AGENTS.md). Decisions are logged in
[docs/decisions.md](docs/decisions.md).
