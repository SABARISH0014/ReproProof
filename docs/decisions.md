# Decisions

- The AI throughput probe measures synthetic tool calls on the fixed free-tier evaluation models. Projections use completed loops and preserve missing provider usage as null.

- Day 0: Python 3.12, Typer, Hatchling, GitHub Actions three-OS CI
- Day 0 S1: Use standalone Gemini and Groq tool-call probes with user-selected free-tier models, a local package fixture, and SDK retries disabled. Record account observations in JSON. Simulate failures offline for both providers using real SDK exceptions and write the results to separate evidence files.
- CI review: Use a universal, hash-pinned requirements file generated with uv, including Hatchling and its editable-build dependency. Install those dependencies before the editable build so build isolation cannot resolve a second set of versions. Use the regeneration command in the README.
- S1 review: Match required tool argument values case-insensitively and ignore extras. Record a warning when normalizing values or dropping keys. Reject absent or non-string required arguments.
- Before v0.6, untrusted dependency repairs must run in a separate job or container with restricted network egress; the current CI job has open network access and is for lint/tests only.
- 11 Dec 2026: Use `gemini-3.5-flash-lite` as the fixed A/H evaluation model and Groq `openai/gpt-oss-120b` as the G3 failover provider. Both passed the live two-step tool-call probe with two recorded requests each. Exclude `openrouter/free` from the main comparison because it selects models randomly and allows only 50 free requests per day. Groq's free limits still need confirmation in the console. One early run failed because `GEMINI_MODEL` contained a pasted extra model name. The model setting was corrected.
- S1 OpenRouter: Keep the optional probe on free models. Capture quota fields from one key lookup and record the reported model for each of the two chat requests, since the router can choose a different model per request.

## Day 0 S2 container limits

The user set up binfmt manually. The probe uses disposable Docker containers with no mounts, host paths, or privileged mode. Each container is limited to 2 GiB of RAM, 2 CPUs, 256 PIDs, and 600 seconds. A timed-out container is force-removed by its unique name. The source-install attempt has a 300-second timeout within that overall budget.

The first container per platform runs the full probe, and two additional fresh containers repeat only the startup and `six` install measurements. Startup measures Docker invocation through the first Python worker event and can include an image pull on the first sample. Medians use observed startup times and successful install times.

## 11 Dec 2026: S2 result and third CPU

- Docker Desktop on Windows ARM64 with WSL2 runs arm64 natively and amd64, ppc64le, s390x, riscv64, and armv7 under QEMU. The owner ran `tonistiigi/binfmt --install all` manually.
- S2 criterion met. Each emulated CPU installed at least one package from a wheel and passed its functional check.
- Third CPU is ppc64le, the fastest emulated target in this sample, with a median pure-Python install time of about 19 seconds. Reserve is s390x. riscv64 and armv7 are stretch targets.
- Median pure-Python install times under emulation were 3.8 to 7.4 times the native median. Run most evaluation jobs on native arm64 or emulated amd64, with a small number on ppc64le. Use these measurements in the Day 31 budget check.
- Wheel gaps in the tested package set are candidates for S5 platform golden cases. PyYAML had gaps on ppc64le, riscv64, and armv7. NumPy had gaps on ppc64le, s390x, riscv64, and armv7. MarkupSafe also had a gap on s390x.

| Platform | Execution | Status | Median startup (s) | Median `six` install (s) | MarkupSafe wheel | PyYAML wheel | NumPy wheel | Source fallback |
| --- | --- | --- | ---: | ---: | --- | --- | --- | --- |
| `linux/arm64` | Native | OK | 0.86 | 5.06 | Pass | Pass | Pass | None attempted |
| `linux/amd64` | QEMU | OK | 5.72 | 30.05 | Pass | Pass | Pass | None attempted |
| `linux/ppc64le` | QEMU | Partial | 4.34 | 19.20 | Pass | No wheel | No wheel | PyYAML passed (72.66 s) |
| `linux/s390x` | QEMU | Partial | 7.53 | 37.37 | No wheel | Pass | No wheel | MarkupSafe passed (59.64 s) |
| `linux/riscv64` | QEMU | Partial | 7.37 | 36.09 | Pass | No wheel | No wheel | PyYAML passed (139.85 s) |
| `linux/arm/v7` | QEMU | Partial | 4.97 | 22.41 | Pass | No wheel | No wheel | PyYAML passed (85.63 s) |

A pass means the installation and functional check both succeeded. Partial means at least one wheel-only check had a gap. [S2 evidence](evidence/s2_summary.json)

## Day 0 S3 hosted dispatch

- Merge the workflow to `main` before dispatching it. The dispatcher targets `main` and uses a unique correlation ID to identify its run.
- The approved fixture in `fixtures/dispatch/` is the only job payload. The dispatch inputs cannot supply arbitrary URLs or user code.
- Check macOS minute usage for private repositories before scheduling evaluation runs.
- Queue time is measured from workflow creation to the first job start. Run time spans the first job start to the last completed job and includes any wait between jobs.

## 11 Dec 2026: S3 result

- Local dispatch succeeded on five GitHub-hosted runners: `ubuntu-latest`, `windows-2025`, `windows-11-arm`, `macos-15`, and `macos-15-intel`. Each returned a matching OS and CPU profile, and its artifact was retrieved and verified against the SHA-256 checksums.
- Observed profiles were Windows x64 and ARM64, macOS Apple Silicon and Intel, and Linux x64. Queue times were about 5–6 seconds. Run times were 24–78 seconds for four runners, and `macos-15-intel` took 256 seconds.
- The fixture was a trivial approved check. G6 still requires an actual repair on each native OS.
- `macos-15-intel` is slow and expensive on private repositories. Use Apple Silicon macOS for routine runs.

## Day 0 S4 approved toolchains

The toolchain images are for approved fixtures only. The probe stages only the selected Dockerfile, fixture files, and runner script, and builds against the resolved platform image digests. Each fixture runs in three fresh disposable containers with no mounts, privileged mode, host paths, or forwarded secrets. Each container is limited to 2 GiB of RAM, 2 CPUs, 256 PIDs, and 900 seconds. Fixture timings cover dependency installation, build, and test, with medians calculated from successful samples.

- All S4 containers run with swap disabled, all capabilities dropped, and no new privileges. Cleanup runs on exit or interruption and retries a failed removal once. A read-only root filesystem and restricted network egress are deferred to v0.6.
- Pin `python:3.12.16-slim` to match the Python version observed in S2. The C++ image copies that interpreter from a separately resolved digest. CMake and Conan install from binary wheels inside the limited C++ container. Conan 2.35.0 replaces the source-only 2.16.0 pin for wheel-only installation.
- Lockfiles for npm, Cargo, Go, and Conan are deferred to the S5 golden cases. S4 tests toolchain execution against pinned direct dependencies. S5 will capture the platform-specific resolution inputs needed for reproducible repair cases.
- On 11 Dec 2026, the owner generated the [hashed C++ tool requirements](../fixtures/toolchains/cpp/requirements-tools.txt) for CMake 3.31.6, Conan 2.35.0, and their dependencies. This lock covers the Python tools that bootstrap C++. The Conan fixture dependency lock remains deferred to S5. To regenerate the tool requirements:

  ```powershell
  uv pip compile fixtures/toolchains/cpp/requirements-tools.in --universal --python-version 3.12 --generate-hashes --only-binary :all: -o fixtures/toolchains/cpp/requirements-tools.txt
  ```

## 11 Dec 2026: S4 result
- Toolchain probe: 11 of 12 cells passed (Python, Node, Go, Maven, C++ on arm64 native and amd64 emulated; Rust on arm64).
- Rust on linux/amd64 under QEMU failed in about 1 s per attempt with CalledProcessError; rustc did not report a version while cargo did. Recorded as an unavailable local cell. Native amd64 Rust will be validated on GitHub-hosted ubuntu-latest.
- Emulated amd64 is about 7-13x slower than native arm64 (Python 11x, Node 11x, Go 13x, Maven 8x, C++ 7x; trivial Go fixture 435 s). Plan: run arm64 locally, dispatch amd64 jobs to native ubuntu-latest runners, and use ppc64le (QEMU) for a small number of cases only. Feed these figures into the Day 31 budget check.

## Day 0 S5a golden-case format

- Cases pin the original source, target, allowed edits, and approved oracle. Keep oracle files outside the project tree. Store positive and negative patches outside the repository and out of agents' discovery context. The verifier checks them against the repository's SHA-256 manifest before Docker.
- Linux repairs require a pinned image, two matching baseline failures, two successful repair runs, and a failing negative control. Native Windows and macOS verification is reserved for S5b.
- The wheel-gap finder uses PyPI metadata and the direct dev dependency `packaging` to rank candidate gaps under explicit platform, libc, and release rules.
- The per-run marker token is readable inside the container. For approved fixtures, a forged line alongside the genuine result can only make a repaired run fail validation. The token is a framing mechanism and supplies no isolation from hostile code.
- Running the oracle as non-root with a read-only oracle directory is deferred to v0.6, when agent-written patches will be run. Keeping fixes outside the repository is the primary isolation measure. The name-based scan is a secondary guard that can be bypassed by splitting a string.
- The wheel-gap finder reports packages with no compatible wheel separately from version regressions. It retains exact wheel artifacts for the older compatible release and summarizes the latest release with counts.

## S5 Python ppc64le cases

The first three cases use a wheel-only install policy. The manifest records hashes for the external positive and negative orjson patches. The repair case intentionally leaves its dependency artifacts empty so tracked files contain no fix information. Live oracle outcomes still need verification.

Repair agents and the evaluation harness receive only a copy of the selected case's `project/` and its failure output. The `benchmarks/` tree, including the compatible case's project, stays outside their view.

The verifier emits one structured result on stdout. Run summaries include exit codes, failure classifications, duration, and cleanup status. Private patch details and oracle logs stay out of stdout.

The npm gap finder uses registry metadata to distinguish direct platform restrictions from missing optional native binaries. Unreadable metadata stays unknown, and candidate findings require runtime verification before becoming golden cases.

The npm finder stops at the first compatible stable release and reuses optional-dependency packuments across checked versions. Independent requests use a bounded worker pool with shared pacing and capped retries.

The npm ppc64le cases use a pinned Node image and Node-based oracles. They distinguish npm platform rejection from a successful install whose native binding cannot load. The runtime check uses a prebuilt-binary-only policy.

The oracles run on `python:3.12.16-slim` (Debian trixie, expected glibc 2.41). Gap searches with `--max-glibc 2.36` and `--max-glibc 2.41` gave identical results. orjson 3.12.0 and 3.13.0 had no CPython 3.12 wheel for Linux ppc64le. PyYAML had none across 26 releases.

## Hosting probe

Jobs and progress counters live in memory for the lifetime of the probe. SSE
replays recorded progress before streaming new events. Client-address reporting
prefers CF-Connecting-IP, then the first X-Forwarded-For address, then the peer.
The integration tests allow only IPv4 loopback through pytest-socket.

## Cargo gap discovery

Fetch crates.io version pages sequentially, with at least one second between
requests. Stop after the newest release if its declared MSRV is compatible or
unknown. For a known gap, continue until the first confirmed compatible
release or the version limit. Unknown MSRVs are excluded from the confirmed
gap list and reported by crate.

## Native Linux arm64 Cargo cases

The Tokio cases pin the Rust 1.80.1 arm64 platform manifest and use the
verifier's existing shell launcher. The oracle validates a restricted Cargo
manifest, probes connectivity through Cargo, and builds a temporary project
copy. Transitive crates resolve at verification time.

## Go gap discovery

Read public Go proxy version lists and go.mod files with sequential paced
requests. Classify a release using the higher of the go directive and the
suggested toolchain. Stop at the first compatible release and report an
incomplete scan as unknown when proxy metadata cannot be read.

## Native Linux arm64 Go cases

Chi on Go 1.22.12 isolates a toolchain-version gap with a single direct
dependency and an in-process router check. The projects omit go.sum so the
oracle can generate verified checksums with `-mod=mod` and reach the version
check without a missing-checksum error. The `never_available` results for
`golang.org/x/net` and `google.golang.org/grpc` each covered 30 versions. Both
results were artifacts of the 30-release window, so neither module is a
trustworthy unrepairable control.

The Go oracle requires LF in go.mod. The verifier disables Git's automatic
line-ending conversion when applying patches so Windows preserves those bytes.

With `--cap-drop=ALL`, the container cannot remove files from read-only
Go module cache directories. The oracle sets `-modcacherw` and makes cleanup
tolerant so it preserves the build or app result.

## Maven gap discovery

Read Maven Central metadata and sample up to 30 base class headers from
each main JAR, with a 20 MiB download cap. Stop at the first compatible
release. An unreadable or classless JAR makes the scan unknown, and
`never_available` applies only to the examined version window.

## Native Linux arm64 Maven cases

Logback on JDK 8 exercises a Java 11 bytecode gap through direct references
in the fixture. The POM allowlist keeps the numeric Logback property as the
only variable line and pins the resources, compiler, and dependency plugins.
A fresh local repository per oracle invocation means each run downloads its
plugins. There is no unrepairable Maven control yet.
The oracle matches network diagnostics from real Maven 3.9 output and limits
`JavaVersionTooOld` to javac's wrong-class-version diagnostic.

## Conan gap discovery

Use `conan install --build=never` because the probe showed that it exposes
recipe validation failures that `conan graph info` missed. The fixed GCC 14
aarch64 profile checks acceptance without compiling source. Missing binaries
and infrastructure errors interrupt a package's scan without establishing a
version gap, and `never_available` is limited to the checked window.

## Native Linux arm64 Conan cases

The Boost.Ext UT cases measure resolution under the GNU C++17 profile
corresponding to S4's GCC 14.4.0 image. S4 covers the actual CMake and GCC
build. The verifier pins a registry image, and the stock GCC image lacks
`ensurepip`, so the cases use `python:3.12.16-slim` to create a fresh venv
with hash-pinned Conan and CMake wheels on every run. This isolates setup
and costs about a minute per run. LF checkout keeps the S4 requirements
file and both oracle copies byte-identical on Windows and Linux.

The `conanfile.txt` allowlist limits repairs to the dependency pin and
keeps the generators fixed. There is no unrepairable Conan control yet.

Because recipe revisions are unpinned and `conan install` resolves the
latest revision, verification applies only to the revisions the live run
will record in `docs/evidence/conan_recipe_revisions.json`, and the cases
must be re-verified if ConanCenter republishes the recipe.

## Throughput measurement (2026-12-13)

Synthetic 3-call tool loops, 12 loops on gemini-3.5-flash-lite and 4 on groq openai/gpt-oss-120b, no 429s. Gemini: 1.1 s median latency, 704 tokens per loop. Groq: 0.7 s, 986 tokens per loop. Projections for 144 AI jobs fit every plan ceiling and free-tier limit; Groq TPM is tight at the probe's 20 RPM.

These numbers are a lower bound because the task is synthetic. The plan's ceilings equal 5 calls and 12,000 tokens per job on average. Decisions: RADRS-A and RADRS-H enforce a per-job budget (average targets 5 calls and 12,000 tokens, hard cap 8 calls or 30,000 tokens, over-budget jobs count as failed); Groq is failover only and runs at about 8 RPM; re-project with real runs on the six verified cases after the first RADRS-A implementation.

## S7 timing projection

`scripts/summarize_s7_timing.py` summarizes passed verification evidence
and projects evaluation hours from per-ecosystem oracle medians and
synthetic Gemini call latency. The estimates include observed container
setup and dependency downloads, assume ideal worker scaling, and are
machine-specific. Emulation factors require matched cases and run labels.

## S8 scaffold gate

CI checks golden case pins, patch isolation, and coverage after pytest on
all three host platforms. The clean-clone check uses the same hash-locked
dependencies and runs lint, typing, conformance, and tests in the clone's
virtual environment. The gate checks the scaffold without executing oracles
or authenticating private patch contents.

The Python compatible control keeps its wheel provenance in the wheel-gap
evidence and uses the empty dependency artifact list required by the gate.

## G0 sign-off (15 Dec 2026)

The [G0 sign-off](g0-signoff.md) records the evidence for S1 through S8.
Rust on emulated amd64, an authenticated S6 call from a second network,
and matched native/emulated S7 timings remain open. S7 uses synthetic AI
latency. There is no college VM or stable hostname. Domain cost requires
guide consent, and G6 still needs Windows and macOS case evidence.
D2 (contracts and conformance kit) starts only after the guide approval
request is sent.

## S4 Rust amd64 scope (15 Dec 2026)

S4 passed 11 of 12 cells. On the ARM64 host, rustc crashes with a QEMU
segmentation fault in the emulated linux/amd64 Rust image, so that cell
records no rustc version. Native linux/arm64 Rust passed, and the Cargo golden
cases use it. Rust amd64 moves to a separate native amd64 CI job.
Whether G0 accepts arm64-only Rust is a
scope decision for the guide.

The manual CI job checks that the Ubuntu host is x86_64 and runs only the
Rust fixture for linux/amd64 with the S4 probe's existing limits. It uploads
the cell as `s4-rust-amd64-native`. S4 remains partly complete pending the
first run.

## S4 closed (15 Dec 2026)

S4 passed 12 of 12 cells. Run 49586951824 of the manual
`s4-rust-amd64-native` job on main commit 6ce1b06 produced the Rust
linux/amd64 cell on a native x86_64 GitHub Ubuntu runner. It reports status
ok, rustc 1.100.1, and three error-free fixture samples. It uses the same base
image digest as the emulated cell that crashed under QEMU. Rust amd64 is
verified natively and not under emulation on the laptop, so no G0 scope
reduction is needed.

## S6 closed (16 Dec 2026)

At about 11:26 IST, a friend's laptop on the PSG network called the probe's
`/whoami` endpoint through a quick tunnel from the developer laptop on the
phone hotspot. It got 401 without a token, 401 with a wrong token, and 200 with
the correct one. The probe and tunnel were then stopped, and the token was used
only for this test. Hosting stays on the laptop with a quick tunnel started
from the hotspot, and clients poll for progress. A stable hostname still needs
guide consent for any domain cost.

## Day 2 contract freeze (16 Dec 2026)

Freeze the eight v1 contracts with schemas, valid and invalid examples, and
a transition table checked in CI. The reviewed contracts bind job budgets,
execution mode, input and source checksums, and evidence to repair results.
They also constrain dispatch strings and portable edit allowlists. The
offline kit tests adapter denials against existing targets with valid
checksums, validates raw dispatch bytes, and checks runner status,
artifact digests, and cleanup. The reference adapters and runner use
test doubles. The v0.5 product adapters and live M12 execution remain
separate work.

The second review requires verified edits to match the job allowlist
exactly and evidence to support the job target. The kit now probes create
and delete, records a Windows symlink privilege skip, and checks status
progress and timestamps. Credential checks cover the job envelope,
with archive content checks reserved for M18. The schema sets broad budget
ceilings, and configuration will enforce operational quotas.

The third review binds supporting evidence to both the observed execution
target and the job's requested target. Cancelled results use a null or
nonzero exit code, and cancellation responses pass the same progress and
timestamp checks as status polls.

A contradiction that applies to the observed execution target blocks repair
verification even when supporting evidence is present. This rule was
tightened before any producer existed. The contracts remain at v1.

## V1 amendment (16 Dec 2026)

Before any product adapter existed, v1 added an explicit `none_detected`
test status to `CommandPlan`. Projects with no declared test commands can
return an empty test list so M14 validation can report a missing test oracle.
A `declared` plan requires test commands, and both statuses require install
commands and argument lists. The other v1 contracts and transitions remain
frozen, including the requirement for at least one passing validation check
in a verified repair.

The schema checks for the presence of `test_status` before applying either
test-list condition. A missing status produces one required field error
whether the test list is empty or populated.

## Day 3 (17 Dec 2026)

M02 acquires local directories into disposable, size-limited workspaces.
It skips `.git`, `.hg`, `.svn`, `__pycache__`, `.venv`, `node_modules`,
`.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `.env`, `.env.*`, and
`*.pyc`. This acquisition policy also applies to Day 6 repairs. Project
environment files and sourceless bytecode never reach those containers.
Acquisition rejects links and junctions and compares the source before and
after copying using the golden verifier's shared
snapshot and tree digest. ZIP and Git URL acquisition are deferred.

The Python adapter detects and parses requirements and PEP 621 manifests,
records unsupported entries and original requirements text, and applies
checksum-bound edits to workspace copies. The real adapter passes the
full v1 conformance kit on the three Python baselines. Lockfile support
is deferred.

Command planning is minimal now and covers pip install argument lists and
declared pytest projects. The static runtime profile records unknown
observations and inconclusive provenance. The registry method returns no
evidence, and the profile records that no registry was queried. Day 4
replaces the static probe and extends command planning. Registry retrieval
belongs to v0.2.

### Day 3 review fixes

Acquisition bounds directory count and depth before copying. Path
collisions use NFC normalization followed by case folding, so
`straße.txt` and `strasse.txt` collide. The shared acquisition device-name
list includes COM0, LPT0, and the Windows superscript forms. The narrower
frozen contract path pattern stays in place. Executable bits in acquired
tree digests come from POSIX modes. Windows records every file as 0644.
Cross-OS digest comparisons for trees with executable files are unsupported.

Exact manifest names are required, and `requirements.txt` takes precedence
over `pyproject.toml` when both exist. The parser bounds row length and count,
preserves unsupported dependency metadata in its report, and ends a
continuation when a comment starts. Optional-dependency kinds are inferred
from group names: dev, test, tests, testing, lint, and docs map to dev, build
maps to build, tool and tools map to tool, and other groups map to runtime.

Pytest plans require `pytest.ini`, `[tool.pytest.ini_options]` in
`pyproject.toml`, or a parsed pytest dependency. A `tests/` folder,
`setup.cfg [tool:pytest]`, `tox.ini [pytest]`, and `conftest.py` alone each
yield `none_detected`.

### Day 3 review fixes 2

Requirement syntax accepts horizontal tabs as whitespace, rejects other
control characters in dependency strings, and rejects a trailing specifier
comma. A dependency-based pytest plan requires the selected install command
to include pytest through `requirements.txt` or PEP 621 project dependencies.
Explicit `pytest.ini` and `[tool.pytest.ini_options]` still declare pytest
independently of the dependency list. A malformed sibling `pyproject.toml`
supplies no pytest configuration when requirements are selected. A malformed
selected `pyproject.toml` raises a manifest parse error.

An exact-case edit can proceed alongside a case-variant sibling. A
case-folded match without an exact entry still blocks the edit.

## Day 4 (17 Dec 2026)

M03 measures the Python environment inside the Linux container and records
the Docker daemon platform separately in provenance. Native or emulated
execution compares the daemon and observed CPUs. A failed or unrecognised
daemon response leaves execution unknown. This slice accepts only arm64,
amd64, ppc64le, riscv64, and s390x targets. Only CPython 3 yields a
`python 3.x` runtime. PyPy leaves the runtime unknown. A conflicting SOABI
or platform tag is marked unknown, with the reason recorded in provenance,
and cannot support the target. Known target mismatches produce
contradictory evidence. The Python adapter uses a static profile by
default and returns the unavailable profile when the injected probe
cannot run for the request.

M13 runs the probe through an injectable argument-vector executor with a
timeout and a shared stdout and stderr size cap. Docker uses `--rm`,
`--pull=never`, a unique name, the requested `--platform`, `--network none`,
`--memory 2g`, `--memory-swap 2g`, `--cpus 2`, `--pids-limit 256`, `--cap-drop=ALL`,
`--security-opt no-new-privileges`, and `--read-only` with a 16 MiB
`/tmp` tmpfs. The isolated Python entrypoint runs a fixed stdlib probe.
Images that declare volumes are refused. Interrupted or killed processes
have a null exit code. The executor stops the local process, and the probe
requests `docker kill` by name so Docker can remove it under `--rm`. It
also requests this cleanup before propagating an unexpected executor
exception. Failure diagnostics include up to 512 characters from the
sanitized stderr tail. The tail is dropped entirely if it matches the
shared credential patterns.

A missing local image gives an unavailable result and the probe never pulls.
The dev script takes its Python version from the S4 toolchain Dockerfile
and its default manifest pins from S4 evidence for arm64 and amd64 and the
S5 Python verification evidence for ppc64le.

## Day 5 (18 Dec 2026)

The pure failure classifier labels Python and pip evidence as version,
platform, runtime, conflict, build, or unknown. Ecosystem rule tables
declare specificity and match anchored diagnostic shapes. Pip's final error
block takes precedence over diagnostics in configure, compiler, and test
output. A body match needs corroboration in that block to earn high
confidence. Medium covers general diagnostics and truncated evidence. Weak
and equal-specificity conflicting matches yield low-confidence unknown with
candidate categories. A resolver miss with no available versions is unknown
with version and platform candidates unless other evidence resolves it.
An ignored Python version summary supports runtime only when the resolver
lines agree on the package and the exact rejected pin.

Interrupted runs and infrastructure failures take precedence over
dependency diagnostics. Bare execution-format and illegal-instruction
errors need explicit architecture evidence before they can indicate a
platform failure. A zero exit code is rejected as a successful run. The
classifier performs no repair search.

Analysis uses the last 256 KiB of the log, splits on carriage returns
and newlines, and clips individual lines to 2,048 bytes. Truncation caps
confidence at medium and is recorded in the reason. Excerpts strip ANSI and
control characters and redact shared credential shapes, URL user-info,
password, passwd, secret and token assignments, GitLab tokens, and
Hugging Face tokens. Assignment matching covers dot, hyphen and
underscore prefixes and a separator on the next line. See the Day 7
entry for the limits of assignment matching. Excerpts fit
within 300 characters. Fixtures are synthetic examples of generic pip or
process wording. `python scripts/classify_log.py PATH` reads a regular
file and prints the offline result.

## Day 6 (18 Dec 2026)

`scripts/repair_python.py` runs a Python 3.12 install and any declared tests
in a locally cached, digest-pinned Linux image. Each run gets a fresh
acquired copy as its sole bind mount at `/work`. Install and test steps have
network access. Probes and build steps have no network. Each attempt starts
one named, non-root container and uses it for installation and any declared
tests. A fresh container and source copy are used for the next attempt.
Pip installs with `--user` into a container-local user base under `/tmp`,
on a 512 MiB executable tmpfs. Tests see the same user site and script path.
Python bytecode and pytest cache writes stay out of `/work`. The container
is killed by name at the end of the attempt and Docker removes it under
`--rm`. Its idle process also exits when the remaining job budget elapses.

Compute step and job time remaining by subtracting elapsed monotonic time
from the configured limit and cap the result at that limit. Subtracting
the current clock from a rounded absolute deadline could grant a step
slightly more time than requested.

The user measured 107 seconds to create a virtual environment on the bind
mount, 49 seconds to create one inside the container, and 23 seconds for a
bare pip install on this host with emulated ppc64le and the same flags.
The fresh container already provides isolation between attempts, so the
user install avoids virtual environment setup.

Project steps drain both streams and keep the last
256 KiB of each. Log volume alone cannot interrupt a step or replace its
exit status. The probe retains its 16 KiB shared hard cap.

The compatible case passed in 29 seconds in the user's live emulated ppc64le
run. Allowing source fallback let one case install from source in 65 seconds
and sent another through a metadata build that failed after 211 seconds.
v0.1 defaults to `--install-policy wheel-only`, matching the golden cases'
policy for index-resolved dependencies. The runner passes
`--only-binary=:all:` and reports the selected policy in its JSON output.
`--install-policy allow-source` permits source distributions.

The candidate rule uses version or platform evidence for an allowlisted,
supported single-line `==` pin in `requirements.txt`. It also accepts the
named `evidence.no-distributions` resolver result as a search trigger while
the classifier keeps its category `unknown`. The source metadata failure
rule requires a failed metadata preparation line and a corroborating final
pip error. Verbatim container captures named `real-*.log` are exempt from
the classifier fixture leak guard, since pip prints package names. Their
filenames are generic. The guard checks nested synthetic fixtures and
Python string and byte constants, including adjacent literals and explicit
`+` between literals. The check does not decode `\x` escapes in raw
strings or non-Python fixtures, and it does not evaluate runtime expressions.
Runtime-classified
failures produce no candidates today because their classifier excerpts lack
the explicit package pin the candidate rule requires. The rule fetches
one project's release metadata from PyPI and tries at most three stable
releases. Under wheel-only each candidate needs a matching wheel. Under
allow-source, platform failures try matching wheels first and source-only
releases second. Wheel eligibility checks architecture, Python
tags including abi3 and universal Python 3 wheels, and the reported libc
family and minimum version for manylinux and musllinux tags. Both wheel and
source files must satisfy their Requires-Python constraint against the
probed Python version. Within each group the rule compares absolute
distances over numeric version components, with the lower version first
on ties. Version failures rank wheel and source releases together.

S7 recorded an emulated Python median of about 42 seconds per oracle run
and had no matched native Python timing. `--step-timeout SECONDS` defaults
to 60 seconds native and 120 seconds emulated. Emulated allow-source uses
240 seconds, allowing headroom over the measured 65-second successful
source install and 211-second failed metadata build. `--total-timeout SECONDS`
defaults to 600 seconds. The CLI and library accept 1–86,400 seconds.
The CLI rejects a step timeout above the total before probing. A direct
library call in that situation reports `unavailable` with insufficient
wall-clock budget. Each command, including tests and the confirmation
oracle, requires a full step budget before launch. The executor checks
the remaining time again at dispatch. Command
executor timeouts and Docker cleanup are capped by the remaining wall-clock
budget. An attempt container also has a lifetime capped by that budget.
Synchronous host filesystem operations are checked at phase boundaries.
The native limit has no supporting
measurement. The input digest includes tar mode bits and is platform
specific across Windows and POSIX.
The public index request has its own 15-second deadline and an 8 MiB cap
(raised to 16 MiB on Day 13).

A passing baseline is `compatible`. A candidate must pass twice from
fresh copies to be `repaired`. When neither a test nor a supplied oracle
runs, the result says “no project tests; install-only validation”. For
`--case benchmarks/cases/<id>/case.json` the runner reads the Python target,
allowed edits, and pinned oracle files from the in-repo case directory.
Install and declared tests select the first passing candidate. After those
steps, the runner copies the oracle files into a fresh
subdirectory of the attempt's sole bind mount and substitutes
`{oracle}` in the declared argv. The oracle runs in the same container
and must return its declared status on the selected candidate and its
confirmation. An ordinary oracle failure ends the search with
`not_repaired`. A baseline oracle failure prevents compatibility and
ends the run before search. A missing exit status, interruption, Docker
exit 125–127, or signal exit 129–192 is unavailable and contributes no
contradicting evidence. A null exit from Docker startup failure has the
same meaning at baseline, selection, and confirmation, even with no
interruption flag. Candidate generation and search receive the project
and its installation evidence. The `--case` runner reads oracle data from
the repository solely for validation.

All oracle commands go through a common launcher in the container. They
inherit the container-local user base and executable search path.
The launcher also exposes the user site to Python script commands with
interpreter flags, including `-I` and `-X utf8`. The staged files are
read-only, inside the writable work mount.
A lingering project test process with the same user could still change
permissions or replace a file. Published copies come from the pristine
source with the selected edit applied. An interrupted
candidate is recorded and the search continues within the budgets. A missing
Docker executable or daemon stops candidate execution. If every attempted
candidate was interrupted, the result is `unavailable`. A genuine candidate
failure with no successful candidate gives `not_repaired`. The first failed
confirmation ends the search. Contradicting evidence cites the candidate runs
that actually failed. Baseline rejection and refusals contribute no candidate
validation verdict. The output directory is checked before probing. Only
`repaired` publishes a fresh project copy and a dependency diff. Compatibility
and repair are both successful executions in the frozen v1 contract, and
only the latter verifies a repair.

Run the repair and its declared oracle together with
`python scripts/repair_python.py --case benchmarks/cases/<id>/case.json --output-dir <new-dir>`.
The separate case verifier remains available for independent Docker runs.

## Day 7 (19 Dec 2026)

The Typer CLI is the first client of the synchronous job service. The
service validates and acquires a local Python directory, resolves its Linux
target, calls the existing rule repair engine, and owns job state,
cancellation, and publication. It keeps one job at a time. Cancellation
during a container command interrupts the local process, triggers named
container cleanup, and writes a cancellation report without publishing a
repair. Cancellation is cooperative between local phases and bounded index
requests.

The Python image table uses the S4 arm64 and amd64 base manifests and the S5
ppc64le runner manifest. An override must be digest-pinned. Detect writes
versioned profile JSON with the image, UTC capture time, and a checksum.
Repair and analyse reject future or expired timestamps, mismatched targets,
and inconsistent or altered evidence before probing. A profile is valid for
up to 24 hours. Its checksum detects accidental changes and a fresh probe
confirms the current environment.
The in-repo case adapter supplies the pinned target and allowed edits.
Analyse runs the baseline and declared project tests. Repair can also
run the supplied case oracle and search for candidates.

The CLI exits 0 for a verified repair or compatible baseline, 1 for
`baseline_failed` in analyse mode or `not_repaired` in repair mode, 2 for
input errors, 3 for unavailability, 4 for an internal error, and 130 for
cancellation. Internal errors use a short diagnostic. When an engine result
exists and the service can publish a report, the service records
`internal_error` with state `failure` and reason “Internal error.” and retains
the engine result with verification cleared. A second interruption during
cancellation reporting still leaves the job terminal. JSON mode reserves stdout for the machine-readable
report. Standalone repair permits edits to requirements.txt by default.
Callers can provide a repeatable allowlist. Only the rule strategy is
available.

The report envelope has its own v1 schema at
[reports/v1.schema.json](reports/v1.schema.json). It embeds the frozen
RepairResult when a source snapshot exists and records attempt and job
timings, validation mode, install policy, checksums, and the pinned image.
The tool digest hashes a sorted manifest of packaged Python source hashes.
A compatible install without tests is labelled install-only. Unavailability
describes the execution or publication environment.

A verified repair publishes repaired-source.zip, dependency.diff,
report.json, report.html, logs.txt, RUN.txt, and SHA256SUMS in one
no-replace directory rename. Other terminal outcomes publish report.json,
logs.txt, and SHA256SUMS. The checksum manifest covers every other file.
The ZIP uses byte-sorted relative POSIX paths, fixed timestamps, stored
entries, and fixed regular-file modes. It omits empty directories, the
acquisition exclusions, and staged oracle directories. Acquisition retains
user directories named `.reproproof-oracle-*`. ZIP packaging drops those
directories and counts them under staged oracle directories. User files retain
their names and contents, including files with names used by benchmark
metadata. Exclusion counts by category appear in the report and in the run
instructions when nonzero. The instructions also record the verified
platform and native or emulated execution.

Linked output directories and parents are rejected. Links, special files,
duplicate portable names, credential-shaped contents or sensitive filenames,
and archives beyond 128 MiB cause packaging to fail closed. The source
and stored archive sizes are checked separately. Credential scanning and
report redaction cover URL user-info, assignment-style secrets,
authorization headers, and private-key markers. The archive scan also
checks UTF-16 text. Assignment matching covers password, passwd, secret
and token, including dotted, hyphenated and underscore prefixes, token
headers and a separator on the next line. Single-equals and colon
assignments are detected. Dependency pins and ranges are preserved.
In URLs, user-info and query assignments such as `?token=…` or
`&password=…` are detected. A path segment like `/token=1.0.whl`
is allowed when the keyword immediately follows a slash.
Names such as `api_key` are outside the assignment matcher.

The service scans the selected manifest and local requirements and
constraint includes before probing or running the project. It follows
includes relative to the including file up to eight levels, visits a
file once and refuses paths outside the project, remote paths and dynamic
include paths. Missing includes remain unsupported input for pip to
handle. Acquisition refuses an include reached through a symlink or
junction with exit 2 before any Docker or index call. A credential
refusal identifies the file that contains it.
A standalone `pip.conf` is scanned only during ZIP packaging.

Captured log text is decoded and redacted before an
excerpt is selected so multiline private-key contents stay out of reports.
The HTML renders only escaped report text and uses no
scripts or external resources.

The report model and JSON Schema enforce consistent outcomes, job states,
and validation modes. A repaired report requires a verified result and an
archive checksum. Other outcomes carry no archive. Compatible, baseline
failed, not-repaired, internal error, unavailable and cancelled reports require any
embedded result to be unverified. Declared-tests and supplied-oracle
validation require the oracle flag to be true. Install-only requires
false, and not-run allows false or null.

## Day 8 (20 Dec 2026)

Doctor reports local readiness using bounded commands. It checks Docker
availability, daemon architecture, the pinned local image and the
existing isolated probe for each requested platform. It also checks that
the temporary directory is writable and has at least 512 MiB free.
Doctor creates and removes a `--rm` probe container and checks temporary
write access. It is read-only otherwise. It uses
`--pull=never`, never runs privileged commands, and prints a manual binfmt
hint when an emulated target fails with an executable format error. It
does not check the package index or publish raw Docker diagnostics.

G1 requires a verified repair, an independently compatible baseline and
an unrepairable result through the public CLI, with unchanged original
trees. The manual runner checks artifact bytes and retains the receipt,
report, checksum manifest, and any repair ZIP and dependency diff.
The offline checker verifies internal consistency. Artifact hashes match,
verdicts re-derive from the report, and the ZIP and diff match the case
pins. It rejects ZIP comments and extra fields and scans member names.
The checker cannot establish actual use of Docker, emulation, or the package
index. A run of the real CLI with a fake executor can pass it. G1 is
accepted by the live acceptance run plus review. CI checks doctor help
and validates that UTF-8 doctor JSON agrees with the readiness exit status.

The G1 scan exempts four-octet tokens immediately followed by a letter-led
hyphen suffix, including an ambiguous token such as `10.1.2.3-prod`, and
explicitly version-labelled tuples so public runtime versions can pass the
privacy check.

G1 passed on 22 December 2026 after the live acceptance run and review.
The private-data scan stopped the first live attempt when it interpreted
the observed WSL2 kernel release as an IP address. The narrow release
suffix exemption above resolved that false positive.

## Day 9 search components (22 Dec 2026)

The rule-based search components are offline and independent of the active
repair path. The v1 contracts and schemas stay frozen. Scoring, execution
wiring, registry retrieval, and the search loop remain for later work.

- `search_state` represents net constraint edits relative to one baseline.
  The key uses normalized package names and destination constraints. The v1
  bridge supports unambiguous plain lines in requirements.txt and verifies the
  baseline checksum when decoding its candidates. The `source_rule` ID must
  match `[a-z][a-z0-9._-]{0,63}`. Destinations containing whitespace are
  rejected, so callers must pre-normalise them to forms such as `>=1,<2`.
  The bridge rejects continuation characters, checks parsed rows, and
  round-trips every encoded candidate before returning it.
- `search_control` bounds visited states, the priority queue, and generation
  and execution attempts. A full queue raises without dropping anything.
  Popping an empty queue raises `EmptyQueue`, a subclass of `IndexError`.
  Score ties use the canonical key. Termination depends on the caller
  charging `generate` once per attempt before requesting a candidate,
  including candidates later rejected as duplicates. The depth limit is
  inclusive. The meter expects a monotonic clock and permanently exhausts
  the time budget on a backwards or non-finite reading.
- `search_constraints` reuses the Python adapter and intersects direct and
  transitive constraints with packaging. The allowlist controls direct
  manifest edits. The adapter helpers were renamed to the public names
  `parse_requirement` and `requirement_rows`. Conditional rows are retained as unsupported until the
  caller can evaluate target markers. Packaging is a runtime dependency
  using the version already pinned in CI.
- `search_trace` stores typed events with a fixed record limit, rejects
  details above 8,192 characters, and redacts accepted details before truncation.
  The shared credential scanner checks a URL scheme once per character run.
  The previous scan could stall on v0.1 logs and report fields even within
  their existing limits. Those limits continue to bound processing and the
  new scan preserves redaction output.

## Native arm64 Python cases (23 Dec 2026)

The golden inventory expands from 14 to 16 cases with two binary-only
Python repairs pinned to the existing arm64 image. The index scan and
pip dry runs support the wheel-gap selection. On 23 December 2026, both
cases passed native arm64 verification. Their two baselines and negative
control failed with NoMatchingDistribution, and both fix runs passed.
G1 still selects its original three ppc64le cases.

## Day 10 search structures (23 Dec 2026)

Search nodes store ordered edit steps and compose net changes against one
immutable baseline. A node's SHA-256 ID and tie-break key depend only on its
canonical state. Ancestor repeats and states already present in the search's
visited set are rejected. Node depth uses the search budget and edit sets
use the Python manifest row limit.

The requirements patch renderer checks each path state with the existing
plain-line bridge against the same baseline. It requires the exact
requirements.txt allowlist entry. LF and consistent CRLF are preserved in
the manifest and diff payload. Lone CR and mixed line endings are refused.
The diff uses fixed relative headers and manifest line order, including a
standard marker for a missing final newline. Reverting a change restores the
original line spelling.

Only a verified result can carry a winner, which must be a non-root node
with at least one validation counted. Results snapshot the meter's
elapsed time and use the trace's bounded, redacted detail policy. The
proposal merge counts every repeat against the caller's limit, keeps the
first provenance per canonical key, and returns proposals in key order.
Sets, frozensets, and dictionary views are refused. Callers supply ordered
proposals so first-seen provenance is deterministic.
Pre-execution rejections use the append-only trace with a separate
depth-limit reason. These records have no execution or scoring policy.

## Day 11 dependency attribution (23 Dec 2026)

The offline graph uses the Python adapter's requirements rows and the
search bridge's plain-line edit check. The caller supplies exact metadata
version keys. A missing selection or metadata entry leaves dependencies
unknown, while an explicit empty list establishes a leaf. Ambiguous
canonical metadata keys are refused. Duplicate manifest declarations are
visible but cannot be edited by the single-row bridge.
Ancestry includes all reachable direct declarations when the graph is
complete. If any node has unknown dependencies, attribution and constraint
queries report \`complete=False\`, even if they found results over known
edges. Attribution filters those results to rows the search bridge can edit.
The graph and patch recorder accept allowlists as tuples, frozensets, or
lists of strings and require an exact path match. Package names share a
length limit after canonicalisation, including metadata keys and queries.
The requirement size limit caps the raw input before normalisation.

Traversal is iterative and depth is measured by the shortest distance from
any direct declaration. Duplicate metadata declarations count toward the
input edge limit and identical edges appear once. Markers and extras are
inert. Constraint checks cover known specifiers only, including those with
markers, and only opt into prereleases when requested. Attribution trace
records contain only status, row count, and the completeness flag.

## Day 12 failure evidence and repair targets (23 Dec 2026)

The Python evidence layer keeps the Day 5 classifier and Day 6 consumer
unchanged. It reads the same bounded log tail, drops clipped diagnostic
lines, and rejects credential-bearing requirements before canonicalisation.
Named resolver and conflict diagnostics are exact. A matching Collecting
line corroborated by the existing metadata rule is inferred. An ignored
Python version summary or bare ResolutionImpossible supplies no package.

Wheel build, subprocess, metadata and build-requirement failures are build
sub-reasons. When pip names a package, a release with a compatible wheel
may avoid a source build. Unsupported wheel and platform-tag messages
belong to platform. A named artifact can support investigating another
release, while a bare tag or wheel complaint gives no target. These signals
are interpreted the same way under wheel-only and allow-source installs.
Missing compilers, headers, libraries and build tools are informative only.
A failed compiler command alone does not establish a dependency pin error.
Neither kind yields a manifest edit target.

Attribution returns eligible rows only when graph metadata is complete,
all named packages are known, and the requirements file is allowlisted.
A confirmed system tooling issue yields not_editable. Unknown package
evidence and incomplete metadata have separate statuses. Trace events
record the status, row count, precision and completeness without copying
names, specifiers or manifest text.

The evidence layer can intentionally refine the category for offline
attribution. For example, pip 23's named “Could not build wheels” diagnostic
is `unknown/evidence.insufficient` in the legacy classifier and `build`
with exact package precision in the evidence layer. The legacy classifier
continues to drive v0.1 repair and reports. The evidence layer drives the
v0.2 target query. A named wheel-build diagnostic with no recognized system
tooling signal can supply an exact package target when graph and allowlist
checks pass. It does not establish that a version change will fix the build.
Recognized system diagnostics in the build output, including structural
compiler or tool errors in the terminal block, block manifest targets.
A completed legacy build separates its earlier diagnostics from later failures.

The first review's mutation checks covered canonical names, absent-name
guessing, incomplete metadata, the system-failure gate, wheel sub-reasons,
clipped lines, redaction, target ordering, inferred precision, and requested
specifiers. The follow-up checks covered partially parsed conflicts (F7),
the inferred package agreement check (F8), system diagnostics before the
terminal block (F9), legacy recovery (F10), and terminal-only resolver
evidence (F12).

System-tooling detection covers MSVC compiler and linker diagnostics,
macOS linker and developer-tool errors, executable lookup failures from
shells and Python, and discovery diagnostics from configure, Meson, CMake,
pkg-config and pkgconf. The same checks apply to both the build output and
the terminal block after the last successful legacy build. Resolver
diagnostics retain their precedence.

Ambiguous file-lookup messages count as tooling when the basename is a
known build tool, matches a config-script name, ends in `.exe`, or is
extensionless in a `bin` directory. Shell-style lookup messages can also
name a bare extensionless command. A Python file lookup for ordinary
package data falls through to wheel attribution. MSVC diagnostics accept
source locations with a drive letter, relative paths, and UNC paths.

Coverage is best-effort. Unrecognized build output falls through to an
exactly named wheel target when the graph and allowlist checks pass. A
plain Python import exception in a build script falls through because it
does not establish that a system tool is missing. Every candidate still
has to pass the oracle. A wrong target can cost an attempt, and oracle
failure prevents a false repair.

## Agent deny rules and workflow order (23 Dec 2026)

`.claude/settings.json` also denies the common PowerShell and Bash file
readers for `.env` and the golden folder. No further reader patterns will
be added. The rules match command text and are not a security boundary,
and each one also blocks harmless commands that mention the same text. If
a rule blocks a command a task needs, report the command and the user
decides whether to relax that rule. The protections relied on are keeping
the keys outside the repository (planned for the Day 19 spec), keeping the
golden folder outside the repository, and the user alone merging to `main`.

The `STATE.md` update in the task steps now comes before the independent
review, so the reviewer sees it and it is part of the same commit.

## Day 13 registry retrieval (24 Dec 2026)

`PyPIClient` now reads `https://pypi.org/simple/<name>/` as
`application/vnd.pypi.simple.v1+json`. PyPI's documentation deprecates the
`releases` key of the old JSON address and recommends this API. There is no
fallback to the old address, so a failure is reported as unavailable instead
of being answered from a second source. The transport rules are unchanged
except for the size limit. A response with another media type, or with more
than one `Content-Type` header, is refused.

`parse_simple_index` reads live and recorded responses with the same rules.
A malformed or contradictory response fails as a whole, with a message that
contains none of its content. One odd file is skipped, because real projects
publish old installers, unadvertised versions and names that parse as another
project. Failing on those would make ordinary packages unusable.

- A file is skipped when its format is unsupported, its name cannot be parsed,
  it belongs to another project, or its version is absent from an advertised
  `versions` list. An empty list advertises nothing.
- An empty `requires-python` also skips the file. The selector reads both an
  absent and an empty requirement as compatible, and an empty one is not
  evidence of that.
- Records for one filename conflict when their yanked status or Python
  requirement differs. This is checked before skipping, so the order of the
  records does not matter. Other fields are not kept and are not compared.
- Versions are written in the standard form (`1.0-1` becomes `1.0.post1`).
  Equal versions such as `1.0` and `1.0.0` form one release. An advertised
  spelling is preferred, then the lowest one in string order.
- An advertised release with no usable files is kept with an empty file list.
  An unparseable version label is dropped.
- Missing `meta.api-version` means 1.0, as the specification requires. Any
  1.x version is accepted.
- The filename checks are the ones used before Day 13. Filenames are only
  parsed and compared. They are never used as a path, so a name such as `..`
  is skipped like any other name that cannot be parsed.
- Unknown fields are ignored, but the whole response must still be JSON that
  Python can read. An integer of more than 4,300 digits is refused, because
  Python limits the conversion.

The size limit is 16 MiB, for both the live client and the parser. Sizes
measured on 24 Dec 2026, in uncompressed bytes:

| Package | New address | Old address |
|---|---|---|
| pydantic-core | 9,936,094 | 13,350,202 |
| grpcio-tools | 7,724,215 | 10,410,803 |
| aiohttp | 7,611,838 | 9,472,101 |
| grpcio | 7,348,325 | 9,952,044 |

Of 18 large packages measured, only pydantic-core exceeded the former limit of
8 MiB (8,388,608 bytes) at the new address. The 8 MiB limit on reading a
manifest is separate and unchanged.

The index response carries no dependency list. Missing dependency metadata
means unknown. It never means that a release has no dependencies.

Tests are offline and use synthetic files plus one excerpt of PyPI's
documentation example (see `tests/fixtures/index/README.md`). They do not
prove that the live address works.

## Day 14 candidate generation (24 Dec 2026)

`generate_candidates` turns repair targets into single-pin edits. It uses the
Day 13 index client and the existing selector, which is unchanged. The v0.1
`repair` command does not use it yet.

- Only an editable `==` pin with a stable version is replaced. Other rows are
  skipped with a trace entry.
- Releases that break a known requirement of another package are removed
  before the selector picks its three, so they do not use up places. The pin
  being replaced and a package's requirement on itself are not applied.
  Requirements with markers are applied without evaluating the marker, as on
  Day 11.
- Candidates are ordered nearest first for each package. With several
  packages, each one's nearest release comes before any second choice, and
  names break ties. `merge_candidates` sorts by state key, so it does not
  decide this order.
- A matching wheel is preferred for platform and build failures, because it
  may avoid the source build. This matters only when source installs are
  allowed.
- One call looks up at most 8 packages within one shared time limit. A caller
  may lower the package limit but not raise it, and the time limit is checked
  again after each lookup and selection. More packages are refused instead of
  being cut off silently. An index failure is raised, so it cannot be mistaken
  for "no repair exists".

The index gives no dependency list. Each batch therefore records what was not
checked: the dependencies of a proposed version always, and the requirements
of other packages whenever the graph is incomplete. A candidate is a proposal
to validate. It is never reported as compatible.

Day 12 returned repair targets only for a complete graph. Without dependency
metadata that blocks every real project, so there is one exception. All of
these must hold:

- the evidence is exact;
- every package named in the error is itself an editable line in
  `requirements.txt`;
- a version requested in the error equals that line's pin, because another
  request may come from a different package. For the same reason, a resolver
  message that names a package without a version is refused, and so is a
  conflict whose details say that one package depends on another. pip prints
  such details for most conflicts, so most need complete metadata;
- every line read from the log that names a failing package was understood.
  `FailureEvidence.fully_named` records this and is false by default.
  Extraction may leave out a line it cannot read, such as pip's
  "Failed to build a b". pip's closing summary puts the names on the next
  line, so this check reads that line too, and refuses if it is missing or
  unreadable. The other rules still skip it. It is safe to ignore that only when the graph is
  complete. The log reader drops lines over its length limit, and those are
  not checked. pip also prints one line for each failed package.

Only the named lines are returned, and the result is still marked incomplete.
Anything else is refused as before. Inferred evidence stays refused when
metadata is incomplete. An example is a source build that fails while
preparing metadata, where the package is taken from the preceding
"Collecting" line and not named by the error itself.

## Day 15 profile constraints (25 Dec 2026)

`search_profile.py` limits the search to what applies on the probed target.
`generate_candidates` uses it. The v0.1 `repair` command and the file selector
are unchanged.

Profile check:

- A profile is used only if it was probed for the requested target, its
  observation matches, and every evidence record supports it. Otherwise it is
  refused before any index request. Before this, a profile of another CPU was
  used without a warning.
- There must be exactly one container probe record, as the probe writes it. The
  file selector reads the first one, so a second could disagree unnoticed. The
  record must itself hold the system, CPU and Python version that were
  observed, because a verdict alone proves nothing. It is read with the
  probe's own decoder, which refuses repeated keys.
- CPU aliases such as arm64 and aarch64 count as equal only in this check.
  Markers see the spelling recorded by the probe (`uname.machine`), as pip on
  the target would.
- Without a profile, every target fact is unknown. Candidates are still
  listed, but the batch is marked unverified and
  `CandidateBatch.for_execution()` raises `UnverifiedTarget`. The Day 17 search
  loop must take its candidates from that method.

Markers:

- `Marker.evaluate()` fills missing values from the machine it runs on, so it
  is not used. Each comparison goes through `evaluate_prepared()` with the
  target facts only. A missing fact raises an error there, which becomes
  "unknown".
- `sys_platform`, `os_name` and `platform_python_implementation` are not
  probed directly. They follow from a probed Linux system and a probed CPython.
- A comparison of two names, or of two quoted values, is undecided.
  `packaging` would read the second name as plain text.
- The graph keeps the original text of a marker that contains a backslash.
  `str(Marker)` does not restore escapes, so its text can mean something else
  when it is read again, or cannot be read at all.
- Unknown values follow three-valued logic: "true or unknown" is true, "false
  and unknown" is false, and anything else involving an unknown is unknown.
- A requirement that does not apply is dropped, with the packages needed only
  through it. An undecided requirement is kept, with everything reachable
  through it, and the batch records `markers` as not checked.
- Optional dependencies count only when a kept requirement asks for that
  extra. This covers extras requested by dependencies. Optional dependency
  groups are not supported, and a marker that uses them stays undecided.
- Marker evaluation counts against the time limit of `generate_candidates`,
  which is checked before each new evaluation.

`build_graph` does not resolve anything. It expands the versions and metadata
its caller supplies, and it does not know which environment they came from.
Nothing in `src/` calls it yet. If the metadata was collected on another
machine, packages needed only on the target may be missing. Every batch
therefore records `target_only_packages` as not checked. Resolving on the
target is outside Day 15.

`repair_targets` should receive the graph returned by `apply_facts`.
Otherwise a line can be blamed for a requirement that does not apply on the
target.

## Day 16 scoring and candidate queue (25 Dec 2026)

`search_score.py` gives each candidate a cost and returns the cheapest first.
A cost only orders candidates. It never drops one or calls one compatible.

Cost = weight x part, added up. The weights are provisional until the pilot:

| Part | Added up over the edits | Weight |
|---|---|---|
| Edits | 1 for each changed package | 1 |
| Install | 1 for each edit without a known matching wheel | 3/5 |
| Distance | a value from 0 up to, not including, 1 | 2/5 |
| Risk | 1 for each edit to an older version | 1/10 |

- Distance looks at the first version part that differs. An epoch change gives
  at least 1/2, a major change 1/4 to 1/2, a minor change 1/8 to 1/4 and a
  patch 1/16 to 1/8. The order is the same as the selector's nearest-first
  order among candidates with the same wheel status, when risk is not counted.
- With these weights every single-package wheel comes before every
  single-package source build. Risk prefers a slightly further upgrade: with
  the same wheel status, an upgrade comes first if its distance is less than
  1/4 above the downgrade's. From 2.0.5, version 3.0.5 is tried before 2.0.4.
  From 2.5.1, version 2.5.0 is tried before 3.0.0.
- Within an epoch one edit costs less than 1.9, and two or more edits cost at
  least 2, so a single edit always comes first. An epoch change can bring one
  edit close to 2.1, above two tiny edits. This is intended: a new epoch means
  the version numbering itself changed, so the distance says little.
- Between larger states, fewer edits do not always come first. Three small
  wheel upgrades (3.075) cost less than two source builds (3.3).
- Costs are exact fractions. The queue receives them multiplied by a fixed
  factor that makes them whole numbers, so nothing is rounded. Weights must be
  fractions whose two terms are at most 1,000,000, so that every cost can be
  written out. A float is refused.
- Equal costs are ordered by the state key: package names, then the new
  constraints, compared as text ("==2.10" before "==2.9"). The order of arrival
  never matters.
- Each score holds its parts and weights, and `Score.record()` writes them as
  exact text for reports.
- Only changes between plain stable pins can be scored. Anything else raises.

Wheel status is `wheel`, `source` or `unknown`. It is unknown whenever the libc
or exact Python version is not known, even if a wheel seems to match. The
selector uses the recorded Python patch number, or 0 if it is missing, and an
unknown libc hides wheels that need one. So a match, or a missing match, is not
certain. Unknown costs the same as a source build and keeps its label. The rule
name of a candidate is unchanged.

- Files listed under an equal version count for the pin, because pip accepts a
  2.1.0 wheel for `==2.1`.
- A prerelease Python such as 3.12.0rc1 is compared as 3.12.0 with a wheel's
  Python requirement. This is what pip does, although the version standard
  orders the prerelease lower. Checked with pip 25.0.1 on 25 Dec 2026: pip
  compares `sys.version_info[:3]`, and with 3.12.0rc1 it would install a wheel
  that requires `==3.12.0`.

`CandidateQueue` takes whole batches through `for_execution()`, so candidates
for an unverified target cannot be queued. A duplicate adds its origin (rule or
AI) to the waiting candidate. Origins never affect the cost. A duplicate can
settle an unknown wheel status, and then the waiting candidate moves. If
sources disagree, `source` wins. A duplicate of a popped candidate is only
counted. Duplicates that disagree on the current pin are refused with their
whole batch, because the cost depends on that pin and the state key leaves it
out. The caller should check proposed pins against the manifest first.

Order is by cost alone. Day 14 alternates between packages, and this order does
not, so one package's candidates can all come before the next package.
`first_positions()` reports where each package first appears, counting from 1.

For the Day 17 search loop:

- The queue and the search nodes need separate visited lists. `SearchNode`
  refuses a state that is already in its list, so sharing one would reject
  every queued candidate. `CandidateQueue` therefore owns its list.
- A full queue raises `CapacityExceeded` and leaves the queue unchanged. The
  loop must catch this and end with `Termination.RESOURCE_LIMIT` and a recorded
  reason. The limit counts every state ever queued, so popping frees no room.
- The run limit must allow for reaching a second package. A package has at most
  3 candidates, so in one batch the second package appears by position 4 and
  the last of n packages by position 3(n - 1) + 1, which is 22 for 8 packages.
- Do not pass proposals through `merge_candidates` first. It keeps only the
  first origin.

## Day 17 bounded search loop (25 Dec 2026)

`search_loop.py` connects the search parts. After the baseline install fails, it
finds the package to edit, queues candidates and runs the cheapest. A candidate
that passes runs again in a second clean container. If the install fails on
another package, an edit of that package is added to the current edits and
queued. A package already edited on the path is not edited again.
`repair_project(search=...)` turns the loop on. No command uses it before Day 18.

The loop is shared by the rule, AI and hybrid strategies, which only propose
candidates. The limits are the same for all of them and saved with each result:

| Limit | Value |
|---|---|
| Candidates generated, whole search | 24, of which the first batch can use 18 |
| Normal runs | 8 |
| Extra runs, only for two or more edited packages | 2 |
| Second checks | 2 |
| Packages edited together | 3 |
| Time | 600 seconds, or the job's own limit |

- The baseline run counts towards the time but not towards any run limit.
- Second checks have their own limit, so a repair found on the last extra run
  still gets one. The second of them pays for a later candidate after an
  unstable one. If none is left, the result is `passed_once`, not verified.
- If time runs out, the result is `timeout`, with the runs used of each type.
  A candidate that passed once is then named as not verified.

Why there are extra runs: one edit costs less than 1.9 and two edits at least 2,
unless a version moves to another epoch, so every one-edit candidate comes
first. With 8 or more of them queued, 8 runs never reached a two-edit repair. A
simulation with the real queue and costs, but without real installs, gave these
run numbers for the repair:

| Situation | 8 runs | 8 + 2 extra | 2 of the 8 reserved | Every third run | Follow-up first |
|---|---|---|---|---|---|
| 9 queued, first package needs a second edit | never | 9 | 7 | 3 | 2 |
| 9 queued, third package needs a second edit | never | 9 | 7 | 6 | 4 |
| 9 queued, the 8th one-edit candidate works | 8 | 8 | never | never | never |
| One package named, then a second | 4 | 4 | 4 | 3 | 2 |
| One package, its 3rd candidate works | 3 | 3 | 3 | 4 | 5 |

Order and weights are unchanged. After the normal runs only two multi-package
candidates are tried, so a repair can still be missed.

An oracle rejection ends the search with `rejected_by_oracle`, also in the second
check or after the time limit. This is stricter than Revision 4, which stops only on a verified
candidate, exhaustion, cancellation, timeout or a resource limit. Going on would
let the hidden oracle choose the repair. A failure of the project's own visible
tests is not an oracle failure, and the next candidate is tried.

Without a supplied oracle, two clean runs give `limited_validation`. The
project's own tests do not count as an oracle here.

A run counts for the oracle only if it reports that it reached it.
A supplied oracle without a command to run checks nothing, so the run is
unavailable. This also applies to the present method, which called it verified.

A finished run keeps its result when cleaning up its container ends after the
limit. A late oracle rejection still ends the search as rejected, and a failed
second check stays unstable. Nothing is verified after the limit. The present
method still reports such a run as out of time.

Logs are untrusted. The end of the output, at most 256 KiB for both streams
together with standard error kept first and no partial line, is read while it is in
memory. Only bounded, redacted requirements are kept, with the SHA-256 and size
of the output read and whether the cap was reached. A cut log is not trusted
to name every package, so without dependency data it gives no edit.

If pip gives up on its index, it prints the same error as for a missing version.
The loop reports `infrastructure_unavailable` only if pip's last retry, or its
certificate error, names the same package as the missing version. The attempt is
then recorded as unavailable too. An HTTP 503 from the index leaves no trace in
pip's output (checked with pip 25.0.1), so that case is seen only if our own
index request fails too. A last retry that succeeds with an empty page or a 404
gives the same output and exit code as one that fails (checked with pip 25.0.1
on localhost), so it is also reported as unavailable. Only pip's own lines
count, because a build script can print anything. An index that fails while pip
installs build dependencies is therefore not recognised.

A failure that names more than 8 packages gives no follow-up edit, but the
waiting candidates still run. Once no candidate can be generated, the index is
not asked again. A search that ends at the time limit or later is a `timeout`,
whatever happened last, except after an oracle rejection or a cancellation.
Interrupted runs are counted and named in the reason. If at least one other
candidate really failed and none is left, the ending is `exhausted`.

For Day 18:

- Switch the `repair` command to the search. Add the fallback to the present
  method for lines the search cannot edit (extras, markers, comments, a byte order mark),
  and record which method made each repair. Only repairs by the search count towards G2.
- Decide how the command reports `limited_validation`. The present method calls
  an install-only repair verified.
- Count a repair only if the job published it. If time runs out while publishing,
  the job is unavailable although its saved search says `verified`.
- Run the full suite after the switch and before the live runs.
- Record run times before proposing any change to the 600 seconds.
- Record each package's own failure log and repeat the offline check of the G2
  cases. Swapped-name logs are synthetic and do not count towards G2.

Before AI proposals (Day 19): decide how the loop ends if a strategy raises an
unexpected error without saving its raw text, which could hold a key. Also treat
`2.1` and `2.1.0` as one version so that they do not use two runs.

## Day 18 search in the repair command, part 1 (25 Dec 2026)

`reproproof repair` now uses the bounded search with the Day 17 limits. The
version is 0.2.0. It is not tagged or released until G2 passes. The tagged
commit may differ from the commit tested live only in evidence and docs.

Limited validation:

- The search still returns `limited_validation` without a supplied oracle.
  Only the publishing step changed: such a repair is now published.
- It is labelled in the command output, `report.json`, `report.html`, `logs.txt`
  and `RUN.txt`. `repair_validation` in `report.json` is `full` only if a supplied
  oracle passed in both clean runs, and `limited` otherwise.
- **Temporary limit of report format v1:** these repairs still say
  `verified: true`, because v1 requires it for every published repair. This
  loosens the user's Day 17 condition 5 ("report limited validation, not a full
  verified repair"). No count may rely on `verified` alone.
- **Task before the Day 31 comparison:** correct `verified` for limited repairs.
  This needs a new report format version.

The report has four new optional fields: `repair_method` (`search` or
`single-pass`), `repair_validation`, `search` (the search's own record) and
`fallback`. Older reports without them stay valid.

The older single-pass method is used only if the search ended `unsupported`
before it generated or ran a candidate. The log must be complete, must not be a
conflict, and must exactly name one package, which has one `==` pin in
`requirements.txt`. The 600 seconds are shared. It applies in five cases:

- the pin's line has extras, a marker or a comment, or the file starts with a
  byte order mark;
- the pin's line is plain, and another line is one the search cannot read. The
  `fallback` record holds the number and type of each such line, never its text.

For the last case, there is no edit if an unreadable line, or a file included
with `-r` or `-c`, also names the package. Included files are read only inside
the project, to a depth of 8 and at most 64 files. A file that is missing, too
large, a link or outside the project is recorded by line number as unchecked. A file
that can be read but not decoded stops the edit. The file must have the same
lines for pip and for our manifest reader. pip splits, joins and cuts lines by its
own rules, so there is no edit if any line differs, or if a `# coding:` comment
changes the text that pip reads (the search refuses that too). Unreadable lines
must have a plain form: no quotes, shortened options, or option values that look
like options. The same holds for included files, which are decoded by pip's
rules. If one line names several files, pip reads only the first `-r`, or else the
first `-c`, and so does the check. Any credential-like
text or URL query stops the repair, also if split over two lines. About 145,000
random sets of files, some in other encodings, were compared with pip 25.0.1's own parser, without a missed package or
included file.

After the third Codex review a stricter rule was added, because matching pip case by
case kept missing something. For the last case, `requirements.txt` and every included
file that is read must follow it, or there is no edit:

- outside comments, only printable ASCII, spaces and tabs;
- no `${NAME}` variable outside comments, and no line that ends in a backslash;
- anywhere, also in comments, no other character at which pip ends a line than LF or
  CRLF. This part holds for all five cases and for the search itself. pip uses `str.splitlines()`, which also
  ends lines at a lone CR, vertical tab, form feed, U+001C to U+001E, U+0085, U+2028
  and U+2029.

Tests compare each rule with what pip itself reads. The older method could repair
some of these files, so this is a loss. The main one: a file made by
`pip-compile --generate-hashes` ends its lines in backslashes, so it gets no repair.

**Known limit:** the report leaves out invisible characters, such as a no-break space
in a comment, although the repaired file in the archive is correct. This is older than
Day 18: `clean_text` protects reports from hidden characters. G1 and G2 compare the
report with the archive, so they refuse such a repair. Task: fix this before the API
work on Day 53.

**Known limit:** every repair report holds the whole edited manifest, because the
frozen v1 contract requires `replacement`. So the text of an unreadable line is
still in `report.json` and `report.html`. A token hidden in a URL's path under no
known name cannot be recognised, and would be shown there. This was so before.

The clean runs install the whole file, so unreadable lines are tested too.

**This is a temporary gap in the search.** Follow-up task: let the search skip
unrelated lines it cannot read. Until then, repairs made by the fallback do not
count towards G2, and must not count as rule search results in the Day 31
comparison. Check `repair_method`.

What the present behaviour is, and stays:

- **Other package index:** pip uses the index set in the file, but the versions
  come from PyPI only. A version that is missing from the other index fails its
  clean run and is not published. Another index can also have a different file
  under the same version. The report names the line as `package index`.
- **Byte order mark:** the report does not accept this character in a diff. The
  repair runs, but the job ends `unavailable` and publishes nothing.
- **`pyproject.toml`:** the older method refuses it as well, so there is no
  fallback for it. This corrects the Day 18 plan.
- A file that mixes LF and CRLF line endings is refused by the search. The older
  method could repair it. It is not one of the approved cases, so this is a loss.

G2 tools: `scripts/run_g2_acceptance.py` (live, run by the user) and
`scripts/check_g2_signoff.py` (offline, also in CI). They reuse the G1 code, whose
own behaviour is unchanged. A repair counts only if the search made it, the
supplied oracle passed in its last two clean runs, the recorded patch equals the
published one, every limit was kept, and no AI call was allowed. Each repair case
also needs an earlier live record of a rejected known bad change: exit code 1, a
failure class and a confirmed cleanup. More than 18 candidates are possible only after
a first run whose failed install clearly names a package it did not edit yet, while
fewer than three packages were edited. There are never more than 24. Each run must
agree with the job's own attempt. Every attempt, also the baseline and the controls,
needs an exit code that fits: 0 if it passed, none if it was stopped, and otherwise a
real failure. `infrastructure_exit` in `repair.py` decides that for the command and
for G2, so Docker's own codes such as 125 never count as a failed install. The order, labels and counts of the runs must
be possible, and the recorded patch is made again from the original and published files. The unrepairable
case allows no edits, so its search ends before asking the index: it shows a
correct refusal, but it is a weak test of the search.

**What G2 proves:** the evidence is consistent and complete. It cannot prove that the
evidence was not forged. A finding that needs evidence edited on purpose, with its
checksums calculated again, is recorded here as a known limit and does not block. A
finding that a real file, log, command, crash, half-written file or older tool version
can cause always blocks.

The real psutil and ormsgpack failure logs (recorded by the user on 25 Dec 2026)
gave the same classification, packages and candidates as the synthetic ones.
They are in `tests/fixtures/classifier` as `real-wheel-only-3.log` and `-4.log`.

**G2 passed on 25 December 2026.** The five live jobs took between 9.6 and 72.8
seconds, so the limit of 600 seconds stays. See `docs/gates/g2.md`.

Kept on purpose after the first Codex review:

- **A stopped oracle or second check ends the search.** A time-out while a
  candidate installs is recorded, and the next one is tried. If the oracle or the
  second check is stopped, the search ends `infrastructure_unavailable`, as decided
  on Day 17. Nothing wrong is published, but another candidate is not tried.
- **`--total-timeout`** may be set above 600 seconds, as before. The default is 600,
  and the search and the fallback share the time that is set. The report records
  it. G2 accepts only the default limits.

A full trace no longer hides a finished result. It ends the search only before a
run.

## Day 19: AI provider contract (26 December 2026)

- **One contract, no provider library.** `ai_provider.py` holds the format and all the rules.
  Adapters only translate and must pass `tests/provider_kit.py`. Details, sources and what
  does not fit: `docs/ai-provider-contract.md`.
- **Hard limits, from the 13 December decision above.** 8 requests and 30,000 tokens for each
  job, and the plan's 10 tool calls, the same for AI and hybrid search. For 144 AI jobs that
  is at most 1,152 requests and 4.32 million tokens. The averages of 5 requests and 12,000
  tokens stay targets. Recheck against the free quotas on Day 31.
- **Reserve first.** Estimated input plus maximum output is counted before sending. Without
  usable numbers the full reservation stays counted, also after a failure.
- **The answering model must be the requested one.** Otherwise the reply is refused, but its
  usage counts.
- **Call IDs are unique in the whole job.** A reply that repeats one is refused.
- **Strict JSON.** Adapters decode replies with `read_json`, because ordinary decoders drop
  repeated argument names.
- **Provider-only data** stays with its message or call, goes back unchanged and only to the
  same provider, and does not show in logs. The credential check does not touch it.
- **Split keys are only partly detected.** A pattern cannot find every way to cut a key into
  pieces. The main protection is that our tools never handle keys. A further way of splitting
  a key is a known limit. A complete key in one piece that gets through is a defect,
  with the one exception below.
- **Known limit of the credential patterns.** Credentials are found only in the forms that the frozen patterns know. A key is found only as a
  whole word: a letter, digit or underscore directly before or after it can hide it. Passwords
  written in other forms, such as `api_key=` or `--password`, are missed. The Day 20 exact-value
  search closes this only for the user's own configured keys. The same limit already applies to the
  shared rules on main, so it affects logs and reports too, not only the AI contract. The full
  table is in `docs/ai-provider-contract.md`, and tests named `test_known_limit_...` hold it.
- **No search inside words.** Three versions of an extra search inside words were tried on
  26 December 2026 and dropped, because each one refused realistic package names:
  `task-proj-requirements-generator`, then 78 of 540 names with versions and capitals, then
  `pygsk_` + `RenderingBenchmarkTools-1.2.3-py3-none-any.whl`. A key shape and a name can look the
  same.
- **`possible_keys`** in the record of each request lists where something was hidden or refused
  as a possible credential, and never the text. A wrongly refused package name is then visible.
  The table of all fields is in `docs/ai-provider-contract.md`. A missing place is a known
  limit, not a defect, if no key is shown or sent. One such case: a complete key in one call
  and a split key over other calls lists only the first.
- **A password in one tool result can also hide a neighbouring result**, because the results of
  one message are checked together. This errs on the safe side and is accepted.
- **First Day 20 task, before any real AI call: exact key values.** Once keys are loaded, also
  search the joined and decoded text of each request for their exact values. The search must
  find them anywhere, including inside words and across joined pieces. Never log or save those
  values. Test this with made-up keys only.
- **Rule for Days 20 to 22:** send only made-up text or our own approved test cases to a real AI
  provider, until the user has decided about the other password forms.
- **Before Day 23, decide on common password forms** such as `api_key=`, `dbpassword=` and
  `--password`. The patterns are frozen, so this needs a separate proposal to the user first,
  with a trial on real pip logs and package names that shows what would be wrongly hidden.
- **Day 23:** remove color codes from logs before they become tool results. Not built yet.
- **Day 20 gate:** prove that each key cannot be charged before its first real call. An
  approved model name alone is not proof.

## Day 20: Gemini and Groq adapters (26 December 2026)

- **The user's own keys are refused, not hidden.** A key in a request means that there is a bug,
  so the whole request is refused. The same holds for provider-only data, which is never
  altered. A reply or error with a key is dropped completely. The only allowed place for a key
  is the header of its own request. Details: `docs/ai-provider-contract.md`.
- **The place of the key file is a setting of the command** and is never written into the
  repository. A key file inside any repository is refused.
- **No new dependency.** Requests go through Python's own HTTPS client, because the provider
  libraries retry, read settings from the environment and drop repeated argument names.
- **Gemini `generateContent`**, not the Interactions API: supported, without an end date in the
  docs of 26 December 2026.
- **Groq is the backup, not the fixed evaluation model.** It is suitable for failover. Its free
  limits (10 requests a minute, 100 a day, 8,000 tokens a minute, 200,000 a day in the docs of
  26 December 2026) look too small for 144 evaluation jobs. Recheck both providers on Day 31.
- **A request above the provider's tokens per minute is refused before sending**, because waiting
  cannot help. Waiting and switching come on Day 22.
- **Google may use free-tier prompts and replies** to improve its products, and people may read
  them (Gemini API terms, effective 23 March 2026). The terms ask users not to send sensitive,
  confidential or personal information, and allow only paid services for users in the EEA,
  Switzerland and the United Kingdom.
- **Task, before any user project goes to an AI provider:** tell users this and let them decide.
  Until then the rule for Days 20 to 22 above applies.
- **Two live runs on 26 December 2026.** Each sent two made-up requests to each provider, and all
  were accepted. The first used older reply-reading code. The second used the final product code,
  and its record holds the fingerprint. Both answered with the requested model name. Groq's daily limit for this account is 100 requests.
  Results: `docs/ai-provider-contract.md`.
- **A refused reply keeps its reported usage**, also when its content is badly built or the
  provider blames our request. An adapter returns such a reply with a `Finish` value, and does
  not raise, because an error carries no numbers.
- **Three late fixes that Codex did not review.** They came after the third and last Codex
  review. Our read-only reviewer checked them, and the user approved a commit without a fourth
  Codex review on 26 December 2026, after a second clean live run:
  1. `MISSING_THOUGHT_SIGNATURE` always gives `invalid_request`, whatever else the reply holds.
  2. Only `null` counts as an empty field. `false`, `0` and other wrong types refuse the reply,
     for Gemini and for Groq.
  3. A Gemini `thought` that is not true, false or null refuses the reply. Before, hidden
     thinking marked with the text "true" was taken for the answer.
- **Known limit:** a reply that was cut off or blocked can keep the outcome `truncated` or
  `refused` although a text in it has the wrong type. It is never used or retried, and its
  usage counts.
- **Neither key can be charged.** The user checked both account pages on 26 December 2026: no
  billing account on the Gemini project, and the Free plan without a payment method at Groq.
- **The Gemini limits are updated at the start of Day 21**, not here. They are product code, and
  the committed product code must match the fingerprint of the second live run. Until then the
  settings hold the numbers of 11 December. The user approved this on 26 December 2026.
- **A gap in `possible_keys` alone does not block.** Any way for the user's own key to be sent in
  request text, shown or saved does.

## Day 21: OpenRouter (26 December 2026)

- **One fixed OpenRouter model.** The plan names `openrouter/free`. That router picks a random free
  model for each request, so a job could change models between two steps, and the check of the
  answering model could never pass. We use `nvidia/nemotron-3.5-super-vl:free`, which made a
  valid tool call in our probe of 11 December. Free models can be withdrawn at any time.
  A missing model gives `model_unavailable`, never a switch to another one.
- **Only NVIDIA may answer**, at a highest price of zero and without plugins. Another
  company would have other rules for the text.
- **A reply that reports a cost is refused** as `payment_required`, before every other check.
  Day 22 must stop the whole job then, not only switch the provider.
- **A dated or otherwise different model name is refused.** The user decides if this ever happens.
- **What NVIDIA does with the text.** The model's page (read on 26 December 2026) says that
  use is logged for security and to improve NVIDIA's products and services, and asks for no
  confidential information or personal data. An earlier plan of this day wrongly said that the
  page had no such statement.
- **The task to warn users now covers Google and NVIDIA.** Before any user project goes to an AI
  provider, tell users about both and let them decide.
- **The privacy setting of the OpenRouter account stays the user's choice.** If the model is
  reported as missing, the live script names the page and asks the user to change nothing yet.
- **Local models are dropped, at the user's request.** The project uses only free online models
  with API keys: `gemini-3.5-flash-lite`, `openai/gpt-oss-120b` at Groq, and
  `nvidia/nemotron-3.5-super-vl:free` at OpenRouter. Revision 4 treats local models as
  optional, and gate G3 needs only two independent online providers.
- **If no online provider is available,** automatic mode uses the rule-based search, and AI-only
  or hybrid research runs record "unavailable". This is built on its planned day, not now.
- **The OpenRouter key is optional.** Only a run with OpenRouter needs it. If its line is in the
  file, the key is always loaded and searched for, and a bad value stops the run. A misspelled
  name stops the run too, because that key would not be searched for. Other lines are
  reported by number only, because their text could be a secret.
- **Two findings of the independent review changed what is refused.** Usage that is not an object
  counts as a cost, and a cost in an error gives `payment_required`. A 400 with "not a valid
  model" gives `model_unavailable`.
- **Six findings of the first Codex check were fixed.** The payment settings are built anew for each
  request. An error inside a reply with HTTP 200 keeps its type if a second try cannot help, and
  a cost is found anywhere inside an error. A reply or error that names another company than NVIDIA
  is refused as `model_mismatch`. Two Google keys on one line are refused. A live run without
  the optional OpenRouter key passes if the other providers pass. A 503 is shown as a
  possible short failure, not as a withdrawn model.
- **Four findings of the second Codex check were fixed with one shared check.** It lists every failure
  in a reply, at any depth and in JSON kept as text, and reports the most serious one. So no other error can
  hide a cost, a 402 or another company. An adapter can now attach the reported tokens to a `ProviderError`, and
  `complete()` counts them. `complete()` raises its own error without them.
- **The third and last Codex check had four findings. Codex did not review what was done about them.**
  The user approved four fixes on 26 December 2026. An independent review of the project checked them
  instead. Three fixes stay, and the first one was undone.
  1. Conflicting token numbers in one failed reply: the fix missed different totals in different
     fields. By the user's rule it was undone and not patched again, so the finding is a known limit
     in `docs/ai-provider-contract.md`. It affects only the token record, not a cost or a key.
  2. JSON that was encoded as a text several times is read up to a fixed limit of rounds, texts and
     letters. Beyond it, the reply is refused without a retry.
  3. The token numbers of every reply are searched for the user's own keys.
  4. The reply is released before an error is raised, so the traceback cannot reach it.
- **The live run of 26 December 2026 passed with all three providers** on the final product code. The
  results are in `docs/ai-provider-contract.md`.
- **The shared checks stay unchanged,** and the OpenRouter adapter passes them.
- **The Gemini limits have the date of 26 December.** The numbers did not change.
- **Changes in existing tests** are only the lists of providers and models, and places that
  meant "Gemini or Groq".

## Day 22: waiting, one retry and switching (27 December 2026)

- **A job never goes back to a provider that it has left** (approved). Gemini can refuse tool calls
  without its own signature, and Google's placeholder for them is only a last resort.
- **A withdrawn model may lead to the next approved provider** (approved). Inside each provider a missing
  model still never becomes another one.
- **A reply from another model or company stops the job** (approved), so that the user sees it.
- **OpenRouter's input estimate gets 200 tokens or 10%, whichever is more** (approved). In the live run of Day 21
  it was 68 tokens too low, for an unknown reason.
- **A retry must leave enough requests and tokens for one request to the next usable provider.** Two
  timeouts with full reservations could otherwise use up what the switch needs.
- **The circuit breaker is in memory and shared by all jobs of one run.** It never causes a switch in the
  fixed-model mode. A timeout or a broken reply does not trip it.
- **Added beyond the approved list, because it only sends less:** after a payment demand or an own key in a
  reply, no later job of the same run asks that provider. In the switching mode such a job stops, so
  that another provider cannot hide the problem.
- **Every job in the switching mode is left out of the comparison,** also if it did not switch. In the
  fixed-model mode `comparison` says whether a job is counted, unavailable, stopped or interrupted.
- **If no provider is left, the job ends with `ai_unavailable`** and the reasons. The fallback to the
  rule-based search is not built yet.
- **No existing test and no frozen contract was changed.** `LiveProvider` got a `send` method that only
  raises, so that the type is complete.
- **The first Codex check had six findings, and all were fixed.** The time and the circuit breaker are checked
  again directly before sending. Late replies, and replies that bring the job above its token limit, are not used, but
  counted. If only the job's own budget or time prevents the retry in the fixed-model mode, the job is counted
  and not "unavailable". Both live scripts show no text that holds a loaded key. The test for a
  wrong request now reaches the failover code.
- **The second Codex check had six findings, and all were fixed.** A key that equals a part of the address or
  of the fixed headers is refused before sending. In the switching mode a payment demand comes before every
  other reason, and it always stays the stored reason. A failed reply above the token limit ends the job as `budget_used_up`. Only a
  request without any answer can count as the job's own timeout. The caller's own guard is kept.
  The independent review added that a job never switches away from a payment demand that another job received
  meanwhile, and that a broken guard is not a failure of the provider.
- **The third and last Codex check had four findings. All four were fixed, but Codex did not review these fixes.**
  The user approved this on 27 December 2026. An independent review of the project checked them instead.
  1. A payment demand counts as soon as the status 402 arrives, even if the rest is missing, cut off or
     unreadable. By the user's condition, no parallel job sends a new request after it, to any provider. Before,
     only the provider that asked for payment was left alone. The body of a 402 is no longer read, so
     tokens reported in it are not counted, and the full reservation is.
  2. The final reason `payment_required` is never replaced by later news about another provider.
  3. A refusal by the caller ends the job at once as `held_back_by_caller`. It is not a failure of the
     provider and does not change the circuit breaker.
  4. Every line that is sent before the body is searched for the user's own keys, except the value of the key
     itself. The error names only the place.
- **401, 403 and 404 without the rest of the reply stay as they are** (the user's decision). The contract
  document says what happens.
- **Two gaps in the payment fix stay as known limits** (the user's decision of 27 December 2026, after the independent
  review). The product code was not changed for them.
  - A. A job that has passed its last check and is still connecting sends its request, even if another job
    receives a payment demand in that time. This needs parallel jobs, and Revision 4 plans one worker with one job
    at a time. The fix would be a second check after the connection. Even then the moment between that
    check and the first byte would remain.
  - B. A 402 whose first line is itself cut off is not seen. A fix would mean replacing part of Python's own
    reply reading, and that line nearly always arrives whole.
- **AI jobs run one at a time until gap A is fixed.** If parallel jobs are ever added, also for the API on Day 53 or
  for the comparison runs, gap A must be fixed first.
- **One 402 stops every provider for the rest of the run.** The user confirmed this. A server runs for a long
  time, so Day 53 needs a safe way for the user to clear this stop after checking the accounts.
- **Tokens reported inside a 402 reply are not counted.** The user accepted this, because the full
  reservation is kept.
- **The live run of 26 December 2026 (UTC) passed** on the final product code: two rounds, four real requests. The user
  checked before it that none of the three accounts can be charged. Results: `docs/ai-provider-contract.md`.

## Day 23, part 1: hiding rules for AI text

- **New rules hide more kinds of passwords and keys, only in text to and from an AI provider** (approved). They are in
  `ai_hiding.py`. The frozen file, the shared rules, logs, reports and repairs are unchanged.
- **`api_key=...` in our own reports and logs is a known gap** (the user's decision of 27 December 2026).
- **A version stays visible only if the whole value is one, and after a space only seven placeholder words do** (approved).
- **The user's list of known key formats was extended** (approved): plain `sk-`, more GitHub and AWS formats, PyPI, npm, Hugging
  Face, GitLab, PGP blocks and other `Authorization` forms.
- **A long key is hidden to its last letter** (the user's condition). The frozen patterns missed a key with more letters
  after it, or left its end visible. The AI rules therefore repeat the nine older key shapes with an open end.
- **A tool call that holds the marker `[redacted]` is refused** (approved). Tool calls are refused or accepted, but never altered.
- **The one retry after an invalid reply adds one of three fixed sentences to the system text** (the user's condition). It
  counts as input tokens. If it does not fit into the limits, the same request goes out again without it.
- **The independent review found two defects, and both were fixed.** The new rules ran before the older ones and could
  cut a text such as `api_key: Bearer ...`, so that the rest became visible. Now all rules search the original text.
  The longer retry could also cost a job its retry when tokens were short. Now the retry then goes out without the reason.
- **The first Codex check had five findings, and all were fixed.** A version, placeholder or Cargo object stays visible
  only if nothing else belongs to the value. Nested lists and objects are hidden as a whole, which a small scanner does.
  A call ID with the marker refuses the reply. The reason for the retry is added after hiding. The search over very
  many short pieces is fast again (for 32,768 pieces of one sign 0.6 seconds, 0.3 before Day 23; for
  distinct words 2.9 seconds, 1.7 before).
- **The second Codex check had six findings, and all were fixed.** A quote inside a list is matched by its backslashes, so a
  bracket inside a quoted JSON or Python text never ends the list. The exceptions are exact patterns now: the same quote on both
  sides, a comma between features, and only the listed placeholders. The old pattern for features could take
  minutes for a short text. The retry goes out without its reason if the fixed words equal an own key.
  Call IDs of five signs such as `pwd=x` are checked. A request accepts only the three fixed reasons.
- **The third Codex check had five findings: two were fixed and three are known limits (the user's decisions).**
  Codex did not review the two fixes. (1) Before the retry with a reason, the text is searched for own keys again
  after hiding. The last check before sending is unchanged. (2) All lists of a text are found in one reading, so that long
  runs of backslashes are no longer slow (7 seconds before, now 0.06). Known limits: one quote too many after an
  allowed word or version, a Cargo field that is named twice, and error lines that are hidden after `Unexpected token: (`.
- **An exception for `Unexpected token:` was tried and removed.** It should have kept the error lines after such a message visible. The
  independent review found that it showed the values of `Unexpected token: api_key=[` on the next lines, and that it was
  slow for many closed lists in one line. The user approved one repair, and a rule: remove the exception if it shows
  another value. A comparison before the final checks found one (`token:{`, then `Unexpected token:(} value`). So it is gone.
- **A comparison after the third Codex check found a password that `main` hid and this branch showed.** The shared rules
  run one after another, so that hiding `token:Authorization:Bearer` brings a second `Authorization:Bearer` to light. The new
  search looked only at the original text. The user approved the fix: everything that the shared rules hide step by step
  is matched back to its place in the original text and hidden too, only in addition. Codex did not review it.
  560,000 random texts, also split ones and tool arguments, then showed nothing that `main` hides. 223 real logs and
  package descriptions did not change. The cleaning takes about 10 to 20% longer.
- **Every rule for AI text was timed on hostile texts of the largest size** (the user's condition). None of the
  existing rules is slow. A first draft of the rule for `sk-` needed 84 seconds and was replaced.
- **Only tests named `test_known_limit_...` were changed,** where the credential is now caught: letters after a key, and
  `api_key=`, `dbpassword=`, `passwords=` and `--password x`. New rows show the gaps that remain.

## Day 23: API keys in project files

- **Until now, an API key inside a project file could reach a container.** The project copy is mounted in every
  container, and only names such as `.env` were left out. A key in `keys.txt` or `config/settings.py` was
  there during all runs, and an install has internet access. Only the check at the end refused the project, when the ZIP was made.
  Environment variables, command lines, build settings and other folders were safe before, and a test shows it now.
- **The project copy is searched before the first container starts** (approved). `key_guard.py` searches every copied file for
  the known key formats, and for a value that looks real next to a name such as `GROQ_API_KEY`. The job then ends with exit code 2.
  No container starts and no output is written. The message names the file, never the key. `repair_project` searches too,
  unless the hash shows that the same tree was already searched, so that a direct call is also safe. The check at the end stays and uses the same search too.
- **The formats come from `ai_hiding.py`.** Its other rules stay only for AI text. They would refuse harmless code.
- **Placeholders are allowed.** Filler words, repeated signs and rows such as `123456` are taken out. Something that
  is still 12 letters long looks real. The check at the end still refuses more of them, as before.
- **Loaded AI keys are searched for exactly,** also wrapped over lines and in base64, if `JobService` gets `own_keys`. A key file inside
  the project folder is refused if `load_keys` gets `project`. Nothing in the repair command loads AI keys yet, so Day 24 must
  pass both. The system compares the folders, which covers links, letter case and other spellings of a Windows path.
- **A key is also found directly after a letter,** as in colored logs and database rows. The independent review found that the
  first version missed this. The rules for AI text still need a separator there. Short starts such as `sk-` need more after a letter,
  digit or `_`, because of names such as `flask-ant-design`. A plain `sk-` key of only hex signs is missed there.
- **OpenAI service and admin keys have their own rule here.** The rule for AI text misses about 40% of them, because a `-` can stand
  near their start. The third independent review found this. The rule for AI text is not changed yet.
- **The first Codex check had nine findings, and all were fixed.** (1, 2, 8) After a letter, a key must look like chance instead of having one
  long part. (3) Text that only looks like a key no longer hides one behind it. (4) Loaded keys are found in wrapped UTF-16 JSON.
  (5) The files and commands of a supplied validation are searched too. (6) The check at the end also searches names and loaded keys.
  (7) An error during copying no longer shows a key in a file name. (9) A tree is searched once, and slow inputs are about 15 times faster.
- **An AWS key directly after a capital letter needs a digit in its number.** Tables of words in capitals hold `AKIA` too. About 4% are missed there.
- **Other small limits.** Fewer than 1% of random `sk-` keys look too much like words and are missed. `sk-svcacct-` and `sk-admin-` keys
  without capital letters are missed. Rare names in capitals such as `EURASIA2026REGIONALSALESREPORT` are refused by mistake.
  A file made on purpose can take about 5 seconds for each 8 MB.
- **An error while copying is also searched in its cause.** The system's own error for a locked file holds the path of the file.
- **The second and last Codex check had four findings, and all were fixed.** (1) A start such as `AKIAKIA...` no longer hides the key in
  it. (2) The second search is skipped only for the same tree and the same loaded keys, and names are always searched. (3) A program can
  print a key that is not in the project as a whole. `hide_keys` hides such lines in `report.json`, `logs.txt`, `report.html` and the output
  of `scripts/repair_python.py`. It knows the formats of this check and the loaded keys, but not passwords. (4) Names and messages are
  also searched without color codes and invisible characters.
- **`repair_project` returns its logs unchanged.** Whoever calls it directly has to use `hide_keys` before printing or saving them.
- **`.git` is not copied,** at any depth. A bare copy of a repository with another name is copied. Its old commits are packed.
- **Packed files are not opened** (ZIP, wheel, Office, Python zipapps, gzip, PDF, Git objects). They do not stop a job, because many
  harmless projects have them, but the reason in the result names them. A file above 8 MiB stops the job, as before.
- **What can still get in:** secrets of a kind that the rules do not know, a known key inside a packed file or a picture, a key that is
  split or written in another way (unless it is a loaded key that is only wrapped or in base64), and passwords,
  `Bearer` values, private keys and web addresses with a password outside the requirements files. The check at the end refuses these last ones,
  but only after the runs. Existing tests expect that, so changing it needs the user's OK.

## Day 23, part 2: tools for the AI

- **Five tools** (approved): read the failure, read the target, list dependencies, list versions, suggest a fix. They are in
  `ai_tools.py`. The agent loop, the CLI and real AI calls are not part of this day.
- **`suggest_fix` uses the version selector and the requirement check of the rule-based search**, so there is no second set of rules.
  A test compares both on 300 random package indexes.
- **The AI may change every plain pin that is allowed, not only the packages that the failure names.** `list_dependencies` marks
  the named ones. The rule-based search changes only those.
  The user decided on 27 Dec 2026 to keep this wider choice. Day 24 saves for each suggestion whether the failure named the package,
  and whether the rule-based search could have tried that version. Day 31 gives both searches the same number of tries and reports
  separately the fixes that only the wider choice made possible.
- **Order for the log** (the user's condition): remove color codes, hide secrets, shorten.
- **The whole log is hidden before the tool cuts it** (the user's decision on 27 Dec 2026). The tool first kept the last 256 KiB and hid only
  those. A key block whose BEGIN line was in the part before then showed its values. It now accepts 524,289 bytes, two full
  captured outputs and a newline, and refuses more.
- **The log is searched with and without its color codes** (approved on 27 Dec 2026), and what either search finds is hidden. After
  `password=<color>`, the search without codes took the name on the next line for the value and showed the real one.
- **After a color code, the rule for web addresses runs once for each address,** not at every code. It finds the same, and the slowest
  log then needs about 8 seconds instead of more than 12.
- **The tools search the original log for the user's own keys** (approved on 27 Dec 2026) and refuse to work without the loaded keys. In a key that is
  wrapped over two lines, hiding can leave up to 15 letters and digits, too few for the search before sending.
- **Known limit: an own key in short pieces** (the user's decision on 27 Dec 2026). If a key is broken into pieces of 12 or fewer
  characters with other letters or digits between them, both searches can miss it: the one of the tools and the one before sending. An
  example with a made-up key, broken by a table:

      | gsk_MadeUp | text number 0 |
      | 7Qw2Er9Ty4 | text number 1 |
      | Ui6Op1As8D | text number 2 |

  The same happens with a time, a line number or a prefix such as `app-1 |` on each line. A key that is whole or only wrapped is found.
  Measured, not added: a search for two pieces of 8 characters of one key. It would miss only pieces of 1 to 7 characters. It refused
  none of 441 full-size logs of hashes and none of the recorded logs by mistake, and needed 0.06 seconds more. It can be added later.
- **Keeping keys out of the containers is the main protection. The searches of the log are a second one.** A log can hold a key only if the
  key was in a container, or if a program there made it up. `test_no_key_of_the_user_reaches_a_container` checks
  variables, mounted folders, copied files and command lines with made-up keys. Projects with a key are refused before (see above).
- **An error while hiding gives one fixed sentence.** Only the type of the error is kept.
- **`ToolResult` in `ai_provider.py` no longer prints its text.** This is the only change outside the tools and the version search.
  One existing test counted hidden places in the printed request. The user approved one changed line on 28 Dec 2026: it now reads the real contents.
- **Six fixes after the first Codex review** (28 Dec 2026, approved by the user):
  - An own key was missed if a log was colored, wrapped over short lines and written as JSON. So was a password with such codes around its
    name. Codes that are written as text are now left out in one more search. All searches together decide what is hidden. In 13,702
    made-up logs nothing that was hidden before became visible. The five recorded logs give the same result.
  - The independent check added the form of Rust, `\u{1b}[`, and found that one new test could not fail. Both are fixed.
  - A value after more than 4,096 blank signs was missed if its name followed a color code.
  - A refused log (too long, or no keys loaded) is no longer in the local values of the error.
  - A key that could become a suggested version is refused when it is loaded: only digits, or digits with `post`. Then an index can never
    bring a key into a container as a version. A key like another version, such as one with `rc1`, still loads, but the tools never suggest
    such a version. The tools still do not keep the keys. The keys of the three providers have other letters.
  - `read_failure` returns nothing if the time is over after hiding.
- **Three fixes after the second Codex review** (28 Dec 2026, approved by the user):
  - The search without written color codes knew only codes of up to 40 characters. Rich writes longer ones. A second search (`ANY_WRITTEN_CODE`)
    has no such limit and also leaves out titles of windows and links. The first one stays: with the second one alone, some made-up
    secrets became visible. A written code without an end, such as `\e[1;31secret=...`, is found by `WRITTEN_START`.
  - `_search` returns the hidden text and its places from one search. Before, the same text was searched twice. A test compares both.
  - The time is checked again after the last hiding of every result. If it is over, no tool returns any text.
  - The independent check found that a password after `\e[1;31--password` was still shown, that a late and bad answer of the index stayed linked to
    the error for the time, and that no test needed the first search. All three are fixed.
  - In about 21,000 made-up logs no secret that was hidden before became visible. The recorded logs give the same result, and in fresh
    output of pip nothing more is hidden, also with long colors and written as text.
- **Four fixes after the third Codex review** (28 Dec 2026, approved by the user, who also allowed one more narrow Codex check):
  - Rich writes links to Windows paths. Written as text, their backslashes stopped the search for titles and links. A third search
    (`WRITTEN_LINK`) knows them. It tells a path from a code by the number of backslashes: a path has twice as many. The number
    in front of a code is found exactly, because a first version that tried every backslash needed minutes for some logs. The independent
    check showed that this is needed for a folder such as `C:\examples`, because `\e` can also start a code. The first two stay, because without them some made-up secrets became visible.
  - The search for the user's own keys joined two texts. The end of one and the start of the other could look like a key, and an ordinary
    log was refused. Every text is searched by itself now.
  - After the time was over, the error still held the shortened log in local values. The text is deleted before.
  - A made-up log needed 20 seconds. More tuning would not end this, so hiding stops at a limit (`MAX_HIDING`), and nothing of the log is shown.
  - In about 16,000 made-up logs no secret that was hidden before became visible. Recorded logs and fresh output of pip give the same result.
- **Four tests were added for Day 19's deliberate bugs** (28 Dec 2026), without a change of the code. After the new rules of Day 23, four of the
  107 bugs were no longer caught: a credential that is left after hiding, one behind very deep nesting, a split key that starts inside an
  escape, and a key split over argument names.
- **Known limit: a key directly after a letter in AI text, cut inside the escape of its first letters,** such as `ok\u00` and then
  `67sk_...`. Without a letter before it, it is found. The user's own keys are found in every case.
- **The gap with `@` in a password is a separate task.** The shared rule is also used for logs and reports, and normal addresses such as
  `git+https://host/project.git@v1.0` must stay visible.
- **Open for Day 24: text that is lost before the tool sees it.** (1) The capture (`step_subprocess_executor`) keeps only the last 256 KiB of each
  output. (2) `_InstallLog` in `repair.py` joins both outputs and cuts them to 256 KiB together. In both cases the start of a
  secret can be missing. Day 24 must at least give the tool the outputs from before cut 2. To decide: does the tool get both outputs
  separately, each with a note whether its start is missing, and what happens with an output whose start is missing.
- **The first two lines of a log that was cut before are dropped, after hiding.** The cut can fall inside a secret or its name. The
  independent review found that dropping the first line before hiding showed a value whose name stood on that line.
- **An index failure is told to the AI and kept in `index_failed`**, so that the search cannot take it for "no version found".
- **`Proposer` in the search loop does not pass the log or the packages that were already edited.** Day 24 must bring both to the tools.

## Full and lighter process (28 December 2026)

Approved by the user, to save time without dropping checks where a mistake could show a key, run unsafe code or make a result wrong.

- **The rules are in AGENTS.md,** "Full and lighter process". They say which work needs the full process, what the lighter one still includes, and when
  the complete set of tests and deliberate bugs runs.
- **Why:** on Day 23 every fix of the log tool was followed by the complete set of deliberate bugs (about 45 minutes), and reviews found
  problems while these runs were still going. Now the reviews come first, and the complete set runs once on the final code.
- **What does not change:** the full suite before every commit of code, checks on all three systems, Codex for security code, and the user merges.
- **The log tool of Day 23 finishes under the older rules.**
- **For the Day 24 plan:** propose sending the AI a short list of facts instead of raw log text. Show on the recorded failures which facts it
  would get, and whether they are enough to choose the right repair. The rule, AI and hybrid search must still be compared fairly.

## Time limit of the checks on GitHub (28 December 2026)

- **The limit for each system is 30 minutes instead of 15,** approved by the user. The Windows check needed 14 minutes before the log tool and was
  stopped at 15 with it, after 93% of the tests and without a failed one. All tests still run. The repository is public, so the standard
  machines cost nothing.
- **Possible later:** split the Windows tests into two parallel jobs. The tests for AI text need about 10 of the 15 minutes.

## Day 23: passwords with `@` in web addresses, only for AI text (28 December 2026)

Full process, because it changes text that is sent to an AI provider. The user approved the rules on 28 December 2026.

- **Hidden up to the last `@` before the host.** The shared rule stops at the first one, so `https://user:a@b@host` left `b@host`, and
  `https://me@corp.com:pw@host` left the password. The new rule is added to the shared one, so nothing that was hidden can become visible.
- **Only for text to and from an AI provider.** The shared rules stay, because they also decide which projects are refused. The same gap in our own logs and
  reports is a task before Day 53.
- **A comma, a quote or another sign after the first `@`** belongs to the password only if a letter, digit, underscore or `@` follows. So JSON and lists
  keep their other fields. Two signs in a row, or a backslash, still end the search (known limit). The independent check found that a sign at the
  end of the password was missing at first.
- **Too much is hidden in five rare forms, accepted by the user:** `https://u:x@host?mail=me@mail.org`, `https://u:x@host#me@v1`,
  `ssh://git@host:repo.git@v1.0`, `docker://user@reg:5000@sha256:ab`, and `https://u:x@host,me@mail.org`, which comes from the rule for commas.
  Other signs directly before a mail address do the same, as in `https://u:x@host)me@mail.org`.
- **One existing test was turned around with the user's approval:** `test_known_limit_an_at_sign_in_a_password` expected this gap.
- **Known limit, found by Codex and kept by the user: an address without a login can lose more than with the shared rule** if it has more than one `@` in its
  query, fragment or comma list. `https://host?to=a@one&cc=b@two` leaves `two` instead of `one&cc=b@two`. No password is shown.
- **A fix was tried on a copy and not used, because it left a password visible in two rare forms:** `https://u,x:a@secret@host` and
  `https://user:2024?b=c@secret@host`. It added nothing to the shared rule if a sign such as `?`, `#` or `,` came before any `:`, or if a port and
  then the name of a value followed, as in `:8080?to=`. The regular expression, directly after `://`:
  ``(?!(?:\[[^\]@\s/]*+\]|[^@\s/:?#"'<>,;()\[\]{}|`\\]*+)(?:[?#"'<>,;()\[\]{}|`]|:[0-9]{1,5}+[?#][\w.%-]++=))``.
  Results: Codex's address came out as with the shared rule, also with a port, `#`, `,` or `;`. `https://host:8080,a@one,b@two` still lost more.
  Of 12,000 random addresses none showed more than with the shared rule, and 407 related tests passed.
- **Tried on 280 files of the project, with the recorded logs:** only the two documents with this example changed.
- **OpenAI service and admin keys with a `-` near their start** are found now. The rule is not in `KEY_FORMATS`, because `key_guard.py` takes that list
  to refuse projects. A capital letter and a digit are required, so that names such as `task-admin-tools` stay.

## Day 24: the AI agent (29 December 2026)

Full process, because it decides which text goes to an AI provider and it touches the search. No real AI call was made. The agent is not connected
to the CLI: `--strategy ai`, loading the key file and the privacy notice are planned for Day 25.

- **The AI gets checked facts, never text of the install log.** `ai_facts.py` builds them, and the tool `read_failure` is not offered. Every value is one
  of our fixed words, yes or no, or a package name or version in the correct format. What does not fit is left out, and only the name of its field is
  recorded. The kind, the rule and the packages of the failure, ABI and C library of the target are included. What the probe did not find is
  "unknown", never a value of the computer that runs the program.
- **The facts are enough on the recorded failures:** in the three repairable ones they name the right package, and the version that passed on
  25 December is in the list that the AI gets. In all three the nearest version is already right, so they cannot show an advantage of the AI. Harder
  cases are a separate task before Day 29.
- **Without a named package the AI is not asked.** The reason is recorded.
- **The AI can only suggest a version that an earlier message showed.** Other suggestions are refused and recorded. A list that was hidden or cut does
  not count as shown.
- **An own key in the log or in the conversation stops the whole job:** no retry, no switch, and every later call raises `OwnKeyFound` again. Only a fixed
  place is recorded: `log` or `AI conversation`. The search shows the agent every failed install (`check_log`): the first one, every tested candidate and every second
  check, also if there is nothing more to ask. Codex found that a key in the log of a tested candidate was missed, and that the search went on to `verified`.
- **The names in the evidence of a failure are not printed.** An own key can stand where a package name is expected, and an error report with local values then
  showed it (found by Codex). `LogEvidence` and `FailureContext` leave the names out of their printed form. `LogEvidence.record()` still has them.
- **At most 5 questions for each failed install.** The limits of the job (8 requests, 30,000 tokens, 10 tool calls) count for the whole job.
- **An AI that is unavailable or at a limit is not "no repair".** The search ends with `infrastructure_unavailable` or `resource_limit`. Candidates that
  already wait are tested first.
- **An index failure is kept also if the AI suggests something for another package** (found by the independent review). The suggestion is tested. If nothing is
  repaired, the search ends with `infrastructure_unavailable`, as for the rules, not with `exhausted`. If a limit also left candidates out, it ends with `resource_limit`, and the reason names the index too. `index_failed` is in the record of each failed install. If
  the index answers a later question about the package after the same failed install, it does not count as failed. *(Replaced on Day 29, part 1: one answer of the index counts for the whole job, and an
  index failure without a repair is always `infrastructure_unavailable`, also if a limit was reached.)*
- **Suggestions in a reply that was not used are counted too** (found by Codex): if one call is wrong, the whole reply is refused, and the provider is asked again inside the
  same question. Each `suggest_fix` in such a reply, or in one that came too late, gets its place in the order, with a fixed reason and without package and version.
- **Recorded for each suggestion:** its order, whether the failure named the package, and whether the rule-based search could have tried the version. For
  the last one the rule-based search itself is asked, with the index data that is already there.
- *(Replaced on Day 29: `--strategy ai` tests in the order of the AI, the newest answer first.)* **The order of the AI is recorded but not used** (the user, 29 December 2026). `order` counts from 1 for each failed install, together with the refused
  suggestions. The queue still sorts by our own cost, and since the Codex review suggestions are sorted in the same way before the limit of 24 candidates cuts them.
  Before, the first ones of the AI were kept. The rule-based search still cuts in its own order (nearest of each package in turn), so this belongs to the shared
  scoring of Day 29. To decide by Day 29: keep the shared order or let the AI's order count.
- **Choices that the plan did not name, approved by the user on 29 December 2026:** `read_target` is not offered, because the facts hold the target. The
  conversation ends after the first message with an accepted suggestion. A version counts as shown only from the next message on.
  `list_dependencies` still shows all plain pins of the project. *(Replaced on Day 29, part 1: it shows only the packages that the failure names.)*
- **`Request`, `UserMessage`, `AssistantMessage`, `TextPart` and `ToolCall` print only their size.** Tests for a missing secret must read the real contents,
  such as `str(asdict(request))`.
- **The rule-based search is unchanged.** 80 searches on the five recorded failures (with and without a working index, with and without an oracle, and
  four patterns of passing runs) gave the same complete records on main and on this branch.
- **One deliberate bug changes nothing:** `rule_could_try` without its check for an unnamed package. The rule-based search then gets no line and
  proposes nothing, without a request to the index. A test shows this.
- **The open point about cut logs (Day 23) is smaller now.** No log text is sent, so the lost start of a secret cannot show one. The log is only searched for the
  user's own keys. The caller of `AiAgent` must still give `read_log` the outputs from before the second cut (Day 25).
- **Comparison on Day 31, approved:** all three searches use one shared list with only packages that the failure names and the 8 nearest installable
  versions of each. Runs, second checks and the 600 seconds are the same. Waiting for a provider counts, and is also reported separately. To build on Day 29.

Known limits:

- Names of packages and the pins of the project go to the provider.
- A failure without a named package gets no help from the AI, and the facts can miss details of a conflict.
- **`rule_could_try` knows the 3 nearest versions of the rule-based search, but not its limit of 18 candidates.** With 7 or more named packages it can say yes for
  a version that the rule-based search would have dropped.
- **An `AiJob` with a later deadline than the search** can wait too long for a provider, and is then recorded as `stopped` instead of `counted`. Day 25 creates the job
  and must give it the time that the search has left.
- **After an own key stopped one job in switching mode,** a second job in the same run of the program also stops, and names the AI conversation as the place
  although it sent nothing. One run of the command has one job. Check this before the API (Day 53).
- `facts_left_out` can name `package` also for a package that was already changed. `questions` can count one question that was not sent.
- **Only the logs of failed installs are searched for own keys during the search,** not the output of a failed import or test. Nothing of that output goes to a provider.
- **Suggestions are not counted in a reply that nobody could read,** that the provider itself refused, or that holds one of the user's own keys (then the job stops).
- **If the search finds no line to edit, the agent is not asked and has no record of that failure.** The reason, such as `no_package_in_evidence`, is in the record of the
  search. `no_package` is recorded only if the agent itself finds no package that fits.
- If a limit of the AI and an index failure come together before any suggestion, the reason of the search names only the limit. The record of the agent has both.
- `list_dependencies` can show a package name of more than 128 characters, which the first facts leave out.
- The ABI is read from the observed part of the profile. A profile that somebody changed by hand after the probe is not noticed.
- If the time ends after an accepted suggestion but before the answer of the agent is complete, the suggestion is not in the record. It is not tested either.

**Proposal for Day 25, not built: dependency conflicts as facts.** Send a list such as
`{"package":"a","version":"1.0","needs":"b","range":"<2"}`:

- Only from lines that the existing code for failures reads completely ("X depends on Y"). Names pass `is_package_name`, versions `_version`, and a range is
  rebuilt from checked parts (one of the known operators and a version). Text of the log is never copied.
- Markers, extras, links and everything else that does not fit are left out, and the field `conflict` is recorded. At most 16 entries.
- An entry says whether each package is a line of the project. Other package names come only from the log, so they are a new kind of data for the provider: the
  user must approve that first.
- Such failures mostly end as `unsupported` today, before a strategy is asked. So `repair_targets` has to return rows for them, for the AI only. The rule-based
  search must keep its results.

## Review limits, sessions and models (29 December 2026)

Decided by the user. The rules are in AGENTS.md and CLAUDE.md.

- **One independent review and one Codex review for each task, then only the fixes are checked again.** This replaces "at most three Codex reviews" of the
  full process and the limit of three fix rounds. A finding blocks only if it is on the list in AGENTS.md, "Review limits". The rest are known limits.
- **While fixing, only the affected tests run.** The full suite and all deliberate bugs run once before the commit.
- **One session for each task,** with a short handover in STATE.md. A simpler model does documents and page layout, the strongest one does search, validation
  and security.
- **STATE.md is about 8 KB now.** The old text is in `docs/context/HISTORY.md`, word for word.

## Decisions for the Day 25 and Day 29 plans (29 December 2026)

Decided by the user. Nothing of this is built yet.

- **Package names that are only in the log (Day 25):** such a name goes to the AI only if its format is valid and the package exists on the public package
  index. Otherwise the AI gets "another package". The privacy notice must say this. It decides the point about names in the Day 25 proposal above; the rest
  of that proposal still needs approval.
- **Order in the comparison (Day 29):** the AI search uses its own order. The hybrid search uses the rules first, then the shared ranking. This closes the
  open point of Day 24, where the order of the AI was recorded but not used.
- **Cutting the list at the limit (Day 29):** still open. The Day 29 plan must show the options.

Two questions about these names, answered by the user on 29 December 2026:

- **If the package index does not answer,** the AI gets "another package".
- **Checking a name on the public index is acceptable,** although it shows the name to the index. It is not acceptable if the project sets its own or an extra
  package index. Then the name is not checked, and the AI gets "another package".

## Harder Python cases: rule approved (29 December 2026)

The user approved the selection rule, the numbers, the candidates, a visible test in every new project, and edits of `requirements.txt` in cases without a
repair. The list is in `docs/reports/harder-cases-proposal.md`. No search has run on a case.

**What happens after measuring, fixed before measuring:**

- **The measured result decides the group.** A case with another result than expected moves to the measured group and stays in the selection, also if that group
  then has more cases than planned.
- **A gap in a group is filled from its reserves,** in an order that was fixed before measuring. A reserve is measured only when its turn comes, and follows the same rules.
- **If the reserves run out,** the group stays smaller and this is reported. No new candidates are looked for after measuring.
- **A case is dropped only for two reasons, the same for every case.** The next reserve of the same group takes its place, and the reason and the measured numbers are recorded.
  - *Too slow:* the first install, one try of a working version and its second check take more than 600 seconds. Without a working version: the first install and one try.
    A search that runs out of time on a kept case is a real result.
  - *Too big:* the original pin cannot be measured because of memory, or no version works and at least one failed only because of memory. Otherwise a
    version that runs out of memory is just a failed version.

**Other conditions:**

- **The visible tests are written before measuring.** They check normal use of the package and do not name or hint at a working version. All three
  searches use the same test.
- **The package index data is saved with its date at the freeze,** so that all three searches see the same versions.
- **The change to `verify_case.py` uses the full process.** The existing golden, G1 and G2 results must not change.
- **The private note and the measured results stay outside the repository,** in `E:\rp-backup\harder-cases-2026-12-29`. No search, prompt or AI request may contain
  them. Sessions that work on the searches must not open them.

**Added to the comparison plan, before any run:**

- Report how many cases are repaired within 1, 2, 4 and 8 tries, the total number of tries, and the time. A try is one run of a new candidate. The second check
  of a candidate is not a try and is reported separately.
- Report groups A, B and C separately.
- Say how many group B cases share a similar cause. The number is in the private folder until the comparison is done.

**The approved plan (29 December 2026):**

- **The new cases are in `benchmarks/harder-cases/`,** because the G1 and G2 checkers read every `py-*` case in `benchmarks/cases`. Their `case.json` is written after
  the measuring. It says whether a repair exists, but names no group and no version.
- **One step may take 120 seconds, only for the new cases** and the same for all three searches. The existing cases keep 60 seconds.
- **If none of the 8 nearest versions works,** the case is in group C with the label "none of the 8 nearest". If the original pin works, it is a control outside the groups.
- **The full list of installed packages is saved for every measured run,** so that the Day 29 plan can fix those versions too.
- **pip cannot ignore newer packages in our image.** The option `--uploaded-prior-to` came with pip 26.0. The pinned Python image has pip 25.0.1, and its
  help does not list the option. The Day 29 plan must choose: a newer pip only for the new cases, or a list of upper limits (`PIP_CONSTRAINT`) made from the saved package lists.
- **A version counts as missing only if two checks agree** (approved by the user after the independent review). Without `-vv`, pip 25.0.1 shows an error page of the index as
  "No matching distribution found".
  1. The saved index data lists no wheel for this version that fits Python 3.12 on `linux/arm64`. For a missing dependency, its index data is read and saved at that moment.
  2. `pip install --dry-run -vv` in the same container fails in the same way and shows no index error. It is asked after every failed install, because pip reports a conflict if
     several packages need the missing one.
- **Otherwise the run is "not measured", never a failed version.** It is repeated later, up to three times, with a pause of 5 minutes. After that the script stops without a group.
- **Fixed after the Codex review:** both answers of pip must name the same missing requirement. Trouble of Docker (exit codes 125 to 127, or a container that cannot be removed)
  stops the script. Only runs with the decided outcome count for the time. The oracle of the new cases also asks pip again before it reports a missing version. `verify_case.py` runs
  the new cases in the product's container, without a pull. No link below the results folder may lead into the repository.
- **The definition of group B is applied literally:** the nearest version must install. If it does not install, but a later one works, no group fits. The case is kept outside the
  groups, and a reserve takes its place.
- **Known limits after the Codex review:** a restart repeats a "not measured" run at once, without the pause. A failed install has no package list. An index outage for a
  reserve stops the start of the script. The verifier prints exit codes, failure classes and times of the new cases, so its output must not reach a session that works on the
  searches. The oracle cannot see that the index leaves out a version without an error. The oracles of the existing cases still ask only once and stay as they are.
- **Known limits of the measuring script:** a slow network counts as a timeout, so every `timeout` is checked by hand before the freeze. Three different results that include one
  memory failure do not count for "too big". The extra conditions for groups B and C (positions and causes) are checked by hand. The causes in the proposal are
  predictions until the saved outputs are read.
- **Negative controls of group B** must use a version that does not install, because the oracle names a failure class only for a failed install.
- **After the measuring, the private folder is added to the blocked paths** in `.claude/settings.json`.

**Fixes, controls and freeze (29 December 2026, approved by the user):**

- **Groups, fixes, wrong fixes and measured results stay outside the repository,** and out of commit messages, STATE.md and pull requests. The groups are in a private plan file, which
  the measuring script gets with `--plan`. The reserve projects are also there.
- **Each fix changes only the version of the tested package,** to the first measured working version. A case without a repair has a wrong fix as its control.
- **Only hashes of the patches are in the repository.** Each patch starts with a random line. Without it, the version could be found by trying hashes.
- **After the freeze no case changes because of a search result.**
- **Option for the Day 29 plan: save the package files.** The measuring run used 84 wheels, together about 487 MB (added up from the sizes in pip's saved output). Saved outside the repository with their hashes, they could fix all
  versions for the comparison on Day 31. Only packages of the measured versions would be covered. Nothing was downloaded for this yet.
- **`verify_harder_cases.py` runs `verify_case.py` for all ten cases,** continues after a failure and ends with a table. A case without a repair passes only if its pin and its wrong
  fix both fail.
- **Known limits of this change:** the measuring script does not notice a changed plan file between two starts. "NoAnswer" in the table hides the error text of the verifier, so run that
  case alone to see it.
- **The ten cases are frozen since 29 December 2026.** The user verified all ten with `verify_harder_cases.py`, and all passed. `benchmarks/harder-cases/freeze.json` holds the hash of
  every file, the date and hash of the saved index data, and one hash for the private files. A test fails if a file changes. The private list `FREEZE.sha256` has the hash of
  each private file, also of every run with its list of installed packages. `sha256sum -c FREEZE.sha256` in the private folder checks them; only the user runs it.
- **The first verifying run stopped with `CleanupFailed`** from the fourth case on. Docker no longer removed containers within 5 seconds, also in the simplest cases, and every answer
  before that was right. After a restart of Docker all ten passed. No file was changed between the two runs. Both results are kept.
- **For the comparison:** a stuck Docker can end jobs of any search. Check for leftover containers between the jobs, and decide in the Day 29 plan how such a job is repeated.

## Day 25: the AI repair command (29 December 2026)

Approved by the user on 29 December 2026: parts 1 to 3 of the plan. Part 4, conflicts as facts, is a later task (below). Full process, because it touches keys,
text for AI providers and the search.

- **`repair --strategy ai --key-file <path>`** uses the bounded search with the AI agent of Day 24, in the switching mode: 8 requests, 30,000 tokens and 10 tool
  calls for one job. The AI starts after the first install has failed and gets only the time that the job has left. The CLI loads the keys and asks the question. All other
  work is in the job service.
- **The privacy notice is shown before every run, and nothing runs without a "y".** The answer is not saved. Only a person at a terminal can answer, so a pipe
  cannot say yes. There is no flag for scripts until Day 31. It names only the providers with a loaded key.
- **What it says about Groq and OpenRouter** was read on 29 December 2026 at console.groq.com/docs/your-data and in OpenRouter's privacy policy (updated on 2 December 2026).
  The Groq page has no date, and does not say whether Groq trains on the data.
- **Own projects are allowed since the live run.** Until then the AI search worked only with `--case`. The lock was removed on 29 December 2026, after the live run had passed. The notice is
  asked before every run, also for own projects. `--project` also accepts a folder of `benchmarks/harder-cases`: nobody may do that before the comparison.
- **The live run of 29 December 2026 passed at the first try** (run by the user, case `py-psutil-arm64-repair`). Gemini (`gemini-3.5-flash-lite`) suggested psutil 6.1.1 for 5.9.7. The first run, the
  second check and the oracle passed. It used 3 requests and 1,689 tokens, without a switch, and no input was above our estimate. Groq and OpenRouter were not needed. The
  report is outside the repository, in `E:\rp-logs\d25-live-1`. A short record without texts is `docs/evidence/ai-live/repair-20261229T113727Z.json`. Its `tool_sha256` names the code before the lock on own projects
  was removed.
- **First task of Day 26, decided by the user:** if one message of the AI repeats a known version and also asks something new, the conversation still ends (`ai_agent.py`), and a repair can be
  missed. The independent review found it. It must be fixed before any comparison run, because it makes the AI search look weaker.
- **Learning from failed attempts.** A question lists the failed runs: package, old and new version, step, kind of failure, our own rule name, and which packages of the
  project the failure named. No log text. A name that only the log has is left out. A failed oracle ends the search and is never told.
- **One more question about the original failure** follows when no candidate waits and a run has failed since the last such question. Versions that are known already are
  refused with a fixed sentence. *(Replaced on Day 29, part 1: the AI is asked after every failed try, and only tested versions are refused.)* If the AI only repeats them, the conversation ends. The search always ends, because every new question needs a new failed run.
- **A failed AI never becomes a rule-based repair.** The older single-pass method is not used after an AI search. If the AI is not available, the job ends as `unavailable`. If it has
  no idea or reached a limit, it ends as `not_repaired`. The reason is in the report.
- **An own key in the output of an install** ends the job as `unavailable`. The report names only the place. The output of all attempts is replaced by a fixed sentence.
  The whole captured output is searched, from before our second cut. Since the Codex review the output of every install is searched directly after it, also if it passed, was
  interrupted or came too late. Before, only failed installs were searched, so a repair could go on. If the first install holds the key, the report has no `ai` part, because the AI
  never started.
- **New optional report fields: `strategy` and `ai`.** `ai` has who suggested the chosen change (provider and model), the requests, tokens and tool calls, and whether a switch
  happened. The report version stays 1, as for the fields of v0.2.0. The frozen contracts did not change.
- **AI repairs are labelled `agentic`** in the repair contract, which already allowed this word. Before, every candidate was labelled `rule`. The label follows the origin of the edits.

**Known limits:**

- A token count without numbers from the provider is the reserved amount. `tokens_estimated` says so.
- A job that was cancelled keeps the counts of its requests, but not the questions and suggestions.
- After a failure that names only packages that were already changed, the AI is asked about the original failure, not about the last one.
- The terminals of Git Bash can look like a pipe to a Windows program. Then the command stops. PowerShell works.
- As before, the output of an import, a test or the oracle is not searched for own keys.
- **From the independent review (nothing blocked):**
  - If a limit left out a candidate and the AI then becomes unavailable, the job ends as `not_repaired`, not as `unavailable`. `ai.ending` has the cause, so Day 31 must also read it.
  - Ctrl-C during a wait between two requests works on Windows only when the wait is over, after at most 60 seconds. Nothing more is sent.
  - The reason for an unavailable AI starts with "Execution environment unavailable", and "The AI was not asked" can appear twice.
  - `ai.chosen` and the line of the command name the suggestion also if the oracle rejected it. It does not mean "repaired".
  - No test covers: a known version that is part of another combination, a second question after the AI stopped, and the real wait.
- **From the recheck of the own-key fix (nothing blocked):**
  - If an install ends after the time limit, no `docker kill` is sent, as before. The container ends by its own time limit.
  - If the cleanup fails while a key stops the job, the report does not say so.
  - A key that was printed before the last 256 KB of a stream is not found, because that text is not kept. A key cut exactly at that edge could leave a short piece.
  - If the user cancels while such an install ends, the job is `cancelled`, without the message about the key.

**Later task: dependency conflicts as facts.** Build it only when there is a real recorded log of a conflict. Until then no package name that is only in the log is sent, and no name is
checked on the public index. The design, together with the rule for names above ("Decisions for the Day 25 and Day 29 plans"):

- Read only two kinds of lines from pip: "X depends on Y" and "The user requested Y". Each becomes an entry such as
  `{"package": "a", "version": "1.0", "needs": "b", "range": "<2"}`. At most 16 entries. pip joins ranges with " and ".
- Lines with markers, extras or links are left out, and this is recorded. "Cannot install -r requirements.txt (line N) and ..." has no usable names.
- Two proposals that are not approved yet: any option or include line in `requirements.txt` counts as a possible own index, so no name is checked. A hidden package also loses its
  version, and an entry whose needed package is hidden is left out.
- Only the AI gets these facts. The results of the rule search must stay the same.
- The privacy notice must then say what is new.

## Day 26: the early ending and gate G3 (29 December 2026)

Approved by the user on 29 December 2026. Full process, because it touches the search and gate evidence.

- **The AI's conversation now ends only if every call of its message was a refused repeat.** Before, one repeated version ended it, also if the same message asked something new. The limits of 5
  questions for each failure and 8 requests for each job did not change. The Day 25 live run is from before this fix.
- **`scripts/run_g3_live.py` runs the normal command with another sender.** It uses the options `start_ai` and `index` of `JobService`, as the tests do. The product got no switch for a
  simulated failure, and tests check that.
- **Repeated tool calls (the user's rule):** a call by Groq that repeats finished work of Gemini passes only if its answer was the saved one and the package index was not asked again. The number is
  recorded. An answer that nobody could see does not pass. All rules are in `docs/gates/g3.md`, written before the live run.
- **From the Codex review (two findings, both fixed):** a call by Groq that repeats a refused call of Gemini is now counted separately, because no work was finished for it. The G3 run also stops
  before sending if the key file was changed after the user confirmed the accounts.
- **At most two live attempts.** A real failure of a provider, also a refused reply with HTTP 200, never passes and uses up no attempt, but the user decides about every further run.
- **The live run of 30 December 2026 passed at the first attempt** (run by the user). Gemini listed the versions, two simulated rate limits followed, and Groq suggested psutil 6.1.1 for 5.9.7. No call was
  repeated. The record is `docs/evidence/ai-live/g3-20261230T032500Z.json`, and the report is outside the repository, in `E:\rp-logs\d26-live-2`. Two earlier starts sent nothing.
- **The Day 22 and Day 25 records only support G3.** `ai_failover.py`, `ai_provider.py` and `ai_keys.py` have changed since Day 22, and `ai_agent.py` since Day 25.

**Known limits:**

- After the fix, a repeat next to a useless call can cost further requests, up to the limits above.
- `report.json` cannot tell that a failure was simulated. Only the G3 record can.
- A malformed call never stands next to a repeat: a reply with one is refused as a whole, as before.
- From the independent review (nothing blocked): the script does not count the attempts, and no test notices if the code changes after the live run. Both are up to the user.
- From the recheck of the Codex fixes (nothing blocked): no test covers a call of Gemini that was refused first and finished later. The code treats it as finished, so the strict rule holds.
- The rate limit is simulated, and the case is simple. `docs/gates/g3.md` lists what G3 does not prove.

## Overview of Days 27 to 31, up to gate G4 (30 December 2026)

Approved by the user on 30 December 2026. The details come with the plan of each day, which needs its own approval. Every day uses the full process.

| Day | Work | Needs |
|---|---|---|
| 27 | Hybrid search inside the search loop: rules first, when to ask the AI, both origins. It combines the old Days 27, 28 and 30. No command, no real AI call. | - |
| 28 | `repair --strategy hybrid`, and report version 2 with a correct `verified` and the origins. One live run by the user. | 27 |
| 29 | One shared list, the AI's own order, how the list is cut, fixed versions | 27 |
| 30 | Fixed-model mode, saved request counts, comparison script, draft of the protocol | 28, 29 |
| 31 | Check the free limits, freeze the protocol, pilot run by the user, report, G4 | all |

**Why the order inside the hybrid search matters.** With the shared list the rules try the 8 nearest versions, and there are 8 runs. If the AI were asked only when the rules have
nothing left, it would never be asked for a failure that names one package. If its suggestions were then sorted together with the waiting rule candidates, they would change nothing,
because an origin never affects the cost. The hybrid search would be the rule search under another name.

- **`verified` (Day 28):** true only if a supplied oracle passed in both clean runs. Limited repairs are still published, with `verified: false`. The frozen contract allows this. Old
  reports stay readable.
- **Shared list (Day 29):** only packages that the failure names, and the 8 nearest installable versions of each. The AI search tests in its own order.
- **Cutting the list (Day 29), decided:** the nearest version of each package in turn, so that each package keeps an equal share. With 3 packages of 8 versions and 18 places, each keeps 6.
  This closes the open point of 29 December.
- **Fixed versions (Day 29), decided:** upper limits for pip (`PIP_CONSTRAINT`), so pip 25.0.1 and its messages stay. There is one shared source of limits, and the list is made for each case:
  only the package that is tested in that case is left out, because it can be a dependency in another case. The user makes the lists with a script, because the source is in the private folder.
  All searches also read the same saved index data.
- **Fixed model (Day 30), decided:** Gemini `gemini-3.5-flash-lite` for all AI and hybrid runs of the comparison, without switching. At 500 requests a day, 144 jobs with 8 requests need 3
  days. Groq and OpenRouter would need about 24 days. Its free limits are checked again on Day 31.
- **Request counts (Day 30):** saved outside the repository and counted before sending. A job does not start if fewer than 8 requests are left for that day.
- **Comparison script (Day 30):** one job at a time, a check for leftover containers between the jobs, 120 seconds for a step of the new cases, access to their folder, and one consent for each
  session.
- **Protocol (draft on Day 30, frozen on Day 31 before the first run):** cases, order, limits, model, repeats, how a job that Docker stopped is repeated, and what is reported: repairs within 1, 2,
  4 and 8 tries, total tries and time, waiting for the AI separately, groups A, B and C separately, how many group B cases share a cause, and all "unavailable", "stopped" and "interrupted" jobs.
  Fallback repairs do not count as rule search.
- **Unavailable jobs (for the protocol of Day 30), decided by the user:** every "unavailable" job is repeated in the same way, whether or not it found a repair. Its first run stays in the raw results.
  The number of unavailable jobs is reported for each strategy.
  **[Replaced on 31 December 2026, see "Day 30, part 1".** Only a recorded technical outage is a reason for a repeat. Reason: a wrong, refused or cut-off answer is the work of the model. No comparison job had run yet.]
- **Pilot (Day 31):** the 10 harder cases may be used, with psutil and ormsgpack as a proposal for the other two. One round is 36 jobs, with at most 192 AI requests and 6 hours. The user first
  repeats the measuring of the harder cases.
- **After the pilot the 10 harder cases no longer count as unseen.** New task: choose separate held-out cases before the freeze on Day 58.

| Day | What blocks, besides the list in AGENTS.md | Known limit |
|---|---|---|
| 27 | The rule or AI search changes, a wrong origin, an exceeded limit | The number of rule tries is not tuned |
| 28 | A limited repair says `verified: true`, a key leaks | Old reports keep the old meaning |
| 29 | The searches see different versions | Packages that are not in the list of limits stay open |
| 30 | The model switches, counts are too low, a gap in the protocol | Requests from outside our program are not counted |
| 31 | A run before the freeze, a dropped job | Few cases, so weak statistics |

## Day 27: the hybrid search (30 December 2026)

Approved by the user on 30 December 2026. Full process, because it changes the search. `hybrid_search.py` is not connected to a command yet, and no real AI call was made.

- **The rules go first, for 3 tries.** A try is a normal run of a new candidate, also if it was interrupted. The AI is asked earlier only if no rule candidate waits.
  *(Since Day 29, part 1, both have the same list. So the AI is not asked if the rules have nothing, if the index failed, or if the failure names more than 8 packages.)*
- **Why 3:** the rule search has offered 3 versions of each package since Day 14, and 5 of the 8 runs are left. The number was fixed before any search ran on the harder cases. **It must never be
  changed because of results from the harder cases.**
- **If the rules find a repair in the first 3 tries, the AI is not asked.** If the second check of the third try fails, there is no repair, so the AI is asked.
- **The suggestions of the AI go next,** sorted by the shared ranking. The other candidates of the rules follow. The user approved this. It refines "rules first, then the shared ranking" of 29 December.
- **A duplicate keeps both origins.** The AI can agree with a candidate of the rules that still waits. It is tested once, and no place of the 24 is used for the repeat. Only versions that were already
  tested are refused. The first spelling of a version that any strategy offered is kept, so "2.3.0" repeats "2.3".
- **A later failure** that names a new package is answered by the rules, and after the turn to the AI also by the AI. The AI is asked again about the original failure only after one of its own
  suggestions has failed. If it then has no new idea, the rules go on.
- **The limits are those of every search.** At least 3 of the 24 candidates stay for the AI. The first batch of the rules can still use 18, as in the rule search.
- **If the AI is not available,** normal use goes on with the rules. A repair counts as usual. Without one the search ends as `infrastructure_unavailable`, not as "no repair", because a part of it could not
  run. If a limit also left out candidates, it ends as `resource_limit`, and the reason names the AI too. In the fixed-model mode the waiting suggestions are tested, and then the search ends as unavailable. The mode of the `AiJob` decides, so there is no second switch.
  **[Replaced in part on 31 December 2026, see "Day 30, part 1".** In the fixed-model mode the rules go on after a wrong, refused or cut-off answer. The sentence stays for outages, and all hard stops stay. Reason: a wrong answer is the work of the model, and the
  hybrid search is built to go on with the rules. No comparison job had run yet.]
- **After a payment demand or an answer from a wrong model, the search stops at once,** also with candidates waiting. An own key stops the whole job, also while only the rules work.
  Every other failed request, such as a refused one, counts as an AI that is not available.
- **The record of every candidate** has the origins of each change (rule, or provider and model), who proposed the candidate, its place in the test order, and whether it was tested before or after the
  AI was asked, which means that a request was sent. `rules_would_choose` says whether the rules alone would have tested it next. `first_difference` is the first place at which the AI changed the order, or nothing.
  `stopped_by_ai` marks a stop inside the loop because the AI was missing or had to be stopped. Rule candidates may or may not have been waiting then. **A report must also read the status of the
  search and the record of the AI:** the time of the AI can end a search as `timeout`, and a payment demand can come when the rules had nothing. Neither sets one of these two fields. Day 28 must not
  conclude "the AI changed nothing" from the two fields alone. Day 28 puts this into the report.
- **The label of a repair** is `hybrid` if both strategies had a part in it. The frozen contract already allows this word.
- **The rule search and the AI search are unchanged.** 160 searches (five recorded failures, with and without a working index, with and without an oracle, four patterns of runs, both strategies)
  gave the same complete records, traces and candidates before and after.

**Known limits:**

- The number 3 is not tuned. The hybrid search can differ from the rule search only from the fourth try on, or earlier if the rules have nothing left.
- Until Day 29 the AI still sees more versions than the rules.
- `rules_would_choose` compares one step, after the same earlier runs. After the first difference it does not tell what a whole rule search would have done.
- The rules can use 21 of the 24 candidates, not 24. In rare searches with many two-package candidates this changes the last runs, although `first_difference` is empty. The independent review
  saw it in 3 of 4,000 random searches, late in the search (places 8 to 10).
- Suggestions that a limit cut are only in the record of the AI, not in the list of candidates.
- When all 24 candidates are used, the AI is not asked any more, although it could still choose among the waiting ones.
- The AI does not see the failures of the first 3 tries as questions of their own. It gets them as failed attempts.
- From the independent review (nothing blocked): it found that the fixed-model mode could use an extra run for a candidate of the rules after the AI had become unavailable. This, the reason that
  hid the missing AI, and missing tests were fixed.
- **From the Codex review.** Fixed: an index error of the rules skipped the AI; a request after the very last run could mark a job as unavailable; a tested candidate that came back used a place;
  "2.3" and "2.3.0" were two candidates; and only the first of two models was named for a change. Not changed, because the AI search does the same and both must stay comparable:
  - *A waiting suggestion can be a repair after the AI became unavailable.* The status is `verified`, because two clean runs and the oracle passed. The `comparison` of the job is "unavailable".
    **Days 28, 30 and 31 must decide by `comparison` first, and never count such a job as a repair in the comparison.** The user confirmed this on 30 December. The mark is a field of its own in the
    saved report (`ai.details.ai.comparison`), so no script has to read the reason. Tests cover it for both searches.
    **[Replaced on 31 December 2026, see "Day 30, part 1".** `comparison` is still read first, because it decides about the repeat, but a verified repair can count and is then marked. It never counts after a hard stop. The script must also read the reason, because
    `comparison` alone does not tell a wrong answer from an outage. Reason: two clean runs and the oracle passed, so the repair is real, and the old rule was made before there were repeats. No comparison job had run yet.]
  - *A failed second check is not used as a new failure.* If it names another package, nobody is asked about it. This is so in all three searches since the bounded loop was built.
  - *After a cancellation during a run, further AI requests can be sent,* within the limit of 8 for the job. No further candidate runs.
- `AiAgent.chosen` works only for an AI search. Day 28 must take the origins of a hybrid repair from `HybridStrategy.record`.

## 30 Dec 2026: the CI tests run in parts

The user approved this plan and its conditions. Lighter process: only the way CI runs changes.

- **Why:** pytest took about 94% of a CI run, and a run took about 22 minutes on Windows.
- **Parts:** 4 on Windows, 2 on Ubuntu and 2 on macOS, next to one `checks` job per system for lint, types and the other checks. No test was changed or left out.
- **Split by test file, automatically.** `scripts/ci_split.py` is a pytest plugin. Every part collects all tests and keeps its own files. A short list of slow files only balances the parts.
  A file that is not listed always gets a part.
- **`ci-result` passes only if** both jobs passed, every part left its record, the parts of a system collected the same tests, and together ran each of them exactly once. A test that skips itself
  counts as run and is shown separately.
- **Names:** the ruleset of `main` requires the three `checks (...)` jobs. They keep their names but no longer run pytest, so **the ruleset must also require `ci-result`**. The user adds it.
- **`ci-result` is never skipped,** because GitHub counts a skipped required job as passed. It is therefore red in a manual run of this workflow (the S4 Rust probe). The evidence of the probe is not affected.
- New action: `actions/download-artifact`, from GitHub, pinned to a commit. No new Python package.

**Known limits:** the slowest file alone takes almost 6 minutes on Windows, so more parts would not help. If the list of slow files becomes outdated, the parts are uneven, but no test is lost.
Open pull requests need an update from `main` before they have a `ci-result`.

**From the Codex review.** One finding blocked, and all three are fixed:

- **A cancelled job could be missed.** GitHub can report "success" for a whole matrix although one job was cancelled before it had a runner. This was seen in a real public run. `ci-result` now reads GitHub's
  list of all jobs of this attempt, and each of the 11 expected jobs must be there exactly once with "success". For this, only `ci-result` may also read Actions data (`actions: read`).
- **A repeated matrix entry** could run a part twice and leave one record. The same list shows it.
- **Options such as `--setup-only`** could count a test whose body never ran. A test now counts only if its body ran, or if it was skipped or failed.

If the record of a passed part is deleted by hand, `ci-result` stays red until that part runs again.
If GitHub's list is a moment behind, a finished job could still look open, and `ci-result` would be red without a reason. Running `ci-result` again is then enough.

**From the independent review** (nothing blocked). Fixed: a test file that no part collects now makes `ci-result` red, and tests fix the exact pytest command and forbid a condition on any step of `ci-result`.
Not changed:

- A manual run on the branch of an open pull request puts a red `ci-result` on it. The normal CI run must then be repeated. This is the safe direction.
- A test file named `test_*.py` in which nothing is collected, such as one that skips itself as a whole on one system, makes `ci-result` red. No file does this today.

## Day 28: the hybrid command and report version 2 (30 December 2026)

Approved by the user on 30 December 2026, with six conditions. Full process, because it touches keys, text for AI providers, the search command and the meaning of `verified`.

- **`repair --strategy hybrid --key-file <path>`** runs the hybrid search of Day 27 with the limits and the consent of the AI search. The notice says that the rules search first. If the AI is not
  available, the rules go on, and the command says so.
- **Report version 2: `verified` is true only if a supplied oracle passed in both clean runs.** The code reads this from the last two runs themselves. A limited repair is still published, with exit code 0
  and `verified: false`. The command then says "limited repair, not verified". All new reports, also of `analyse` and of the other strategies, have version 2. The schema is `docs/reports/v2.schema.json`.
- **Version 1 stays readable.** `job_report_v1.py` holds its model, and `read_report` chooses the version. `v1.schema.json` and the old evidence did not change.
- **Never mix the `verified` values of version 1 and version 2 in one comparison** (the user's rule). In version 1 the value was also true for limited repairs. The comparison script of Day 30 must accept
  only version 2.
- **The G2 evidence:** all 3 repairs, and the repair of G1, would be `verified: true` in version 2 as well, because a supplied oracle passed in both clean runs. A test checks this.
- **Limited repairs still pass the checks of the frozen contract.** The contract checks allowed edits, evidence and validation only if `verified` is true. `check_repair_contract` applies the same
  checks to every repair, in the job and again in the report. The contract did not change.
- **The report part `hybrid`** is the full record of Day 27. `ai.chosen` names the models that proposed the final candidate, and is empty if only the rules did.
- **Requests and answers are separate.** `ai.requests` counts every attempted request, `ai.usable_answers` only replies that passed all checks and came in time and within the limits.

**When the single-pass method may follow a hybrid search** (the user's rule):

| What the AI did | Single-pass method |
|---|---|
| No request was attempted | allowed |
| Requests were attempted, but no usable answer came (unavailable, 429, timeout) | allowed |
| At least one usable answer, also one without a suggestion | never |
| Payment demand, wrong model or own key | never, the job ends |

The strict conditions of `find_fallback` (Day 18) must hold as well. **In practice only the first row can happen today:** the AI is asked only after the search has found a line that it can edit, and
`find_fallback` refuses then. The rule for the AI is a check of its own, so it stays right if that changes. Tests cover each row, with a simulated answer of `find_fallback` where the real one refuses.
`--strategy ai` never uses the single-pass method, as before.

**Comparison (for the protocol of Day 30, the user's rule):** repairs by the single-pass method are treated the same for `rule` and `hybrid`. The case stays in the total and counts as "not repaired by
search". It is never dropped. `repair_method` tells which method made the repair.

**The live runs of Day 28** are one approved case, in which the rules should already repair, and one made-up project outside the repository, whose own test rejects the first three versions of the rules. The
second proves only that the path to the AI and the report work. **It is no evidence of a hybrid repair for G4, unless it is really repaired.** That an AI candidate with a passed oracle gets `verified: true` is
tested with fake services.

**Both live runs passed at the first attempt on 30 December 2026** (run by the user, before the Codex review was settled). The reports are outside the repository, in `E:\rp-logs\d28-live-a` and `d28-live-b`.

- **The approved case** (`py-psutil-arm64-repair`): the first try of the rules, psutil 6.1.1 for 5.9.7, passed the oracle in both clean runs. `verified: true`, no AI request.
- **The made-up project:** its test rejected 6.1.1, 6.1.0 and 6.0.0 of the rules. Then Gemini (`gemini-3.5-flash-lite`) suggested 7.2.2, and the project's own test passed in both clean runs. It used 3 requests,
  3 usable answers and 2,068 tokens, without a switch, and no input was above our estimate. The label is `agentic` and `first_difference` is 4. It was really repaired, but without a supplied oracle, so it is
  `limited` with `verified: false`. The project was built so that the rules fail, so it says nothing about how often the hybrid search is better.

**Known limits:**

- Reports of version 1 keep the old meaning of `verified`.
- A cancelled job keeps the counts of its requests, but not the origins of the candidates.
- Normal hybrid runs are marked "excluded" in `comparison` until the fixed-model mode of Day 30.
- `first_difference` and `stopped_by_ai` do not prove that the AI changed nothing. The command and the report draw no such conclusion.
- The rules and the AI each ask the package index once for a package. Day 29 makes them read the same data.
- **From the independent review (nothing blocked).** Fixed: two checks had no test. Not changed:
  - The schema of version 2 accepts a hybrid report without the field `strategy`. The model refuses it, and our program always writes the field.
  - The report model does not compare `verified` with the list of runs. The job takes the value from the real runs, so only an edited file can differ. The comparison script of Day 30 must check the runs itself.
  - An edited report can name a final candidate that does not exist. Reading its changes then fails with an error.
  - In the fixed-model mode a job can be repaired while `comparison` is "unavailable". `comparison` decides first, as on Day 27.
    **[Replaced on 31 December 2026, see "Day 30, part 1".** `comparison` is still read first, but such a repair can count and is then marked. Reason: the repair is real. No comparison job had run yet.]
  - After a payment demand in an earlier job, "The AI was not asked" can stand next to "payment_required". Both are true.
- **From the Codex review.** It called three findings blocking. One meets the blocking list and is fixed: if the rules had no candidate and the first question to the AI met a payment demand, a wrong model or, in
  the fixed-model mode, a missing AI, `stopped_by_ai` stayed false. This would have been wrong research evidence. It is now true. This changes the note of Day 27 about that field. A report must still read the
  status of the search and the record of the AI, because the time of the AI can end a search as `timeout`. Not changed:
  - *The output of a build, a test or the oracle is not searched for own keys.* This is the known limit of Day 25. The containers never get a key, a project in which one is found is refused, the output is not
    sent to the AI, and the report hides keys, with the known gaps of `sanitized_log` and of packed files. The missed stop does not make the oracle's result wrong.
  - *A reply header that we do not keep is not searched for own keys.* `ai_http.py` did not change on Day 28, and `docs/ai-provider-contract.md` says that only the body and the kept headers are searched. Such a
    header is thrown away at once, so it reaches no report, log, message or later request. The provider already has the key that it would echo.
  - *An edited report without runs can claim `verified: true`,* as above.
  - *The schema of version 2 is looser than the model:* more answers than requests, an AI origin without a provider, and a limited repair without a candidate. Read reports with `read_report`, not only with the schema.
- **From the recheck of that fix (nothing blocked):** no test covers a fixed-model job whose first question uses up a limit of the job. The code leaves `stopped_by_ai` false there, as in the loop.

## Process update after Day 28 (30 December 2026)

Approved by the user on 30 December 2026. Lighter process, because no product code, evidence or frozen file changes. What blocks: a test script that reports success although a test failed or was lost.

- **Four new rules are in AGENTS.md,** "Live runs, deliberate bugs and known limits". **Why:** on Day 28 one author wrote the code, the tests and the deliberate bugs, and the live runs came before the last fix.
- **`scripts/run_tests.py` replaces the loose scripts outside the repository.** It runs the full suite in 18 parts, 6 at a time, and uses the same check as `ci-result`: every collected test ran exactly once.
  It splits by test, because two files need most of the time. It also fails if a file of the project changed during the run.
- **`scripts/run_deliberate_bugs.py`** tries each bug in a copy. The lists stay outside the repository, so that Codex does not see ours first. A bug is "caught" only if a test ran and failed, "missed" if tests ran
  and all passed, and "invalid" in every other case, such as a broken import, a broken fixture or only skipped tests. Only caught bugs count.

**Known limits:**

- The parts run at the same time, so a test with a tight time limit can fail here and pass alone. Then run it alone, and run the whole suite again.
- Two parts must not write to the same place outside their own temporary folder. No test does this today.
- A part that never ends stops nothing: the run then waits, as a normal pytest run does.
- The bug runner copies all files that Git tracks or lists as new. Ignored files, such as `.env`, are never copied.
- A bug that ends in an error while a test runs, such as an unknown name inside a function, counts as caught, although no test looked at the behaviour. Broken syntax is invalid, and so is an error while a test file
  is loaded. If a test imports the code itself, such an error counts as caught.
- A tracked link is not copied, and a change behind it is not noticed. The repository has no links today.
- With several bugs at the same time, a test with a tight time limit can fail because the computer is busy, and the bug then counts as caught. The output names the test, so look at it.
- A test file that skips itself as a whole makes `run_tests.py` fail, as in `ci-result`. No file does this today.

**From the independent review** (two findings blocked, both fixed): `run_tests.py` reported success if a test failed and its process then still ended with code 0. `run_deliberate_bugs.py` counted broken
syntax as caught if a test imported the code late. Tests cover both now.

**From the recheck** (one finding blocked, fixed after asking the user): the first run of our 17 deliberate bugs caught 16. The missed one removed the check that a real test must have failed. We wrongly took this
check for useless and removed it. Without it, a broken import counted as caught if the list named two test files, because pytest then ends with 1. The check is back in a stricter form, with a test for this case and
a deliberate bug that removes it. After the recheck, one more gap was closed: printed text could look like a failed test.

**From the Codex review** (it called six findings blocking, and all six are fixed with tests):

- `run_tests.py --parts 0` reported success.
- The bug runner read the printed text of pytest, so text from the project could look like a result. This covers two findings. It now reads the result file of pytest (`--junitxml`).
- An absolute test path ran the tests of the project itself. Now only test files of the project are accepted, by their relative path.
- The default folder could be inside the project, if the folder for temporary files is there. It is refused now.
- A file behind a link could be an ignored file. Links are now left out.

Not changed:

- The first import of the package in a copy has no time limit, so an import that never ends stops the bug runner. This gives no wrong result.
- Codex noted that the new bug runner copies projects, and that AGENTS.md lists project copies under the full process. The runner copies only our own repository, and no container or upload is involved. This
  task still had every step of the full process: both reviews, rechecks of the fixes, and the full suite and all deliberate bugs on the final code.

**Results on the final code:** 8255 tests passed and 10 were skipped, with the same result for every single test in one normal pytest run (18 minutes instead of about 4.5). Deliberate bugs: ours 30 of 30, Codex 7 of 7,
the repeated list of Day 28 25 of 25, none missed or invalid. **Caught on the first try:** ours 16 of the first 17, Codex 7 of 7, Day 28 18 of the first 20. The lists are in `E:\rp-logs\deliberate-bugs-p62`.

**For later** (`run_deliberate_bugs.py`, nothing blocks, no deadline). None of these can give a wrong "caught":

- If a fixture breaks but the process ends with 0, the bug is "missed" and not "invalid". The run still fails.
- The same happens if a run ends early with code 0 after a passed test.
- "Fails without a bug" is also shown if the tests were only skipped or did not end in time.
- The first import of the package in a copy needs a time limit.

## Day 29: the shared list, the AI order and the measuring of versions 9 to 18 (30 December 2026)

Decided by the user before any measuring, coding or comparison run. Where this differs from "Overview of Days 27 to 31" and from the decision of 29 December ("8 nearest versions"), this section counts.

**The shared list**

- All three searches get the same list: the nearest installable versions of the packages that the failure names, **at most 18 places in total**. All have the same 8 tries, second checks and 600 seconds.
- Reason: with 8 versions and 8 tries, the repair rate cannot differ if the failure names one package.
- The user first wanted 20. A search may generate 24 candidates, and its first batch 18 (Day 14). More would change the published limits and make the check of the saved G2 evidence fail. So the number comes from the
  old limit. **Nobody looked at which version repairs which case.**
- A longer list is cut once, before any search sees it: the nearest version of each package in turn. One package gets 18 places, two get 9 each, three get 6 each.
- The older single-pass method keeps its 3 versions. The hybrid search keeps its order and its 3 tries of the rules.
- With several packages, the ranking still decides what is tested first, so one package can use all 8 tries. Known limit, accepted by the user.

**The order of the AI search** (`--strategy ai` only)

- The AI is asked after every failed try, as long as its limits allow it, and its newest answer is tested first. Older suggestions stay in the queue. This replaces the rule of Day 25, "when no candidate waits".
- Reason: the newest answer knows the failed tries. With the old rule the feedback came too late, and older and newer suggestions almost never met.
- **If a question cannot be asked or fails** (request limit, token limit, rate limit), the search goes on with the waiting suggestions.
- **The stops of Day 27 still end the job at once,** also with suggestions waiting: a payment demand, an answer from a wrong model and an own key. Both rules get tests.
- A job that goes on after a rate limit can still have `comparison` "unavailable". `comparison` still decides first.

**Measuring the versions 9 to 18** (rules fixed before the measuring)

- The ten harder cases were measured only for the pin and its 8 nearest versions. "No repair exists" was never checked for later versions, which the searches can now reach.
- The user measures them with the same script rules as before, on the saved index data of the first measuring, so that the positions stay the same. The searches do not run on these cases before that.
- **No frozen case file changes, and no case is dropped or moved to another group.**
- **If a "no repair exists" case has a working version among 9 to 18, it counts as repairable in the main repair rate, for all three searches. The rate without these cases is reported too.** "Working" means what it
  meant in the first measuring.
- These cases are recorded in a new file outside `benchmarks/harder-cases`, because no file may be added there after the freeze. The file names only the cases, with no version and no position. It is added when the
  code of the searches is final, after Day 29 and before the protocol is frozen.
- **Kept separate:** a session that works on the searches does not open or use these results, and is not told them. They must not influence the ranking, the prompt or the limits. They are saved inside the
  private folder of the first measuring, which our settings already block.

**The cases of Day 31**

- The 10 harder cases (7 with a repair, 3 without), `py-psutil-arm64-repair` and `py-ormsgpack-arm64-repair` as easy cases, and `py-orjson-ppc64le-compatible` as the compatible control: 13 cases, 39 jobs in one round.
- The easy cases were used during development. They are reported separately, and the report says so.
- Controls do not count in the repair rate. A false repair of a control is reported separately.
- **To be said in the results:** in groups A and B a working version is among the 8 nearest. These groups can mostly show differences in tries and time, not in the repair rate.

**The AI limits against the free limits** (Gemini `gemini-3.5-flash-lite`, limits checked on 26 December 2026)

| | One job | Pilot, 24 AI jobs | Evaluation, 144 AI jobs | Free limit |
|---|---|---|---|---|
| Requests, at most | 8 | 192 | 1,152 | 500 a day, 15 a minute |
| Tokens, at most | 30,000 | 720,000 | 4,320,000 | 250,000 a minute, no daily limit shown |
| Days needed | - | 1 | 3 | 62 jobs a day, because a job starts only with 8 requests left |

- The compatible control sends no AI request, so 12 cases with 2 searches give 24 AI jobs. Repeated "unavailable" jobs are not included.
- On Day 31, before the protocol is frozen, the user checks the free limits again and sees this table with the new numbers and with the real use of our live runs. **After the first comparison run, no limit changes.**

**Two pull requests for Day 29:** first the shared list and the AI order, then the fixed versions. The change of the measuring script is a task of its own, in another session.

## Measuring the positions 9 to 18: how the script does it (30 December 2026)

The plan and four additions were approved by the user before coding. Nothing is measured yet.

- **`measure_harder_cases.py --later-positions-from <results folder of the first measuring>`** measures only the positions 9 to 18 of the ten frozen cases. It needs no private plan and reads
  no group. Without this option the script works as before.
- **Before the first container,** every frozen case file and all saved index files are compared with `freeze.json`, the image with the one in `case.json`, and the 8 nearest versions with the run folders
  of the first measuring. If something is missing or different, the script stops.
- **The positions** use the same sorting as the first measuring. A test checks with made-up versions that the searches sort in the same way, except for `.post0` (see the known limits).
- **The results folder** may be a new folder inside the first one. The first folder itself, its `runs` and `index`, other folders with files, and links to other folders are refused. The first folder is only read.
- **`private_files_sha256` in `freeze.json` covers the private files from before the freeze.** It does not cover the new folder with the results of 9 to 18.
- **Slow repairs:** a "no repair exists" case with a working version counts as repairable, also if it is slow. The summary marks it if the first install of the pin, one try and its second check need more than
  600 seconds. The time of the pin is read from the first measuring. The mark is for the report and does not change the count.
- **Results are not changed by hand.** "memory", "timeout" and "unstable" count as not working, as in the first measuring. The summary lists them, and the user looks at them only for the report. If such a
  result looks wrong, the user decides before any search runs on the case.
- **The screen** shows the case and the number of saved runs. At the end it says only that the measuring is finished, not whether a case has changed.

**What blocks:** wrong positions, a wrong "works", a changed file of the first measuring, a result on the screen, unsafe container use.

**Known limits:**

- The index data of a missing dependency that is not in the frozen data is downloaded and saved in the new folder, as in the first measuring. It never changes the positions.
- pip installs from the package index of today. If a version was removed since the first measuring, the run is "not measured", and the script stops after three repeats.
- The time of the pin has no public hash. It is saved in the settings of the new folder, so a later change is noticed there.
- The limits that the first measuring already had stay: a slow network counts as a timeout, and a restart repeats a "not measured" run without the pause.
- **After the independent review (nothing blocked):** four missing tests were added. These limits stay:
  - An extra run in the progress shows that two runs of a case disagreed, but not which version or result. So the screen output must not reach a session that works on the searches.
  - If the very first start dies while it writes its settings, the folder is refused later. Choose another new folder.
  - A mistyped path such as `runs \new` (with a space) is not refused. It could add a new folder there, but changes no existing file.
- **After the Codex review (three findings blocked, all fixed):**
  - A saved run is used only if its case and version fit its folder. Otherwise the script stops. This also applies to the way of measuring without the new option.
  - If the first two runs of the pin disagree, the third one must be there. Otherwise the script stops before any container.
  - A leftover temporary file is removed before a new one is written, so a hard link cannot change a file of the first measuring.
- **Known limit from Codex: `.post0`.** The measuring treats `1.1.post0` like `1.1`, the searches count it as a little further away. So a few neighbours can change places. The script keeps the order of the first
  measuring. Nobody checked whether one of the ten packages has such a version.
- **Deliberate bugs, caught on the first try:** 20 of 20 from Claude, 16 of 21 from the independent review, 6 of 7 from Codex. Tests were added for all missed ones except a second check of the case files, which a
  later check repeats. On the final code, all 31 in our list were caught.

## Day 29, part 1: how the shared list and the AI order work (30 December 2026)

Full process, because it changes the search. Before coding, the user approved the points marked with (U). They complete the rules of the section "Day 29: the shared list, the AI order and the measuring of versions 9 to 18".
The measuring of the versions 9 to 18 is finished. This session did not see its results, and used none of the ten harder cases.

**The shared list** (`shared_versions` in `search_candidates.py`)

- The rules, the tools of the AI and the first message to the AI all read this one function. It sorts all installable versions, takes the nearest of each package in turn, and stops at 18 places.
- **Only packages that the failure names (U).** The AI could change every plain pin of the project before. **This removes a real ability of the AI.** Reason: the frozen cases were measured only for the named packages, so
  nobody knows whether a change of another package repairs them. **The results may only claim how well each strategy chooses from the same list,** not how good an AI without this limit would be.
- **More than 8 named packages (U):** all three searches refuse them before any request to the index or the AI. Every package that the failure names counts, also one that cannot be changed or was changed already. If one of them is no line of the project, the job ends as `unsupported`, as before, also without any request. The job ends as `resource_limit`. Before, the hybrid search asked the AI then.
- **The first message holds the list (U),** with the same details for each version as `list_versions`, for `ai` and `hybrid`. So one request can be enough for one question. Before, two were needed, and a job had only 4 questions.
  The tools are still offered. If the hiding rules would change the message, it does not count as shown, and the AI must call `list_versions`.
- The instructions to the AI changed only where they say where the versions come from and how many suggestions an answer may have (below). The privacy notice now also names the versions that can be installed and how many were left out.
- If every version of the list was tested, or the list is empty, no request is sent. The record says `nothing_left`.

**The package index** (`JobIndex` in `python_index.py`)

- One answer for each package and job, also if it is an error. The rules and the AI read the same one. The single-pass method still asks by itself.
- **A temporary error is tried once more, at once (U):** no connection, a timeout, HTTP 408, 429 and 5xx. Others, such as 404 or a broken answer, are not. If the time of the job is over, this says nothing about the index and is not remembered.
- **If one package has no answer and nothing is repaired, the job ends as `infrastructure_unavailable` (U),** also if a limit or the time ended it. A repair, a rejection by the oracle and a cancellation keep their status.
  A limit of the AI or the end of the time cannot hide a failure of the index that is already known.

**The order of the AI search** (`--strategy ai`)

- After every failed run the AI is asked, and its newest answer is tested first. Inside one answer, its own order counts, and also decides who gets the last places of the 24.
- If the failure of a changed project was already answered with something new, the original failure is not asked about again after the same run. This saves a request.
- **A version that still waits can be suggested again (U).** It moves to the front and needs no new place. A tested version stays refused.
- After the last run no question is sent. If versions of the list are then still untested, the job ends as `resource_limit`, as for the rules.
- The hybrid search keeps its order: 3 tries of the rules, then the AI by the shared ranking, then the rest of the rules.

**Requests and tokens** (fake services, 18 places, 8 failed tries; the same for 1 and for 3 packages)

| Suggestions in each answer | Answers of the service | Tries | Questions | Requests | Tool calls | Tokens counted |
|---|---|---|---|---|---|---|
| 1 | ordinary, with 1,000 in and 120 out (assumed) | 8 | 8 | 8 | 8 | 8,960 |
| 1 | 1,500 in and the full 2,000 out | 8 | 8 | 8 | 8 | 28,000 |
| 1 | no numbers at all, so the full reservations count | 7 | 7 | 7 | 7 | 26,223 to 28,308 |
| 2 | ordinary, with 1,000 in and 180 out (assumed) | 8 | 6 | 6 | 10 | 7,080 |
| 2 | 1,500 in and the full 2,000 out | 8 | 6 | 6 | 10 | 21,000 |
| 2 | no numbers at all | 8 | 6 | 6 | 10 | 22,127 to 23,905 |

- **With 2 suggestions in every answer, 5 answers are used.** The sixth reaches the limit of 10 tool calls and is not used. The waiting suggestions are still tested, so all 8 tries are made.
- If the AI calls `list_versions` anyway, one question needs 2 requests again, and a job has at most 4 questions.
- The hybrid search needs less, because the rules make the first 3 tries: 2 to 5 requests in the same measurement.
- In our recorded live runs, every accepted reply had numbers. The limits of 8 requests, 30,000 tokens and 10 tool calls stay.

**At most 2 suggestions in one answer** (decided by the user on 30 December 2026, before any live or comparison run with this code; for `ai` and `hybrid`)

- The prompt asks for at most 2 suggestions, the best one first. Before, it asked for all of them. Nothing else in it changed.
- **If an answer has more, the first 2 are used and the rest is ignored.** Ignored suggestions are no tool calls, need no place and never end the job. Their number does not matter: the limit of 32 parts for one reply counts without them. `ignored_suggestions` in the record of each failed install counts them. They have no
  place in the order of the AI, also if the whole reply was refused.
- Reason: every suggestion is one tool call, and a job has 10. An answer with 11 or more was refused as a whole, and the job ended with no try at all. The independent review found it. That would have been a fault of our
  limits, counted as a failure of the AI. With few suggestions in one answer, the AI also sees more results before it chooses again.
- **An ignored suggestion is still searched for credentials.** One of the user's own keys ends the job, and any other credential refuses the whole reply, as in every reply (Day 22). Other mistakes in an ignored
  suggestion do no harm.
- If the first 2 were both tested before and others were ignored, the AI is asked again, because an ignored one can be new (the same reason as on Day 26).

**Changed results in the recorded searches.** 240 searches (five recorded failures, index working or not, with and without an oracle, four patterns of runs, three strategies) on `main` and on this branch. The fake AI gives 2 suggestions in each answer. 100 are the same. The others differ for these reasons only:

- The rules test up to 8 versions instead of 3. So the fifth nearest version is now found, and a search without a repair ends as `resource_limit` instead of `exhausted`.
- The AI search tests in the order of the AI. If the AI puts the right version last, it needs more tries than before.
- With a list that is empty or an index that failed, no request goes to the AI (before: 5). The status is the same.
- **Repairs that need two packages have fewer tries.** If the first change leads to a failure of another package, the rules used to test 3 single changes and then 7 pairs. Now they test 8 single changes, and only the 2 extra
  runs are left for pairs. The first list also uses 18 of the 24 places, and the first later failure the other 6, so a pair with the second nearest version of the first package is never made. In a made-up project with two
  packages, `main` repairs 7 of 28 pairs and this branch 2. The AI search uses places only for its suggestions, so it can reach pairs that the rules cannot. **No result may be claimed for repairs that need two packages.**
  The ten frozen cases need one package only. **Accepted by the user as a known limit for now. Deadline: fixed or decided again before the engine freeze on Day 52.**

**What the tests changed on purpose:** the 3 versions became 18, packages that the failure does not name are refused, the order of the AI counts, and an index failure without a repair is "unavailable". `tests/test_shared_list.py` is new.

**Known limits:**

- If the first list fills 18 of the 24 places, 6 are left for later failures. In the hybrid search 3 of them are for the AI.
- Because of that, a hybrid search whose AI has no idea can differ from the rule search in the 2 extra runs (never in the 8 normal ones).
- A search without a repair takes longer than before, because it tests up to 8 versions.
- `rule_could_try` is now true for every suggestion, and a repair by the hybrid search almost always has the label `hybrid`, because the rules offered the same version. **`first_difference` and the place say what the AI changed, not the label.**
- The second request to the index follows at once, without a pause.
- `scripts/run_g3_live.py` waits until Gemini has called `list_versions`. Gemini has no need for that now, so a new G3 run may not reach the simulated rate limit. The saved record stays valid.

- The reason of an AI search that ended at the limit of the runs does not say that the AI was missing for later questions. `comparison` says it.
- When all 24 places are used, the AI is not asked again, although it could move a waiting version to the front.
- After a switch of the provider, a waiting version that the second model suggests again is still credited to the first one. This cannot happen in the comparison.

- The provider data of an ignored call (such as a thought signature) is searched only for the user's own keys, like all provider data (docs/ai-provider-contract.md). It is thrown away with the call, so it is not sent on.

- If the AI answers without an idea exactly when the time ends, a known failure of the index can still be reported as `timeout`. The recheck saw it only at exactly 600.0 seconds, not at 599.0 or 600.5. No repair is lost or invented.

**From the Codex review (four findings blocked, all fixed):** packages that cannot be changed did not count towards the 8; a limit or the end of the time could hide a known failure of the index; an answer with more than 32
suggestions was refused as a whole; and ignored suggestions of a refused reply got places in the order. While fixing the second one, Claude found one more way: a list that came after the end of the time lost its mark. The independent recheck of the fixes found nothing that blocks.

**Deliberate bugs, caught on the first try:** 8 of 8 from Codex, 11 of 13 from Claude for the fixes after it (the other two have tests now), 8 of 9 from the recheck (the ninth changes no result), 22 of 23 from Claude, 17 of 22 from the independent review. Tests were added for all six. On the final code, all 68 in our list were caught. For the rule of 2 suggestions, which was built after that review, 8 of 9 from Claude; the ninth has a test now.

**Live runs by the user on the final code (30 December 2026):**

- **The five G2 cases:** all have the same result and the same repaired version as in the saved evidence, and the checker passed. Only the length of the list changed: orjson 18, ormsgpack 14 and psutil 11 instead of 3 each. Every repair
  worked with the first version, so this does not show how the search goes on after a failed try. The saved evidence was not replaced.
- **One AI run on `py-ormsgpack-arm64-repair` with its oracle:** `verified` with ormsgpack 1.13.1, 1 try, 1 request, 641 tokens (Gemini `gemini-3.5-flash-lite`), no switch, no input above our estimate. The list in the first message was
  enough. The AI did not call `list_versions`.
- **The AI chose a far version, the rules the nearest one (1.4.2).** Both passed the same oracle. A repair with a far version changes more than needed, and the number of tries does not show that. The prompt was not changed because of it.
- The reports are outside the repository, in `E:\rp-logs\p65-g2` and `E:\rp-logs\p65-ai-ormsgpack`.

**Version distance and number of changes: a requirement for the Day 30 protocol** (decided by the user on 30 December 2026). The Revision 4 plan already lists version deviation and edit count as secondary measures. The comparison
must therefore report these for `rule`, `ai` and `hybrid`, for every repair by the search:

- the distance in places in the shared list from the original version (the nearest version of a package is place 1)
- whether the major, minor or patch number changed
- the number of changed packages

The verified repair rate stays the main measure. For a repair with several changed packages, the protocol must say how their distances are reported.

**Proposal for Day 30, not approved and not built: tell the AI that a smaller change is better.** The prompt does not say it today. Only the description of `list_versions` says "nearest first". The rules already prefer near
versions through the shared ranking. One sentence for `ai` and `hybrid`, which share the prompt: "If several versions seem equally likely to work, suggest the one nearest to the current version, because a smaller change is better."

- **Where the idea came from:** the live run with ormsgpack above. ormsgpack is also comparison case 12, so the report must say this.
- **The reason is the measure in the Revision 4 plan,** not the result of that case.
- If it is approved, it is built before the protocol is frozen and before the first comparison run. The requests and tokens are then measured again, and the live AI run is repeated.

**Later, not planned yet:** "the AI may change packages that the failure does not name", as an experiment of its own with its own cases.

## Day 29, part 2: fixed versions (30 December 2026)

Full process, because it changes container runs and the search. The user approved the points a) to d), three additions and the rule for pip conflicts before they were coded. This session opened no private folder and ran no search on a harder case.

**Two fixed inputs for all 13 comparison cases** (`fixed_versions.py`, option `repair --case ... --fixed-versions <folder>`)

- **Upper limits:** a constraints file for pip (`PIP_CONSTRAINT`), mounted read-only outside the project. It applies to the first install, every try, every second check and the oracle.
- **Saved index data** of the tested package, byte for byte the data of the measuring. It is read instead of the live index.
- Both are read once and compared with `benchmarks/fixed-versions.json` before the first container. A changed or missing file stops the job. After that, only the checked bytes in memory are used.
- `rule`, `ai` and `hybrid` get the same files. The report holds the hashes, the missing index data and the runs under the conflict rule (`fixed_versions`). These fields are optional, so older reports of version 2 stay readable. Version 1 is unchanged.
- **Without the option nothing changes:** the container arguments are the same, and the live index is asked as before. One status follows the rule of part 1 more exactly: if the live index gave no answer and a candidate passed only once, the job is "unavailable".

**One shared source of the limits (a).** The limit of a package is its highest version in all saved package lists of all cases: the first measuring, the positions 9 to 18, and new lists of the three easy cases. Each case gets this
list without its own tested package. Reason: a list made per case could show which case had no working version. "No" in the coverage check means only a defect, never a measured result.

**Hashes that cannot be guessed (b).** Every limits file starts with a line of 32 random bytes. The repository gets only the hash of each case's limits and of the index data of its tested package. **After the final evaluation the
limits files are published with their random lines,** so that others can check the hashes.

**The easy cases (c).** The user's script installs every version of the shared list once for the two repair cases, and only the pin for the control. It runs no test and no oracle.

**`packaging` is never limited below 26.4,** for all cases alike, because every oracle first downloads exactly `packaging==26.4` under the same limits.

**Missing index data (d).** The live index is never asked instead. Waiting candidates are still tested. **The recorded rule of "Day 29, part 1" applies everywhere:** a repair, a rejection by the oracle and a cancellation keep
their status, everything else ends as "unavailable", also after a reached limit, the end of the time, or if a candidate passed only once because no second check was left. The report always shows which data was missing and which limit stopped the job.

**pip conflicts while limits are active.** pip names a line of the project although a limit can be the cause. Its text cannot show whether a limit blocked a usable version or no usable version exists.

1. pip reports a conflict and lists a `(constraint)` line: the failure names no package. The try counts as failed, and waiting candidates go on.
2. The list "The conflict is caused by" is missing or cut off: the same.
3. A conflict without a `(constraint)` line is handled as before.
4. Other messages, such as a missing pin, are handled as before.
5. The report marks each run under rule 1 or 2 (`limit_conflicts`, `limit_conflict_runs`). **The Day 31 results show this number for each strategy.**

- Based on 12 real installs with pip 25.0.1, recorded by the user in two rounds (`tests/fixtures/pip_limits`). All 12 are tests.
- **The cost:** most dependencies have a limit, so the rule can hide most real conflicts between project lines while limits are active. **No result may be claimed for repairs that depend on such conflicts.**
- In the recorded real conflicts between two lines, the reader names no package even without limits, because pip prints line numbers there.

**A lost package index is no conflict.** If a package has a limit and pip cannot reach the index for it, pip reports a conflict with the limit and not "from versions: none". Such a run is "unavailable", as without limits, and does not
count as a run under the rule. It is recognised by pip's last retry for a package in the `(constraint)` lines, or for any package if the list of causes is cut off. The independent review found this; it would have counted a network problem
as a failed version.

**Waiting for a provider** counts towards the 600 seconds. The report of an AI job has two measured totals: `pause_seconds` and `request_seconds`. A request counts from the moment it is sent, without our own checks before it. A cancelled job can miss its last pause or request in them.

**The user's script** (`scripts/make_fixed_versions.py`: `easy`, `build`, `check`) only reads the private folders and writes only to a new folder outside the repository. The screen shows no version, package list, group or reason, also
after an error; reasons go to `reasons.txt` in the output folder. It never downloads an image. The user copies the hash file into the repository.

**For the Day 30 protocol:**

- **A check that the user runs before the freeze:** it compares the package named by the first failure of each failing case with and without the limits, and prints only "same" or "different". It must also say "different" if a
  failure names a package without the limits but none with them. "Different" blocks the comparison.
- Jobs that are "unavailable" because of missing index data are not repeated. They stay in the total as not repaired and are listed separately. This is an exception to "every 'unavailable' job is repeated in the same way":
  saved data does not change.
- **Open question: jobs with a try that was lost to an outage.** The AI search stops there as "unavailable" and is repeated. The rules and the hybrid search go on and can end as "not repaired" with one version "without a result", so they
  are not repeated because of their outcome. This was so before this task. The protocol must treat such jobs in the same way for all three.
  **[Answered on 31 December 2026, see "Day 30, part 1".** Such a job had an outage and is repeated, for all three searches alike, also if only one try was lost. Reason: the searches end differently after a lost try, so their ending cannot decide. No comparison job had run yet.]
- `--case` accepts only `benchmarks/cases`. How the harder cases start belongs to the comparison script.

**What blocks:** a run without the limits, different inputs for the strategies, a silent use of the live index, a private value on the screen or in the repository, a changed result in normal use.

**Known limits:**

- Dependencies that were never installed in any measured case have no limit, so newer versions of them can still change a result.
- The package files themselves are not saved. If a file is removed from the package index, an install can fail.
- **Build tools:** pip 25.0.1 also applies the limits to packages that are only needed for building. But these do not appear in the package lists, so they usually have no limit. The comparison installs only wheels and builds nothing.
- **A pre-release in a saved list** gives a limit such as `<=2.0rc1`, and pip then accepts pre-releases of that package. It is the same for all strategies.
- If a measured version was installed but its package list was not saved, its dependencies may have a lower limit. `reasons.txt` names such runs, and the screen does not.
- If pip's last retry for a package works and the same package then has a real conflict with its limit, the run is "unavailable" and not a failed try. This is rare and cannot create a repair.
- **An outage that is still missed, also without limits:** pip loses a package without a limit that several versions of another package need. It then prints a conflict without a limit and without "from versions: none".
- The retry lines in the tests are made up in the shape that pip prints. No real outage with limits was recorded.
- **`pip --isolated` ignores the limits** (Codex). No file of our Python cases uses it, a test checks this, and the oracles and cases are frozen. A project of somebody else could do it, but the limits are only for our cases.
- An outage in the second `pip install` of an oracle would look like a rejection, because the frozen oracle returns 1 for every failure there. That call finds everything installed and asks no index, and the oracle
  tests the network directly before it. The same is true without limits.
- pip's own words decide about rule 1 and 2. Another pip version needs new recordings.

**Tests changed on purpose:** the exact AI record in `test_ai_failover.py` has two more fields, and `test_g2.py` leaves out the new field when it turns a new report into version 1, and the list of options in `test_run_g3_live.py` has the new one. The saved G2 evidence is unchanged, and its check is green.

**Deliberate bugs, caught on the first try:** 26 of 27 from Claude. The missed one (missing data in the report of a job cancelled during the search) has a test now. 13 of 26 from the independent review, 14 of 15 from Claude for the fixes after it (the last one stopped pytest and is caught now), and 6 of 9 from its recheck of the
fixes. Two of these three have tests now; the third changes no result. 6 of 7 from Codex; the seventh was caught by another test. 8 of 8 from Claude for the
fixes after Codex, and 13 of 15 from the independent recheck of them, which found nothing that blocks. The other two have tests now.
On the final code, all 54 in our list were caught.

**Private steps by the user (31 December 2026):** limits and index data were made for all 13 cases, and the coverage check ended with "all covered". `benchmarks/fixed-versions.json` holds the hashes, and a test checks that it
holds only names and hashes and that the ten index hashes are those of `freeze.json`. Full suite after that: 8584 passed, 10 skipped.

**Live runs by the user (31 December 2026):**

- **With limits and saved index data:** psutil `verified` with 6.1.1 on the first try, and the orjson control "compatible". No index data was missing, and no limit caused a conflict.
- **One AI run on ormsgpack with both:** `verified` with 1.13.1 on the first try, 3 requests. Gemini timed out twice after 60 seconds, then Groq answered (`switched`, so "excluded" from any comparison).
- **The five G2 cases, first run: stopped, no result.** Run one by one, both controls were as expected, and the three repair cases ended "unavailable" because the package index did not answer. IPv6 did not work on the laptop, IPv4 did.
  Python tries the IPv6 addresses first and uses up its 30 seconds there. The index client is the same as on `main`, and "unavailable" is the right ending. The first run stays recorded here.
- **The five G2 cases, repeated with a working connection:** the checker passed. All five have the same result, the same repaired version and the same diff as in the saved evidence. Only the length of the list differs from it, as since part 1
  (orjson 18, ormsgpack 14, psutil 11). The saved evidence was not replaced. The reports are outside the repository, in `E:\rp-logs\p66-g2`.
- **Known limit:** the index client does not change to IPv4 when IPv6 hangs. Jobs with saved index data do not need the live index, but pip in the container and the AI providers still need a connection.

**From the Codex review** (seven findings called blocking): one blocked and is fixed: a candidate that passed only once ended as "not repaired" although index data was missing. Four were real but small, and are fixed too: the
request time also counted our own checks; `check` accepted a limit without a source and a file that is too large for a job; wrong options were repeated on the screen; and the direct single-pass method did not notice a lost index
(the command never uses it alone). A refused output folder now also keeps its notes. Two cannot happen: the AI never gets the tool `read_failure`, so it cannot see the versions in pip's log; and the outage in the oracle above. `--isolated` is a known limit. Tests were added
for the missed ones, except the access rights of the limits file, which cannot show on Windows.

## Day 30, part 1: rules for the comparison, and what `p67` builds (31 December 2026)

Decided by the user on 31 December 2026, **before any comparison job had run.** Full process: it touches requests to AI providers, the search, what counts as a repair, and research evidence.
Where this section differs from an older one, this section counts. The old text stays, and each replaced rule is marked in its place.

**What replaces what**

| Older rule | Now | Reason |
|---|---|---|
| "Day 27" and "Day 28": decide by `comparison` first, and never count such a job as a repair | `comparison` is still read first, because it decides about the repeat. A verified repair counts in the cases under "A repair although something failed". | Two clean runs and the oracle passed, so the repair is real. The old rule was made before there were repeats. |
| "Day 27": in the fixed-model mode the waiting suggestions are tested, and then the search ends as unavailable | Replaced only for a wrong, refused or cut-off answer: the rules go on. It stays for outages, and all hard stops stay. | A wrong answer is the work of the model, and the hybrid search is built to go on with the rules. An outage says nothing about the search. |
| "Overview of Days 27 to 31": every "unavailable" job is repeated in the same way | Only a recorded technical outage is a reason for a repeat, never the result. | A wrong, refused or cut-off answer is the work of the model. |
| "Day 29, part 2", open question: jobs with a try that was lost to an outage | Answered: such a job had an outage and is repeated, in the same way for all three searches, also if only one try was lost. | The searches end differently after a lost try, so their ending cannot decide. |

**The ten decisions**

- **D1. IPv4 when IPv6 hangs,** for all strategies alike. The report records when it happened.
- **D2. One new sentence in the prompt,** the same for `ai` and `hybrid`: "If several versions seem equally likely to work, suggest the one nearest to the current version, because a smaller change is better."
  The comparison report says that the idea came from the ormsgpack run, and that ormsgpack is comparison case 12.
- **D3. The fixed model must pass a test before the freeze:** 20 requests with made-up tasks, never one of the 13 cases, and at least 19 usable answers. The test never shows whether a suggestion is good. A failure of the network does not
  count. If the network was fine, the test is repeated once, at least one hour later. Then the next model takes it. The order is Gemini 3.5 Flash Lite, Gemini 3.1 Flash Lite, Groq gpt-oss-120b. One model is used for `ai` and `hybrid` in the whole pilot. If it changes after the start, all their
  jobs start again, and the old results are kept and reported.
- **D4. Only a recorded technical outage is a reason for a repeat,** also if the job found a repair. The last run counts, not the best one. All earlier runs stay saved and are reported.
- **D5. At most 2 repeats for each job,** for all reasons together. After that, a job without a repair counts as not repaired and is listed separately. Missing index data is not repeated. An empty daily limit is no outage: 8 requests must be left before a job starts, otherwise the script waits. If the limit runs out in the middle of a job, the job starts again from the beginning the next day, without using up a
  repeat, and the stopped run stays saved.
- **D6. The order of the jobs is random,** and it is saved with its start number before the first job.
- **D7. Several changed packages:** each distance is listed, and the largest one counts. Distance, tries and time are reported for all jobs, and again only for the cases that all three strategies repaired.
- **D8. One round for the pilot.** It tests the method and shows no final winner.
- **D9. Two pull requests:** `p67-d30-connection` for what changes the product, then `p68-d30-comparison` for the script.
- **D10. The user makes the file with the cases that only a version of 9 to 18 repairs,** with a script on the private results. It writes only case names, after the searches and the prompt are final and before the freeze.

**Repeats and timeouts**

- **A wrong, refused or cut-off answer of the model is not repeated.**
- **A cancelled job is repeated.** It uses up one of the 2 repeats, needs a written reason, and all its data stays saved.
- **After every timeout of an install or a test, the same check of the connection and Docker runs,** for all strategies, and its result is saved with the time. If the check passes, it is a failed try. If it fails, it is an outage. The searches do not change.
- A refused login or an unknown error stops the whole comparison, and the user decides. So does every hard stop.

**Slow repairs:** the script for D10 stops while a check is open. The user's check only confirms that the version really worked under the rules of the measuring. Slow or not does not change the count. The report names slow cases.

**Free limits:** the 192 requests and 720,000 tokens of the pilot must fit into at most 2 days, and a job waits at most 1 minute because of the limits for each minute. Groq does not pass this today. If neither Gemini model passes, the comparison waits, and
the rule is not loosened. The limits are checked again before the protocol of the final evaluation is frozen.

**A repair although something failed** (for the run that counts, and for all three strategies)

- **The last allowed run had an outage and a verified repair:** it counts as repaired and is marked. Its tries and time are left out of the comparison.
- **The model gave a wrong, refused or cut-off answer, and a repair is still verified:** it counts as repaired and is marked. There was no outage, so its tries and time count.
- **Hybrid:** the same if a version of the rules is verified after such an answer. The report says who suggested it (rules, AI or both), and lists these repairs separately from the AI's own.
- **A payment demand, a wrong model or an own key:** the job ends at once and never counts as repaired.
- The comparison report also shows the repair rate without the marked repairs.

**The hybrid search after the AI failed**

| What happens to the AI | Fixed model | Normal use |
|---|---|---|
| 1. wrong, refused or cut-off answer | **the rules go on (new)** | the rules go on |
| 2. outage, timeout or rate limit of the provider | the rules do not go on. Waiting suggestions of the AI are still tested. Without a repair the job ends as "unavailable". | the rules go on |
| 3. the job's own limit of requests, tokens or tool calls | the rules go on within the remaining tries and time | the rules go on |
| 4. payment demand, wrong model or own key | the job ends at once | the job ends at once |

- **Normal use does not change:** the rules always go on, except after a hard stop.
- A refused login, an empty daily limit, a missing model, a refused request (HTTP 400) and an unknown error are not a wrong answer. With a fixed model the rules do not go on after them, as before.
- If a request and its retry fail for different reasons, the last failure decides.
- **The comparison report must say that the behaviour during outages was not part of the comparison.**
- **Checked again before coding, with fake services:** 18 kinds of failure in both modes. 16 of them were tried with and without a waiting suggestion, the token and tool call limits only without. Only row 1 with a fixed model differed from this table.

**Built in `p67`:** D1, D2 and row 1 with a fixed model. Everything else above belongs to the comparison script and the protocol (`p68`).

**Four additions, approved with the coding plan (31 December 2026)**

- **A reply that the connection cuts off is an outage (`unavailable`), not a wrong answer.** Found while planning: Python reads a reply with an announced length to its end without an error, also if bytes are missing, so it became `invalid_reply`. The hybrid search would have gone on, and the job
  would not have been repeated. Now the announced length is compared with the bytes received, before anything reads them. This also applies to the AI search: after such a cut it waits 2 seconds before its one retry, and does not tell the model that its form was wrong. The retry counts as one of the 8 requests.
- **`truncated` means only that the model itself stopped at its output limit.**
- **The Day 31 results show the seconds lost to dead IPv6 for each strategy,** and the check before every batch stops the batch if IPv6 is dead.
- **For `p68`:** a missing model (404) or a refused request (400) stops the comparison, and the job and its reason are saved. If the cause was in our code, the prompt or the choice of the model, all `ai` and `hybrid` jobs start again after the fix.

**How it is built (`p67`)**

- **`connection.py`** opens every HTTPS connection of our own program: for the index client and for all AI requests. The first address of the system is tried first, then IPv6 and IPv4 take turns. Each attempt has at most 5 seconds for the connection and TLS together, inside the same
  total time as before (15 seconds for one index request, which can be tried twice, and up to 60 for an AI request).
- A wrong certificate ends it at once. The request is sent only after TLS is ready, and only once. The TLS settings, the refused redirects and the ignored proxies did not change.
- **The report field `ipv4_fallbacks`** has one entry for each connection for which IPv6 failed and IPv4 was used: the host name and the seconds lost to IPv6. An empty list means that this never happened. Reports without the field were written before Day 30 and stay valid. The other
  direction is not recorded. pip in the containers is not covered.
- **For `p68`:** a script that starts the AI jobs itself must send through `JobService.send`. A caller that brings its own index client, as `run_g3_live.py` does, is not covered either. In both cases the list stays empty although IPv4 may have replaced IPv6.
- **A wrong answer or an outage:** the comparison reads `ai.ending_reason` with `wrong_answer` in `ai_failover.py`. The hybrid search uses the same function, so the two cannot disagree.
- **After a wrong answer with a fixed model** the search goes on as in normal use, and it also ends like it: without a repair as `infrastructure_unavailable` or `resource_limit`, and `stopped_by_ai` is false.

**Compared with `main`:** 1,952 searches with fake services (15 behaviours of the AI, both modes, up to six patterns of runs, index with one or two packages or without an answer, with and without an oracle). Only 68 differ, all of them hybrid searches with a fixed model after a wrong answer, as decided.
In the others only the counted tokens differ, because the prompt is longer.

**Requests and tokens after the new sentence** (fake services, 18 places, 8 failed tries, for 1 and for 3 packages)

- Every request reserves 68 tokens more. The numbers of tries, requests and tool calls are the same as in the table of "Day 29, part 1".
- Tokens change only if a service reports no numbers: 26,629 and 28,714 with 1 suggestion in each answer (before 26,153 and 28,238), 22,475 and 24,256 with 2 suggestions (before 22,067 and 23,848). The limits of 8 requests, 30,000 tokens and 10 tool calls stay.

**Known limits**

- If the system names an IPv6 address first, every new connection tries it first. Dead IPv6 then costs about 5 seconds for each request, up to about 40 for an AI job. A working address that needs more than 5 seconds is given up. Both accepted by the user.
- A reply that is cut and has no announced length cannot be recognised and stays `invalid_reply`. This also covers a reply that is cut inside its headers, because then no length was read. A reply in chunks is not affected: every cut that loses data was already `unavailable`.
- The seconds lost to IPv6 are a lower bound: if IPv4 failed too, no entry is written.
- A whole reply that is packed, although we ask for none, cannot be read and is `invalid_reply`, as before. No provider has sent one so far.
- The index client does not compare the announced length. A cut answer of the index is not valid JSON and is refused without a second request, as before. The comparison uses saved index data.
- The time limits end the waiting of the caller, not the thread behind it, as before. A late thread can still send its GET request to the index, which holds no key, and an open connection to an AI provider closes only when its own time is over. An AI request is never sent after its deadline.
- A wrong certificate ends one attempt at once, and nothing is sent. The index client takes it for a temporary error and asks once more, as before. Only a connection with a valid certificate is ever used.
- A cut reply counts as an outage also if its part is complete JSON that names another model or asks for payment. The retry then shows it. A real status 402 ends the job at once, as before.
- The part of a reply that is searched for keys can end in the middle of a key. That part of a key is not found.
- A job that is cancelled while a connection is opened still sends this one request, as before. No further one follows.

**Tests changed on purpose:** the exact type of the connection in `test_ai_adapters.py`, the new field when `test_g2.py` turns a new report into version 1, a reply that is too large in `test_ai_adapters.py` (now an answer with `lost`, no longer an error of `https_post`), and the sender in `test_run_g3_live.py`, which now also checks that the service passes everything on to `https_post`. The saved G2 evidence is unchanged.

**From the independent review (nothing blocked).** Fixed: one of the user's own keys in a cut reply did not stop the job any more, although it does on `main`. Now the received part is searched for keys first. Two missing tests were added: the TLS settings are really ours, and parts of a second are kept.
The other findings are in the known limits above.

**From the Codex review.** All three findings also happen on `main` (checked with the same made-up replies on both).

- Fixed: one of the user's own keys in a reply that ended with an error did not stop the job. Now every part that arrived is searched first, also after a reset, a timeout or a reply that is too large. `Answer.lost` holds the reason, and the part is used for nothing else. Without a key the failure is the same as before. The three live AI scripts still record such a reply as unanswered.
- Known limits: the late thread and the second question after a wrong certificate (see above). They cause none of the blocking results in AGENTS.md.
- **Neither can favour a strategy in the comparison** (checked with fake services and a fixed model). The late thread: the job goes on at once and does not wait for it, and its late answer is never used, so tries, time and status do not change. `rule` sends no AI request; `ai` and `hybrid` use the same code.
  The second question after a wrong certificate exists only in the client of the live index, and comparison jobs use only saved index data. For an AI request a wrong certificate ends the job after one request as "unknown", nothing is sent, and the comparison stops.

**Deliberate bugs, caught on the first try:** 26 of 26 from Claude, 27 of 30 from the independent review, 9 of 9 from Codex. For the fixes after Codex: 11 of 11 in `ai_http.py`, and 8 of 12 from the recheck. One of the four missed ones has a test now, the others are harmless or cannot be reached in practice. Two of the three missed ones have tests now. The third only turns off a setting for speed (`TCP_NODELAY`).

**Final code:** full suite 8742 passed, 10 skipped. All 39 deliberate bugs of Claude's list caught (two were missed at first, because their test had not been saved).

**Live runs by the user (31 December 2026), after the last code fix:**

- **Connection:** the package index and Gemini answered over IPv4 and IPv6.
- **The five G2 cases:** the checker passed. All have the same result and the same diff as the saved evidence. Apart from times, IDs and hashes, only the report version, the strategy field and the length of the list differ, as since Day 29. `ipv4_fallbacks` is empty in all five.
- **One AI run on ormsgpack with limits and saved index data:** `verified` with 1.4.2 on the first try, 1 request, 665 tokens, 16 seconds, no provider switched. Compared with the two earlier runs:

  | Run | Model | New sentence | Limits and saved index data | Chosen version | Requests |
  |---|---|---|---|---|---|
  | p65 | Gemini `gemini-3.5-flash-lite` | no | no | 1.13.1 | 1 |
  | p66 | Groq `openai/gpt-oss-120b`, after two timeouts of Gemini | no | yes | 1.13.1 | 3 |
  | p67 | Gemini `gemini-3.5-flash-lite` | yes | yes | 1.4.2 | 1 |

  The same Gemini model chose the far version without the sentence and a near one with it. This fits the purpose of the sentence. But it is one run each, the answers of a model vary, and p65 also had no limits and no saved index data. It proves nothing.
- **Not seen live:** a switch from IPv6 to IPv4 and a cut reply. Both are only tested with a fake network, and the switch also with real connections on this laptop, in the independent review.

## Day 30, part 2a: checks before the comparison, `p68` (31 December 2026)

Approved by the user with the coding plan. Part 2 is split: `p68` builds everything that runs before the freeze, `p69` builds `run`, `freeze`, `report` and the draft of the protocol. Both use the full process, because they touch AI requests, containers and research evidence.
No comparison ran, and nothing is frozen.

**Decided with the coding plan**

1. **A step that crashes or runs out of memory** is treated like a timeout: if the connection and Docker work directly after the job, it is a failed try, otherwise an outage. The report counts crashes and out-of-memory stops for each strategy.
2. **The script or the laptop stops during a job:** each start is saved before the job. A start without a report is an outage and uses up one repeat.
3. **The 9 trial jobs** before the freeze: `run --trial` accepts only psutil, ormsgpack and the control. It has its own folder and is never counted. Its results never change the prompt, the ranking or the limits. Only real bugs in the script are fixed.
4. **The repeated measuring** is compared with the first one by the script for the D10 file. "Different" blocks the freeze, and the old results are never replaced.
5. **Slow cases:** the user writes "yes" or "no" in a private file. "No" means that the version did not really work, and the case does not count as repairable. Without an answer the script stops and names only the file.
6. **Freeze (`p69`):** it saves the commit and the hashes of the code, prompt, limits, case files, index data, model settings and case order. `run` refuses to start if one differs or if a tracked file has changes that are not committed.
7. **Accepted known limits of the counting:** a killed oracle looks like a lost index and is an outage; a short network failure that is over before the check is a failed try; a timeout of the oracle ends the whole search, for all three strategies. The report shows how often each could have applied, if the program can recognise it.

**What stays from one job to the next** (checked in the code, for the protocol)

| What | Kept? |
|---|---|
| pip downloads and built files | no. `PIP_NO_CACHE_DIR=1`, and each try has a new container that is removed (`--rm`) |
| Docker images | the two pinned images stay the same. Nothing is built or pulled, so there are no new layers |
| index answers | only inside one job (`JobIndex`). Comparison jobs use the saved index data |
| files that Windows and Docker keep in memory, and the caches of PyPI's servers | outside our control. The first job of a case can be a little slower. The order of the strategies rotates from case to case, so this does not always hit the same one |

So every strategy starts with nothing installed, downloaded or asked before, in a new container from the same pinned image. The check directly before each job starts both images, so they are read from the disk before every job, also before the first. With a number of cases that cannot be divided by three, one strategy is first once more than another. This can change times a little, not whether a repair is found. We do not know whether Gemini keeps a repeated prompt for a short time. That could only change the times of AI and hybrid.

**Changes in `src/`.** The searches, the prompt, the tools and all job limits are unchanged.

- `GEMINI_31` in `ai_settings.py`: `gemini-3.1-flash-lite`, on the list of free models but not in `PROVIDERS`, so normal use never asks it. Google's page names it as stable, with function calling, and it ends on 7 May 2027 at the earliest. Its limits are from the user's page of 11 December.
- `AiJob(model=...)` only with `Mode.FIXED` and only for its one provider. `GeminiProvider` takes other settings only of Gemini.
- `JobService(more_cases=...)` opens a second folder of cases. No command sets it, so the normal command still refuses the harder cases.

**The commands** (`scripts/run_comparison.py`: `settings`, `check`, `first-error`, `model-test`; and `scripts/name_repairable_cases.py`)

- Paths are in `reproproof-comparison/settings.txt` in the user's home folder, which agents never open. The count of requests is there too, so that no other output folder starts a second count. The model tests are saved there as well, so that a new output folder cannot clear a waiting time. Only one command runs at a time.
- **Counter:** saved before sending, for each model, over the last 24 hours. A later time than now also counts, because the clock may have been set back. A damaged file stops, and never means zero, also if a name occurs twice in it. The number from AI Studio counts from the moment it is typed. If it is lower than our own count, it takes the place of our newest entries, so it is not forgotten together with older ones.
- **`check`:** the first address of each kind is tested, as the program uses it first. A host without any IPv6 address is "ok", because nothing is lost there. If IPv4 replaced IPv6 for the index request, it is "not ok". The short check around a job (`around_job`) also starts containers and asks the package index from one, because the network can fail only there. It takes a few seconds more for each job, the same for all strategies.
- **`first-error`:** runs `check` first, then only the install, with the container and the log reader of the product. Compared are the kind, the rule and the named packages. A case that installs in both ways is "different", because it should fail. "No answer" after two repeats blocks too. If neither failure can be classified, the answer is "no answer" as well, without a repeat. "No versions available" is a clear failure, although the product gives it the kind "unknown": it is "same" if both installs have this rule and name exactly the same packages.
- **`model-test`:** the product itself writes the 20 questions about made-up packages. Only the first question of a job is tested. A demand for payment, an own key or a refused login ends the test, and the script asks for the user's decision before the next one. After a failure only the connection to this provider is checked, so trouble with the package index does not excuse the model. Only a timeout, "unavailable", "unknown" or a late answer can come from the connection: two bad answers of another kind always count as failed. The result of a saved test is worked out again from its answers, and a file that disagrees stops the script. A test that was stopped after two bad answers counts as failed if the connection works.
- **The D10 script:** compares places, versions and outcomes of both measurings, only for the 10 frozen cases. Times are not compared, and neither are the groups, because they follow from the outcomes and the time. The groups of the first measuring stay valid. The list is written only if both are the same. A case that was slow in one of the two measurings needs the user's answer. The file for it has a part of the hash of the results in its name (`slow-cases-….txt`), so an old answer never counts for new results. Results of which even one run was copied are refused: a run of the repeat may not have the same end and the same seconds as a run of the old measuring. Times inside one measuring are never compared, because the clock of Windows moves in steps. Equal index data is fine. The files of the runs must fit the summary, so all four folders must be complete, with their `runs`. The script works each later summary out again with the measuring script itself, and stops if one disagrees with its runs.

**Repeating the measuring (user).** Use two new folders. Copy `index` and `index.json` of the first results into the first new one before the start, so that the same versions are measured. Then run `measure_harder_cases.py` with `--plan`, and after that with `--later-positions-from` and the first new folder.

**Known limits**

- Requests from elsewhere count only if the user types them. If the clock is set forward, old requests are forgotten too early.
- If a name has several addresses of one kind, only the first is checked.
- On other systems than Windows the power supply and the sleep mode are always "not ok".
- A lid that is closed or an empty battery still stops the laptop.
- The later measuring asks today's index about other packages when it confirms a missing version. The tested packages use the frozen data.
- The model test does not cover longer conversations with tool results.
- The connection is checked once, after the last request of the model test. A short failure that is over by then counts against the model. A test that is "not counted" can be repeated at once and without a limit. Every test stays saved.
- If the program crashes after two bad answers and before the check of the connection, the test does not count and the user is asked. It counts as failed only if two of the bad answers did arrive.
- If the program crashes after all 20 answers are saved and before "passed" is saved, the test is read as interrupted and must be done again.
- Copied runs are found by their saved time. Someone who changes these times by hand is not noticed.
- Ctrl-C during the model test waits for the current request, at most about a minute. If the program or the computer stops between a request and the saving of its answer, the answer is lost. The request is counted, and the next start asks the user to look at the provider's page. It is never an automatic pass or fail.
- A test that already had two bad answers and then ends with a payment demand or a refused login is "stopped" and not "failed". The user decides.
- `check` needs under a minute if everything answers. If nothing answers it can take about two, and the lookup of names has no time limit of its own.
- After "different", a list of an earlier run stays. `freeze` must therefore read `measuring-compared.json` and compare its hashes.

**Known limits that could affect one strategy more than another**

- Only `ai` and `hybrid`, because only they ask the model: requests from elsewhere that nobody typed in, a clock that is set forward, the one checked address of the provider, and a model test without longer conversations.
- A strategy with more tries or a longer search more often: a short network failure that is over before the check, a killed oracle, a timeout of the oracle, a sleeping or empty laptop, and the caches outside our control. The rules are the same for all three, but more steps give more chances. The report shows how often each could have applied, if the program can recognise it.
- All others concern the preparation, and are the same for all three.

**Tests changed on purpose:** the list of free models in `test_ai_provider.py` and `test_ai_adapters.py`.

**From the independent review (nothing blocked).** Fixed: a lower typed number could be forgotten too early, times could make the two measurings "different", a case that was slow only in the repeat was not asked about, trouble with the package index excused the model, a stopped test could be repeated without a decision, and a damaged count with `NaN` was accepted. The rest is in the known limits above.

**Deliberate bugs, caught on the first try:** 22 of 23 from Claude, 28 of 40 from the independent review. The missed one of Claude's and 11 of the 12 others have tests now. The last one, `check` always asking the host of the first model, changes nothing today, because both Gemini models have the same host. For the fixes: 17 of 17 from Claude, 6 of 9 from the recheck. Two of the three missed ones have tests now. The third changes nothing, because the places follow from the outcomes.

**From the Codex review.** It named nine findings that block, and all nine are fixed:

1. A count file with the same name twice loaded as zero.
2. The short check around a job did not see a network that fails only in containers.
3. `first-error` said "same" for two failures that nobody could classify.
4. Trouble with IPv6 excused two wrong answers that had arrived.
5. Saved model tests were believed without a check, a crash after a payment demand needed no decision, and a new output folder cleared the waiting time.
6. The D10 script did not notice results that disagree with themselves.
7. An old "yes" for a slow case counted for new results, and the saved hash could be of a later file.
8. A wrong option was repeated on the screen, also if it was a private path.
9. Saving could write through a link with the name of the temporary file.

Numbers 2, 3 and 7 could have happened in normal use. The others need a changed or damaged file, a wrong command or a rare failure.
Codex's own deliberate bugs: 7 of 8 caught on the first try. The missed one (versions of the later measuring) has a test now. Claude's for these fixes: 18 of 19 on the first try. One older bug that had been caught before was missed too. In both cases another check hid the tested one, and the tests are precise now.

**From the recheck of the Codex fixes.** One new problem blocked, caused by the fix for number 3: a package without any usable wheel was "no answer", so `first-error` could never pass for such a case. The user decided on 31 December 2026 to fix it together with three small findings:

- "No versions available" can be "same" (see `first-error` above).
- Copied results are no repeat, also if only some runs were copied.
- A payment demand, an own key or a refused login always wins, with Ctrl-C at any moment.
- No error while saving shows a path from the settings.

The recheck of these fixes found one more that blocks: a real repeat could be refused as a copy, because a summary and its last run often have the same time. The user decided to fix it and one silent case, and then to change the code of `p68` only for a blocking problem or a wrong result without an error message:

- The repeat is compared only with the old measuring. The real `measure()` and `measure_later()` with the real clock, with only the containers replaced, passed 100 of 100 times, and all 400 measurings had equal times inside.
- A note before each request of the model test shows a request whose answer was not saved. The counter could not be used, because it holds only times.

The three gaps in the tests are closed. Deliberate bugs: 13 of 16 from the recheck, and on the first try 17 of 17 and then 11 of 11 from Claude, 10 of 11 from the second recheck and 11 of 12 from the third. The two missed ones are harmless. The third recheck found nothing that blocks, and one wrong result without a message: a crash after two network errors was read as "failed". It was fixed as well. Its recheck found nothing, and caught 3 of 3 bugs. Claude's 2 for it were caught on the first try.

**Final code:** full suite 9055 passed, 10 skipped. All 85 deliberate bugs of Claude's list caught. The user's live `check` passed with all 20 lines on 31 December 2026: power, space, sleep mode, case files, limits and index data, IPv4 and IPv6 to all three hosts, the package index, and Docker with one container for each CPU.

**The recheck of the fixes from the independent review found nothing that blocks.** The counter was compared with a simple model over 20,000 random sequences and never counted too low.

## Day 30, part 2b: running, freezing and reporting the comparison, `p69` (31 December 2026)

Approved by the user with the coding plan, with seven proposals, all six orders of the strategies and five more rules. Full process, because it touches AI requests, containers and research evidence.
**No comparison job ran, and nothing is frozen.** All rules for the comparison are in `docs/reports/comparison-protocol.md` (draft). This entry says why, and what the code does.

**Decided with the coding plan**

1. Between the frozen commit and `run`, only the freeze file and other texts in `docs/` may change, not the protocol. All hashes must fit.
2. **What starts again:** after a change of code or prompt all 39 jobs. After a change of only the model all `ai` and `hybrid` jobs. If nothing changes, a 404 or a 400 lets only that job run again, and it uses up a repeat. The old results stay saved, are reported and count for nothing.
3. **After a serious stop** the user writes down a decision. Payment demand, wrong model and own key are final, and the job never counts as repaired. Refused login, unknown error, 404 and 400: the job runs again.
4. **Killed oracle:** the check after the job decides, as for every other step that was stopped. An oracle that says "infrastructure error" is an outage. This replaces the first part of point 7 in part 2a.
5. The repository gets one hash of a private file that also holds 32 random bytes. The hash of the D10 list alone could be guessed, because ten names allow only 1,024 lists.
6. The trial repeats nothing, starts with the control, and starts no job that could go past 32 requests.
7. `first-error` saves the hashes of what it tested. `freeze` refuses older results without them.

**The user's five more rules:** the restart rules above; how a 429, a 5xx error and a timeout of the provider count; the same treatment of a job without a saved end for all three strategies, and a stop by hand uses up a repeat; a job during which the computer slept is an outage; every failure caused by a provider or the infrastructure is listed, also the final ones. All are in sections 5 to 7 of the protocol and in the tests.

**How it works**

- **No verdict is saved.** `verdict.py` works it out each time from the start, the report, the end and the user's decision. So a crash cannot leave a wrong one. It never gets to know the strategy, except to compare it with the one in the report.
- **A round** is in the folder of its freeze, beside the settings. The name of the folder is the hash of the freeze. Every run has a folder of its own, and none is written twice. A report that no longer fits its saved hash stops the script.
- **The killed oracle:** the report says "interrupted" for an oracle that a signal ended, and "oracle infrastructure" for one that says "infrastructure error". So the script can tell them apart. A test with the real executor covers it.
- **An error after the report was complete,** such as a locked temporary file, does not change the result. The report counts it as an event.
- **A report that cannot be read, without a saved end,** is treated as a job without a saved end. The script waits until the report is on the disk before it saves the end.
- **Sleep:** two clocks of Windows are compared, one that stands still during sleep and one that goes on. A thread that wakes up every second notices the rest. The script already asks Windows not to sleep.
- **A new freeze without a change is refused** once a job has started. Only giving up the model with a written reason leads to the next one, and only while jobs are missing. After that, `run` starts no job with the old model.
- **Hashes of texts ignore the kind of line ending,** because Git can change it at any switch of the branch.
- **Private tables:** the groups, the slow cases, the rates with the cases that only a version of the places 9 to 18 repairs, and everything about the cases without a repair in the public files are in `private-groups.md` in the output folder. The other report files and the screen hold nothing of them. The report can be made only after all jobs are final.

**What the user must do again:** `first-error` and `name_repairable_cases.py`, if they were already run with the code of `p68`. Both take only a few minutes and send no AI request.

**Known limits**

- All in section 8 of the protocol.
- An own key in the output of an install stops only `ai` and `hybrid`. The reason is in `repair.py`, which is final. The key is not in the report, and `rule` sends nothing.
- `freeze` does not check whether the trial was done. The order of the steps is in section 9 of the protocol.
- `freeze` and `run` compare the files on the disk. Someone who changes files and hashes on purpose is not stopped.
- On other systems than Windows only the thread notices sleep. `check` refuses to start there anyway.
- If only a process that the oracle started is killed, and not the oracle itself, the oracle decides what it reports: a rejected version or an "infrastructure error".

**From the independent review (nothing blocked).** Fixed: `report.md` could show a repair of a case that has none in the public files, a half-written report after a power failure stopped the round for good, an error after the report was ignored, the model could be given up after the last job, slow cases and repairs outside every rate were not named, and the protocol was wrong about an own key in the output of an install. The script had also counted killed oracles itself, because Claude had tested with an exit code that the real executor never returns. That part is gone.
The recheck found nothing that blocks. It showed that `run` still went on with a model that was given up. This is fixed as well.

**From the Codex review.** It named nine findings that block. Seven are fixed in the code:

1. A crash between a wrong model, a payment demand or another serious answer and the report made the job an outage. Such an answer is now saved at once.
2. Ctrl-C while a job was being prepared was lost, and the job counted. It now cancels the job. Ctrl-C after the job stops only the batch, because a finished result may not be thrown away by hand.
3. The frozen files were compared before the check of a few seconds, and not directly before the start.
4. `first-error` did not save its time limits, so an old result could fit other limits.
5. The user's written reasons were in the open report. They are only in the private file now. The open report says what had changed.
6. The report used the case files of today: after a change, a hidden repair could be shown, and earlier rounds were read wrongly or stopped the report. The freeze now saves the kind, image, target, pins and public class of each case, and every round is read with its own. Earlier rounds also show their ordinary jobs.
7. Tokens of repeated runs were missing. They are in the table of all runs.

Two are corrected in the protocol, because the search code is final and does the same for `ai` and `hybrid`: a 501 counts as a 400 and stops the comparison, and a 504 with a wait of more than 60 seconds is an outage without a second try.
The recheck of these fixes found nothing that blocks. It led to one more change: if the early saving of a serious answer fails, for example because the file is locked, the job goes on, and the report still holds the answer.

**Known limit:** Ctrl-C in the short moment between the publishing of a report and the end of the job is lost. The result is right, but the batch goes on. Press Ctrl-C again.
Codex also found that a median of zero was shown as missing. This is fixed. Codex's own bugs: 7 of 8 caught on the first try. The missed one (mean instead of median) has a test now.
Numbers 1 to 4 need a crash, Ctrl-C or a change in a short moment. Numbers 5 and 7 could have happened in normal use.

**From Codex's recheck of that change.** One finding blocked: if the early save and the report both failed, a payment demand became "unknown error of the program", and the job could run again after a decision. The user decided to fix it:

- **Three places:** a serious answer is kept in memory and saved in `serious.json` at once, in the report, and in `end.json`. An own key in the output of an install is known only from the report, so it is noted directly before the report is published.
- **The most serious answer of the three places counts.** A missing or unreadable file never hides an answer of another place, and the list of causes then names it. If a file cannot be read and no place holds an answer, the script stops, because nobody knows what the file said.
- **If saving fails while the program still runs,** the serious answer is shown on the screen, and the whole batch stops.
- **What remains:** the answer is lost if none of the three places was saved, for example after a crash directly after the answer. The job then has no saved end and counts as an outage. **Before any job can run again, the user must look at the page of the provider** (is the plan still free, is the key valid) and type yes. This holds for every `ai` and `hybrid` job without a saved end. No program can close this moment completely.
- The results of `first-error` and of `name_repairable_cases.py` stay valid. Neither depends on the changed files.

**From Codex's recheck of the three places.** The payment demand was fixed. Codex named two more findings that block, and one known limit. The user decided:

- **`end.json` with 0 instead of true** made a counted job a repeatable outage, for all three strategies. Only a change by hand could cause it. Now only a real yes or no is read, and anything else stops the script.
- **An error while looking whether `end.json` exists** hid the answers of the other places. It is now treated like an unreadable file.
- **An own key in the output of an install** was lost if `logs.txt` could not be written, or after Ctrl-C. Claude had first said that only a change in `src/` could fix this. That was wrong: the product notes its fixed sentence (`repair.NOT_SHOWN`) in the attempt of the report. The verdict now reads it there, and only there. The attempt must also have no classification, and every install that failed because of a package has one. So a package that prints the sentence changes nothing.
- **Rule for the last recheck:** a finding blocks only if it can happen without a change of files by hand, and if it could change a counted result, let a job run again that must be final, cause a payment or send a key. Everything else is a known limit.

The next part has the same words as section 5 of the protocol:

**An own key in the output of an install.** `ai` and `hybrid` search the output of every install for the user's own keys. If one is found, the job is a final stop, also if `logs.txt` could not be written or if the user pressed Ctrl-C after the key was noted. `rule` sends nothing and does not search for them.

**Known limit:** if no report was saved, or if Ctrl-C came in the short moment before the key was noted, nobody knows about the key, and the job can run again. The key is not sent, because the job ends before the next request.

**The check of the user:** if `logs.txt` is missing or incomplete, or if Ctrl-C was pressed during an `ai` or `hybrid` job, the user checks for an own key before writing a reason to run the job again.

1. Run this command. It prints only the names of files, never a line of them, and the program has already hidden every key in these files:
   `gci "$HOME\reproproof-comparison" -r -inc report.json,logs.txt | sls "own API keys was found|held an API key" -List | select -exp Path`
2. **The files of this run are named:** do not write a reason. The job must not run again before the source of the key is known.
3. **They are not named, or the run has no such files:** this is no proof, because the output may never have been saved. Look at the provider's page for a warning about the key. If there is none, the reason may be written, and it says that this check was made. The next run searches every output again before it sends anything.

The report names these runs, with two rare exceptions: Ctrl-C during another serious stop, such as a refused login, and a `logs.txt` that was cut exactly at the end of a line. So the user makes this check also if the report names no run.

**From the last check (independent reviewer, only this change).** Nothing blocks. At that time Codex had not seen this change (see "From the fourth Codex check" below). Known limits:

- The check command can also name files of `rule` jobs, of older rounds, or of a package that printed one of the two phrases. So a named file is a reason to look, not a proof.
- The open report names the runs to check only for the cases that it shows. The others are in the private file.

**The live runs of the user (1 January 2027).** `model-test` passed with Gemini 3.5 Flash Lite, and the trial finished all 9 jobs. The trial did not show `hybrid` asking the AI. That happened live only once, on Day 28 with a made-up project, and the searches, the prompt and the fixed model have changed since then. Tests with made-up answers cover it. Nothing was changed because of the trial, and its results are not in the repository.

**Deliberate bugs, caught on the first try:** 34 of 37 from Claude and 13 of 24 from the independent review. For the fixes: 20 of 22 from Claude and 10 of 15 from the recheck. The missed ones have tests now. Only two places still have none: a payment demand is found in two records of a job, and an unreadable report is stopped by its hash first. For the fixes after the Codex review: Claude 15 of 16, the recheck 6 of 10. Of five older bugs fitted to the changed code, 4 were caught. All missed ones but a harmless one have a test now. For the three saved places: Claude 13 of 17, Codex 2 of 3. Three of the missed ones and the one of Codex have tests now. The last showed code that was not needed, and it was removed. For the own key and the last fixes: Claude 11 of 14, Codex 3 of 4. The missed ones have tests now. On the final code 148 of all 149 were caught at first. The last one was caught after a test of its own was added.

### After the merge: the last Codex check, a live run of `hybrid`, and the known limits for G4 (1 January 2027)

The user merged pull request 88 before these points were finished. Nothing was frozen and no tag was set, so they are in a small pull request of their own (`p69-d30-fixes`). It changes texts, tests and the report script, and nothing that a job uses. The tag `p69-d30-complete` is set only after this one is merged and CI is green.

**From the fourth Codex check** (only the fixes that it had not seen; a run more than planned, decided by the user). Nothing blocks. Two known limits, accepted: the report does not name a run to check for an own key if Ctrl-C came during another serious stop, or if `logs.txt` was cut exactly at the end of a line. No verdict changes, and the protocol tells the user to make the check anyway. Codex's own deliberate bugs: 3 of 4 caught on the first try. The missed one (an own key only in an attempt that is unavailable) has a test now.

**A live run of `hybrid` by the user** on the made-up project of Day 28, with the current code: the first 3 tries of the rules failed, then the AI was asked. 2 requests, 2 usable answers, only Gemini 3.5 Flash Lite answered. The fourth try passed in both clean runs, without a supplied oracle, so it is `limited`. The rules had the same version on their own list, so this says nothing about which search is better. The normal command may switch the provider, so `hybrid` with a fixed model was not shown live. Nothing was changed because of this run.

**The known limits for gate G4,** reviewed and decided by the user:

| | Known limit | Decision |
|---|---|---|
| 1 | The report does not name every run with a possibly unnoticed own key. | text corrected, the two exceptions accepted |
| 2 | One deliberate bug of Codex was missed. | fixed with a test |
| 3 | A short failure of the network or Docker that is over before the check is a failed try. | accepted: the same rule for all three |
| 4 | A stopped or slow oracle ends the whole search. | accepted: the same for all three. The report counts it for each search. |
| 5 | Sleep, an empty battery and caches outside our control. | accepted. The report counts sleep for each search. |
| 6 | Package files are not saved, so a file that is removed from the package index can change a result. | accepted: the same for all three |
| 7 | Requests from elsewhere, or a clock set forward, can make the count wrong. | accepted: the user types the number from the provider's page |
| 8 | Google can change a model behind the same name. | accepted. The report gives the returned name of the model and the dates of the runs. |
| 9 | A serious answer or an own key is lost if nothing was saved. | accepted: the protocol says what the user checks |
| 10 | `freeze` does not check whether the trial was done. | accepted: it is done |
| 11 | With several packages, one can use all 8 tries. | accepted: the 10 harder cases need one package |
| 12 | Repairs that need two packages have fewer tries. | deadline Day 52, as decided before |
| 13 | The search cannot handle files with mixed line endings or unrelated lines that it cannot read. | deadline Day 52 |
| 14 | Small errors in old scripts and checkers, and the open S7 pair. | deadline Day 52 |
| 15 | Gaps when hiding keys and paths in our logs and reports. | deadline Day 52, before the engine freeze. **Until then raw logs and reports are not committed, shared or published.** |
| 16 | After a payment demand all providers stay stopped until the program ends. | deadline Day 52, before the engine freeze |
| 17 | Parallel AI jobs are not safe after a payment demand. | before any parallel jobs. Until then one job at a time |

The details of 13 to 15 are in HISTORY.md, section 22. Every other known limit that was accepted on its day stays accepted.

**The report for 4, 5 and 8** (approved by the user before the freeze; only `report.py` and its tests changed)

- A new table, "Saved facts about the runs", shows for each search: runs in which the computer slept; runs in which an oracle took too long, crashed or could not run; the returned names of the model; runs with an AI request without a returned name; and when the first and the last run started. Before, sleep was not counted in runs that were cancelled, paused or stopped, oracles were not counted in cancelled and stopped runs, and the returned name and the dates were missing.
- **It counts runs, not jobs.** A 0 stands only where the data was saved. Otherwise the table says "unknown" and in how many runs. After Ctrl-C each kind of oracle trouble that was not saved is unknown, because the step that was running is not saved.
- It only reads saved files. Verdicts, rates and all older tables are the same. A test compares them with the output of the code before, and the old and the new code gave the same files for the same made-up rounds, apart from the new table and the sentence below.
- **The open report no longer says which cases it leaves out, or how many.** It always has the same sentence. **This is no secret for a careful reader:** the older tables did not change, so their totals and the list of jobs still show what is missing, and the public case files and the freeze file name the cases without a repair. What stays private is any result of these cases.
- **Still known limits:** an empty battery looks like every other lost run, and caches outside our control cannot be recognised. An oracle without enough memory that still ends by itself with a wrong exit code is a failed try and is not counted here. If an oracle uses up its time limit in the same moment in which the time of the whole job ends, only the end of the job is saved, and the table shows 0.
- **From the independent review (nothing blocked).** Fixed: after Ctrl-C during an oracle the table showed 0 instead of "unknown", and two sentences of this entry were not exact. Deliberate bugs, caught on the first try: 15 of 17 from Claude and 6 of 10 from the review. The missed ones have tests now, except one that the product cannot cause. The recheck of the fixes found nothing that blocks. Codex did not see this change.

**`AGENTS.md`:** at most two Codex runs for each task (the user's decision).

## Day 31: the freeze of the protocol and gate G4, `p70` (1 January 2027)

Approved by the user with the plan for Day 31, before the freeze. Full process, because it touches research evidence and AI requests. `src/`, `scripts/`, the cases and the limits do not change.

**Decided before the freeze**

1. **The groups stay private until the final evaluation:** the tables for the groups A, B and C, and how many cases of group B share a similar cause. The summary in the repository says that they exist and are not shown. This replaces "until the comparison is done" in "Harder Python cases" and "groups A, B and C separately" for the pilot. Reason: the protocol already kept the tables private, and the script writes the number only into the private file. The open report shows the version and the place of each repair, and a reader can guess the group from them. So the summary in the repository shows neither for single cases.
2. **The pilot runs through `scripts/run_comparison.py`,** which uses the same job service as `reproproof repair` but is not that command: its option `--case` does not accept the harder cases. For gate G4 the runs of the normal command are listed separately.
3. **Gate G4 includes a review of the budget** for the final evaluation, as the plan asks. It uses only the numbers of the open report and the upper limits.
4. **"6.5 hours" covers only the jobs.** Checks, waiting and repeats come on top. The protocol says so now.

**The open report lets a reader count the cases without a repair** (10 of 13 cases are in its tables). This is no secret: the public case files and "Day 29" ("The cases of Day 31") already say 7 with a repair and 3 without. What stays private is any result of these cases. So the summary does not compare the numbers of the open report with totals for all 39 jobs, such as the number of requests on the provider's page, because the difference would be such a result.

**After the pilot (1 January 2027)**

- All 39 jobs are final. The summary is in `docs/reports/comparison-pilot.md`, approved by the user. It uses only the open report and leaves out single cases.
- **New known limit: the request limit can end an AI search before its 8 tries.** One job has at most 8 requests, and an answer does not always lead to a new try. Nothing changes now, because the searches and limits are final for the pilot. The user decides about it before Day 58.
- The upper limit of the budget for the final evaluation does not include repeated jobs.

### Gate G4: passed, with limits (the user, 1 January 2027)

| Point | Evidence |
|---|---|
| All three strategies on the same cases | the pilot: 39 final jobs, the same 13 cases for each strategy |
| Through the normal command | six runs of `reproproof repair` by the user after the report, with the code of the frozen pilot (`6265f3ec2af0`): `py-psutil-arm64-repair` and `py-ormsgpack-arm64-repair`, each with `rule`, `ai` and `hybrid`. All six are `repaired` with `verified: true`. `ai` used 1 request for each case, with the model Gemini 3.5 Flash Lite. `hybrid` used none |
| Shared validation | the same job service for all three. A repair counts only after two clean runs with a passed oracle |
| Frozen protocol | committed as `024ad02` and `e1e6474`, tag `p70-d31-freeze` made on the laptop at 13:23 UTC, before the first job at 13:24 UTC. Nothing had changed when the report was made |
| Requests, tokens and times | `docs/reports/comparison-pilot.md`, for the cases shown there |
| Budget of the final evaluation | the same file: at most 3 days of free requests for 24 cases and 3 rounds, without repeated jobs |

**The limits of this decision**

| | Limit | Decision |
|---|---|---|
| 1 | One round and few cases, so no winner. | accepted for G4: the pilot tests the method. Deadline for the matched repeats: Days 59 to 65. How many rounds is decided before Day 58. |
| 2 | The normal command ran only the two easy cases, and `hybrid` did not ask the AI in those two runs. | accepted: `--case` does not accept the harder cases, and the rules repaired both easy cases first. In the pilot, `hybrid` asked the AI through the same job service, and on 1 January 2027 also through the normal command on a made-up project. |
| 3 | Only Python was tested. | deadlines of the plan: Day 35 (G5a) for npm and Cargo, Day 43 (G5) for all six ecosystems with all three strategies |
| 4 | The results of the cases without a known repair stay private. | accepted until the final evaluation (Days 59 to 65): one such result would tell what the measuring found |
| 5 | The request limit can end an AI search before its 8 tries. | deadline: the user decides before Day 58. The limits were final for the pilot. |
| 6 | CI on the freeze commit needed a second attempt, because a small Node program in one npm test took longer than 15 seconds on Windows. | accepted: the test reads nothing of the pilot, no file was changed, and the second attempt passed on the same commit. If it happens again, the test is looked at. |

The known limits of the code were reviewed for G4 before the pilot (end of "Day 30, part 2b"). The pilot added only number 5.

## Check of Days 0 to 31 and the output of `--json`, `p71` (1 January 2027)

The user asked for a check of Days 0 to 31 before Day 32. It found no wrong "verified" result, no leak of a key, no unsafe use of containers and no wrong research evidence. It used fake containers and fake AI services. New bugs, and what the user decided:

| | Bug | Decision |
|---|---|---|
| 1 | `--json` stopped with an error on Windows if the output went to a file or a pipe and held a letter that cp1252 does not have. The output was empty and the exit code was 1, "not repaired", also after a repair. The report folder was correct. | fixed in `p71` |
| 2 | A container is not stopped if the time of the job ends during a step, or if Docker loses contact just after the start. It ends by itself, at the latest after the time that the job had left. | own branch with the full process, before part 2 of Day 32 |
| 3 | With `pytest.ini` but without pytest in `requirements.txt`, or without any test, a good project or repair is "not repaired". | deadline Day 52 |
| 4 | `detect --json` without `--target` printed nothing. | fixed in `p71` |
| 5 | README.md and `docs/gates/g3.md` have old text. | with the next change of documents |

Also open until Day 52: the installed package still calls itself 0.1.0, so the freeze of the pilot recorded that number. Its hashes of the code are correct, and the program and its reports show 0.2.0. The plan also asks for the commands `run` and `compare`, which do not exist.

Suspected, not proven: the `build` step takes the network away from a container and gives it back. Python has no such step. Part 2 of Day 32 tests it before npm uses it.

**The fix (`p71`, lighter process, because only the printing of finished results changes):**

- On stdout, every letter outside ASCII is written as a `\u` escape. A JSON reader gives back the same letters. This works with every encoding, so nothing depends on the settings of Windows. UTF-8 on stdout was not chosen, because PowerShell 5.1 reads a pipe with another encoding and would change the letters.
- The saved files (`report.json`, the profile) stay UTF-8 with readable letters.
- `detect --json` without a target prints the same facts that it saves.
- As before, a command that ends without a result (wrong input, no environment for `detect`, an internal error, Ctrl-C before a report exists) prints no JSON. The message is on stderr, and the exit code says what happened.

**Reviews:** the independent reviewer and Codex (one run) found nothing that blocks. Deliberate bugs caught on the first try: 11 of 11 from Claude, 7 of 7 from Codex. Two known limits, accepted:

- `doctor` without `--json` writes its text directly, so a letter outside cp1252 would stop it in a file or a pipe. Today its texts are fixed English sentences, so this needs a made-up check.
- `detect` without a target now reads the host facts before it opens the file. If reading them fails and the file also exists, the exit code is 4 instead of 2. The existing file is kept in both cases, and a new path no longer leaves an empty file.

## Day 32, part 1: an npm case with a lockfile, `p72` (1 January 2027)

Full process, because the case is evidence for G5a. This part changes no code of the product.

- New golden case `npm-swc-arm64-repair`: native `linux/arm64`, `package-lock.json`, and `npm ci` stops with EBADPLATFORM. The three older npm cases are for ppc64le and have no lockfile.
- `package.json` and `package-lock.json` may be changed. Both must match, or `npm ci` stops.
- The oracle accepts only the named packages from `registry.npmjs.org` with a SHA-512 hash. It refuses `.npmrc`, `npm-shrinkwrap.json`, an existing `node_modules`, scripts, overrides, links, aliases and lockfiles of another version than 3. Install scripts are off.
- The known network errors, also 408, 429, 5xx and certificate errors, end as `INFRASTRUCTURE_ERROR` and not as a failure of the project. npm gives no error if the download of an optional package fails. So if the program fails and a fitting optional package is missing, the run is also inconclusive. The older npm oracles do this only for the first connection test.
- The program of the case compiles a small TypeScript text with the native package and runs the result, so a package that installs but does not load fails.
- The known fix and the wrong fix are only in the private folder. This session knows the fix, so parts 2 and 3 are written in new sessions. The plan for these parts names neither the fix nor its version.

**Verified by the user** with `verify_case.py` on 2 January 2027 at 00:10 in India (1 January, 18:40 UTC), after the last change of the oracle: both baselines and the wrong fix failed with EBADPLATFORM, and both runs of the known fix passed. Every container was removed. Record: `docs/evidence/d32_verify_npm-swc-arm64-repair.json`.

**Decisions of the user for parts 2 and 3:**

- Candidates, lockfile and validation must not depend on the strategy, so that `ai` and `hybrid` can use them later. On Day 35 the user decides, with a written estimate, when these two are added for npm.
- Part 3 builds the change of a version with its new lockfile first. The switch to the package for the matching CPU comes last. If it does not fit into Day 33, it becomes a known limit with a deadline. Only packages with a scope may be switched, and the new package is tested like every other candidate.

**Known limits**

| | Limit | Decision |
|---|---|---|
| 1 | Packages that need an install script cannot be repaired, because install scripts are always off. | accepted: such a script would run code of a stranger during the search |
| 2 | The case depends on packages that stay available in the public registry. | accepted, as for all golden cases: the hashes in the lockfile show a changed package |
| 3 | The oracle refuses some normal lockfiles: aliases and bundled packages inside other packages, names with capitals, SHA-1 hashes, entries without address or hash, versions with `+build`, `npm:` or `workspace:` in a dependency of a package, and ranges other than `^` and `~` in `package.json`. | accepted: the known fix needs none of them. A repair that brings in such a package counts as invalid, never as verified. |
| 4 | npm also leaves out an optional package silently if its hash in the lockfile is wrong, if it does not allow this Node version, or if a package that it needs does not fit. If the program then fails, the run ends as inconclusive instead of failed, also when repeated. | accepted: it cannot make a failing program count as a success |
| 5 | The record of the run holds no hash of the case files. | accepted, as for all golden cases: `verify_case.py` checks the hashes before it starts a container |
| 6 | The program of the case runs with network access, so the oracle limits what npm installs, not what the program contacts. | accepted, as for all golden cases |
| 7 | The oracle refuses a lockfile in which a package named `node_modules` inside a scope, such as `@fixture/node_modules`, has another package nested in it. Found by Codex with a made-up package. | accepted by the user on 2 January 2027: it can only refuse a valid repair, never accept a wrong one |

**Independent review:** nothing blocks. Before the commit it led to the wider handling of network errors, a stricter check of paths and addresses in the lockfile, and more tests. A recheck of these fixes by the same reviewer also found nothing that blocks.

**Codex review (run 1):** three findings, all fixed before the commit. A missing optional package was searched by its name only, so an unrelated package could turn a real failure into an inconclusive run. A scope such as `@team-node_modules` was refused. `EHOSTDOWN` counted as a failure of the project; npm's own timeout codes were missing too and were added from its source. None of them could give a wrong success.

**Codex recheck (run 2):** the three fixes work. One new finding, which Codex called blocking: the fix for the scope refuses the lockfile of limit 7, so a valid repair could count as invalid. The user decided to accept it as a known limit and not to change the oracle again.

The user's last run was made after the last change of the oracle: both baselines and the wrong fix failed with EBADPLATFORM, both runs of the known fix passed, and every container was removed. Earlier runs belong to older versions of the oracle and were replaced.

## Leftover containers, `p73` (2 January 2027)

Full process, because it changes how containers are removed. It fixes bug 2 of the "Check of Days 0 to 31". Plan and seven conditions approved by the user on 2 January 2027.

**Two causes.** Four new tests (two situations for each cause) failed with the old code, each because a container was left:

- The time limit of the job also held for `docker kill`. With no time left, the command was never sent.
- After a start that reported a lost connection, no cleanup was tried, although Docker may have started the container.

**The fix:**

- **`docker rm --force` takes the place of `docker kill`.** It also removes a container that was created but does not run, which `docker kill` refuses. But in Docker 29.10.2 it exits with 0 and prints nothing if there is no such container. So only our exact name in its output counts as "removed", never the exit code alone. Older versions print "No such container" instead; both are understood.
- After a confirmed start, a missing container is fine, because it ended by itself. After an unclear start, Docker may still be creating it, so the cleanup waits 2 seconds and tries once more. If both tries find nothing, it counts as gone. Every other failed try after an unclear start is also repeated once.
- After a confirmed start there is one try, as in the old code. Such a container ends at its own time limit anyway, and a second try could make a run too late that had already passed.
- If the last try gives no clear answer, the log of the run says "Docker cleanup was not confirmed".
- Only a name that the program made itself is removed: `reproproof-`, a kind and 32 random hex digits. Docker gets the full name.
- The probe also cleans up if Docker itself failed (exit code 125), and a cancelled job does not stop the cleanup.
- In `repair.py` only the time limit of the cleanup changed. Searches, ranking and validation are the same.

**How late a job can end.** One cleanup takes at most 5 seconds after a confirmed start, and at most 12 after an unclear one: 5 for the first try, 2 of waiting, 5 for the second try. A job whose time is over starts no other container, so its containers make it end **at most 12 seconds late**. For the probe at the start it is 27 seconds, because there the program may wait up to 5 more seconds for each of its three Docker commands (the probe and two tries) that does not stop. If Ctrl-C comes during a cleanup, one more cleanup starts, with the same limits. Writing the report comes on top, as before.

A cleanup that ends after the limit never makes a run count: the result stays "unavailable". The test `test_wall_deadline_skips_underfunded_oracle_and_caps_cleanup` changed only in its rule for the cleanup time. Every other command must still fit into the time of the job.

**Known limits**, all decided by the user on 2 January 2027

| | Limit | Decision |
|---|---|---|
| 1 | If Docker cannot be reached for the cleanup, the container stays until its own time limit. One that was created but never started has no such limit and stays until someone removes it. The report says that the cleanup was not confirmed, except in limits 3 and 4. | accepted: without Docker nothing can be removed, and a started container ends by itself. A server that runs all the time must remove old ones itself (STATE.md, "Day 44 and G6") |
| 2 | If Docker creates the container only after the second try, it stays, and the report does not say so. | accepted: Docker would have to need longer than the two tries and the waiting time. Also for the server of Day 44 |
| 3 | If a job is cancelled or stopped for an own key, the report does not say that the cleanup was not confirmed, as before. Such a job is never "verified". | fix before Day 52, together with limit 4 |
| 4 | If all steps passed in time, but the cleanup ended late and was not confirmed, the report says only that the time was over. The note is lost in `repair.py`, which was not to be changed further. The result is "unavailable" in any case. | fix before Day 52 |
| 5 | The probe cleans up after the exit code 125, which Docker uses for its own errors. If Docker ended with 1 after it had created the container, the container would stay without a note. This was not seen. Docker 29 does end with 1 if it cannot be reached at all, but then it has created nothing. | accepted: a lost contact during the start gave 125 in a test with a made-up server |
| 6 | If Docker refuses a start because the name is already used, the cleanup removes the container with that name. Found by Codex. | accepted: the name has 122 random bits, so a second container with it is not realistic, and the old code did the same. |
| 7 | A repair can be verified although a container could not be removed. The report then holds the note. | accepted, as before: both clean runs had already passed, and the leftover container has no part in them |
| 8 | The waiting time after an unclear start can cost the result of a job. It needs a failure of Docker at the start of a container and so little time left that no further step fits after the cleanup. Found by Codex. | accepted: it can only give "unavailable" or "not repaired", never a wrong "verified", and it is the same for all three searches. Without the second try, a container that Docker creates late would stay |

**Independent review:** nothing blocks. It found a wrong number for the probe (22 instead of 27 seconds), limits 3 and 5, and two missing tests: a cancelled job must not stop the real cleanup command, and an interrupt during an unclear start needs the second try. The code was correct in both places. The tests were added. Deliberate bugs from Claude: 15 of 15 caught on the first try; the reviewer's own: 15 of 17, and both are caught now.

**Codex review (run 1):** four findings called blocking. Three were reproduced with failing tests and fixed:

- The container check of the comparison (`scripts/comparison/check.py`) did not clean up if Docker itself failed with 125.
- Ctrl-C during the cleanup of the probe left the container without a second try. This concerns commands that run outside a job, because a job notes Ctrl-C and goes on with its cleanup.
- The second try could make a finished run too late: both oracle runs had passed, but the answer of the cleanup was lost, and the result became "unavailable" instead of "repaired". After a confirmed start there is now only one try.

The fourth, a name used twice, is limit 6 and not blocking. A cleanup that prints something else than our name no longer counts as "missing". All 8 deliberate bugs of Codex were caught on the first try.

**Codex recheck (run 2):** the fixes work, and there is no realistic way to limit 6. One finding called blocking, limit 8: at 49 of 60 seconds a start was lost, and both tries of the cleanup answered at once. The 2 seconds between them left 9 seconds, less than one step of 10. The old code went on and verified the next candidate, the new one ended as "unavailable". The two conditions of this task, a second try after a wait and no changed result, cannot both hold here. **The user decided on 2 January 2027** to keep the second try and to accept limit 8.

**How the comparison counts a run of limit 8** (tried with the real job service, the real verdict and made-up containers, for all three searches):

- A contact that is lost during the start is an **outage** and may be repeated, as in the pilot. The client of Docker 29.10.2 then ends with 125 and a text that begins with `docker:`. The lost start is noted before the waiting time, so the waiting does not hide it. **The protocol of the final evaluation must say that such a run is an outage that may be repeated.**
- **Different:** if the start itself takes so long that no step fits into the rest of the time, the run has only the note "own time over" and counts as a real result. Nothing says that Docker was lost. If the start reaches its limit of 30 seconds, only the check after the job decides, as the pilot protocol says for a step that took too long.

**Older bug, found by this check, not fixed here:** Docker 29 has a new text if it cannot be reached at all: "failed to connect to the docker API", with the exit code 1. `DAEMON_UNAVAILABLE` and the classifier know only the old text "Cannot connect to the Docker daemon". So such a loss counts as a real failure:

- during an install: the candidate counts as failed, and the run is no outage
- during the oracle: the oracle counts as "rejected", and the run is no outage
- at a start: only the check after the job decides

It cannot give a wrong "verified", but it can turn an outage into "not repaired", against the rule of the pilot protocol. **Decision of the user (2 January 2027):** deadline Day 52. It is fixed on its own branch with the full process, before the protocol of the final evaluation is written. The npm code of Day 32, part 2, must know both texts from the start.

**Was the pilot affected?** On 2 January 2027 the user searched the saved files of the comparison (`reproproof-comparison`) for the new text. Number of files found: 0. So no saved log, for example of an install, shows such a loss. The search cannot rule out a loss during the oracle, because the report then keeps only the exit code and not the text of Docker.

**Live run by the user** with real Docker on 2 January 2027, without AI requests: the time of the job ended during a step, contact was lost after the start with a running container, and contact was lost with a container that was only created. In each case the container was there before the cleanup and gone after it, and the result was "unavailable". The clock and the lost answer of Docker were arranged by the script, the containers and their removal were real. The first run was before the fixes for Codex. The user repeated it on the final code, after the full suite, with the same result.

**Final checks on the same code:** full suite 9740 passed, 10 skipped. Deliberate bugs: 29 of 29 caught, 21 from Claude and 8 from Codex.

## Day 32, part 2: the npm adapter, `p74` (2 January 2027)

Full process, because it changes how containers run. The plan and five more conditions were approved by the user on 2 January 2027. npm cannot be reached from the command yet: that is part 3.

**Tested first, with real Node containers on arm64**

- Taking the network from a container and giving it back works for the build step. The suspected bug of an older entry does not exist for the normal Docker network.
- `npm ci` ends with 0 if an optional package could not be downloaded. Without any network, `npm install` can end with 0 as well.
- npm stops if its user settings and its global settings are the same file, so the container names two files that do not exist.
- With npm's own numbers, a lost network took 70 seconds. With one repeat it takes about 2.
- Links that npm creates in the project folder work, and the cleanup on Windows removes them.
- Real lockfiles with 7, 123 and 1,316 entries pass the rules that look for keys.

**Decisions**

- **Python stays the same.** The commands of 22 Python jobs were recorded on `main` (a3982b7) before any code was changed. `tests/test_python_commands.py` compares them. Never record them again to make a test pass.
- **What is accepted:** `package.json`, and a lockfile of version 3 in which every package has an exact version, one SHA-512 hash and its own address at `registry.npmjs.org`. Refused before a container starts: `.npmrc`, `npm-shrinkwrap.json`, files of yarn, pnpm and bun, workspaces, overrides, aliases, links, bundled packages, and dependencies from Git, files or addresses. npm also gets `--allow-git=none` and `--allow-remote=none`, for what the packages need themselves.
- **Commands:** `npm ci` with a lockfile, else `npm install --no-package-lock`. `npm run build` runs without a network, if the project has such a script. Pre, post and install scripts never run.
- **When a test is declared:** the script `test` does more than `echo`, `printf`, `exit`, `true`, `false` or `:`. So npm's "no test specified" is not a test.
- **Proof that npm ran:** our own shell line around each step looks for npm's log file and prints the exit code with a random word. Without this line the step is an outage. With it, 126 and 127 of build and test are failures of the project. Python keeps its old rule.
- **Packages that npm leaves out:** a check in the container runs after the install and before any code of the project. It also reads npm's whole log file, not the output of the step. An unclear answer ends as "unavailable".
  - One rule, with and without a lockfile: what the `package.json` of every installed package asks for must be there, in the place where Node looks and in a version that fits.
  - Only the lockfile can excuse a missing optional package, and only if that package, or something it needs, does not fit this system. An installed package can never be that reason, in whatever version.
  - Without a lockfile, the message asks for one of version 3. If npm's log shows that the network was lost, also in part, the message names the network instead.
- **Rule: an npm oracle installs the packages itself and sees no build results.** It gets a second copy of exactly the same files in a container of its own, after the first container is removed. The hash of the second copy is compared first. If it differs, or if it is not confirmed that the first container is gone, the oracle does not start and the run is "unavailable". The same holds for an oracle without a command, as for Python.
- **The report** of a run always says whether a test was declared and what happened to it. Without a test and an oracle, the validation is only "install-only".
- **Lost Docker:** Node containers know three texts: "Cannot connect to the Docker daemon", "failed to connect to the docker API" and "error during connect:". The pattern for Python was not changed here (open task in STATE.md).

**Known limits**

| | Limit | Decision |
|---|---|---|
| 1 | Packages with names such as `csrf-token` or `@octokit/auth-token` are refused, because the rules that look for keys take them for a key. About 1 of 550 projects with 1,300 packages is refused because a hash looks like a key. | deadline Day 52 |
| 2 | A lockfile of version 2 is refused. | deadline Day 52: support it or decide against it |
| 3 | Large projects do not fit into the time limit of a step. 98 packages took 7 seconds, 1,313 took 124. | deadline Day 52 |
| 4 | An oracle that needs the result of a build must build it itself. The packages are installed twice. | accepted: this is the price of a clean oracle |
| 5 | Without a lockfile, the two containers may get different versions, if a new one is published in between. | accepted: Python has the same limit. A lockfile prevents it |
| 6 | A project whose own test prints one of the three Docker texts at the start of a line and ends with 1 counts as an outage. | accepted: never a wrong success |
| 7 | A step that ends through a signal (codes 129 to 192), such as too little memory, counts as an outage. | accepted, for the same reason |
| 8 | Packages that need an install script do not work. | accepted since part 1 |
| 9 | A Docker that is lost in the middle of a step was only tested with a fake Docker. | accepted: a real test would stop Docker for everything on the laptop |
| 10 | The packages that the oracle installs itself are not checked. If an older oracle loses an optional package, an outage can count as "not repaired". It can never become a wrong success. | deadline: before the protocol of the final evaluation (Day 58) |
| 11 | Without a lockfile, every project with an optional package for another system ends as "unavailable", for example with `chokidar`. Repeating does not help. | accepted by the user: never a wrong success. A lockfile of version 3 helps |
| 12 | `npm-lightningcss-ppc64le-unrepairable` has no lockfile, so the product ends as "unavailable" and cannot show that the case cannot be repaired. The case itself was not changed. | deadline: before Day 58, a new npm case with a lockfile that cannot be repaired |
| 13 | If the lockfile names a wrong system for a package, or wrong needs of a package that is missing, the check takes this as the reason. It cannot be detected without the network, because the package is not there. | accepted by the user: no oracle, no "verified" |
| 14 | With a lockfile, an old copy of a package inside another package is accepted, if the copy that the lockfile lists does not fit this system. Node then finds the old copy, in a wrong version. Found by the third review, 4 times in 203,929 random installs with a gap. | deadline Day 52 |
| 15 | Without a lockfile, an answer of the registry that is cut off leaves no line of a lost network in npm's log. The run is "unavailable", but the message asks for a lockfile. The live script cannot tell this from the expected result of the lightningcss case. | deadline Day 52 |
| 16 | An optional package that is asked for with a tag such as `latest` always ends as "unavailable", also with a lockfile. | deadline Day 52: never a wrong success |
| 17 | The version of a needed peer, and of the project's own `devDependencies`, is not compared with the request. They only have to be there. npm itself may choose another version of a peer and only warns. | deadline Day 52 |

**Independent review:** one finding blocked. Without a lockfile, an answer of the registry that was cut off made npm leave out an optional package without any line that the check knew. Reproduced with the npm of the pinned image and fixed. Also fixed: packages with a lockfile of their own, more scripts that only print, indirect dependencies from Git or addresses, and tests for ten gaps. Limits 10 and 11 come from this review. The recheck of the fixes found nothing that blocks.

**Codex review (run 1):** three findings blocked, all fixed. A package that npm had planned but not installed was accepted without a lockfile. The oracle started although the first container could still exist. The live script accepted any failure of a baseline; now the step and the reason must be right. Also fixed: `engines.npm` was not read, and a test that ended at the time limit was reported as not run. Codex caught 7 of its 8 deliberate bugs at the first try; the test for the eighth was added.

**The install check was wrong five times.** Each time it accepted an install from which an optional package was missing without a reason.

| | Found by | Mistake |
|---|---|---|
| 1 | independent review | without a lockfile, a cut-off answer of the registry left no line that the check knew |
| 2 | Codex, run 1 | without a lockfile, npm's plan alone was accepted as proof |
| 3 | Codex, run 2 | without a lockfile, packages were compared by name only, not by version and place |
| 4 | our random test | an installed package was taken as the reason for a missing one, with and without a lockfile |
| 5 | second independent review | with a lockfile, only the lockfile told what an installed package needs, not its own `package.json`. They differ if the registry and the package differ. An old copy inside a package was not seen either |

After the fourth mistake the part without a lockfile was replaced and not patched again (decision of the user). npm's plan and npm's cache are no longer read. After the fifth, both parts got the one rule above. `tests/test_npm_random_trees.py` builds 4,000 random trees with a fixed start number. It knows itself which packages are missing and why. Silent losses accepted: 0 of 10,540 with this start number, 74. With 20 other start numbers the third review found limit 14, and no lost package. Good installs refused: 0 of 4,056 with a lockfile. Without a lockfile, 0 of 328 complete ones and all 1,881 with a correct gap, as decided.

**This was the last round for this check (decision of the user).** A finding blocks only for the reasons in AGENTS.md. In the code that exists now, `verified` needs two runs that a supplied oracle passed (`oracle_passed_twice`), and an npm oracle installs its packages itself. So a gap in this check alone cannot make a repair verified, if the oracle uses the missing package. `test_a_gap_in_the_check_alone_never_makes_a_repair_verified` shows this with the check switched off. What such a gap can still cause is a wrong success without an oracle ("declared-tests" or "install-only"). Further unusual gaps of this kind become known limits with the deadline Day 52. Part 3 must keep this rule for `verified`.

**Codex used both of its runs for this task and did not see this last version.** Fresh independent reviews checked it instead. The third one looked only at the last correction and found nothing that blocks. Its findings are limits 14 to 17, and two missing tests were added.

**Deliberate bugs:** all 73 in the final list were caught. At the first try, 50 of our first 54, 7 of 8 of Codex, 20 of 22 for the last two versions of the check, and 13 of 15 of the third review. Every missed one got a test, or the duplicate code that hid it was removed.

**The live script** now expects "unavailable" for `npm-lightningcss-ppc64le-unrepairable`, together with the message that asks for a lockfile. The old expectation, a failure in the oracle, needed the check to excuse the missing binding without a lockfile, and that is no longer done. An outage that npm's log shows does not count as this result (see limit 15).

**Live runs of the user with the final code** (2 January 2027): `linux/arm64` 16 of 16 tries as expected, and `linux/ppc64le`, emulated, 17 of 17. They cover the probe, installs with and without a lockfile, the network change of the build step, the oracle on a fresh copy, a Python project and the unchanged npm cases. No container was left. `npm-lightningcss-ppc64le-unrepairable` ended as "unavailable" with the lockfile message. Two live runs at the same time count the containers of each other, so start them one after the other.

**For part 3:** npm gets a small search of its own, with a list of candidates, a limit of tries and a clean confirming run, so that its repairs count as "repaired by search". The single-pass method is not used for npm. `ai` and `hybrid` can later add their suggestions to the same list. The counting rule still needs the approval of the user.

## Day 32, part 3: npm repairs in the command, `p75` (2 January 2027)

Full process. The user approved the plan with ten conditions, and the lockfile step after tests in real containers.

**What it does.** `reproproof repair` and `analyse` accept npm projects and npm cases. A project with a `package.json` and no Python manifest is an npm project; `--ecosystem` decides if both are there. If npm refuses a direct dependency because of the platform (`EBADPLATFORM`) or a missing version (`ETARGET`), the search looks for another version of this package. Other failures end as "not repaired". There is no single-pass method for npm.

**The search.** Limits as for Python: 8 tries, 2 second checks, 600 seconds for all containers together. The rule suggests the nearest version first. The registry data then leaves out pre-releases, versions for another system, CPU, C library or Node, and versions that have native parts for this system but none for this CPU. The report lists them with their reason. `ai` and `hybrid` are refused, but a strategy is only a list of suggestions, so they can use the same search later.

**The lockfile.** npm writes it in a container of its own, as part of the try. In the tests npm also moved other direct dependencies to newer versions. So they are fixed to their locked versions while npm writes, and their ranges are put back afterwards. Our code checks that the archive and the hash of every other direct dependency stayed the same; if not, the try failed. A new lockfile counts only if npm ended with 0 and it holds the chosen version, because npm leaves the old file behind after a failure. npm also ends with 0 if it could not load an optional package, and leaves it out of the lockfile; after an answer that was cut off, even its log is silent. So every optional package that is newly missing is looked up in the registry. If it exists, the network was lost, which is an outage. If it does not exist, this is a normal answer. A package that the chosen one does not need must keep its archive, and every other package must get the same archives as before, unless the chosen one needs them now. npm may move packages to other places. Both clean runs and the published project get the same bytes.

**Counting rule for npm (approved by the user).** "Repaired by search" counts only if all of this is true:

- report version 2, ecosystem `node`, outcome `repaired`, method `search`;
- the supplied oracle passed in both clean runs, each on a fresh copy. Limited repairs never count;
- both runs used the same bytes of `package.json` and the lockfile, and the limits were kept.

Every failing npm case stays in the total. Only a recorded outage (network, registry, Docker, sleep of the computer) may be repeated, at most twice. "Unavailable" for another reason is a result and counts as "not repaired by search", listed with its reason. The report saves which of the two it was, in `npm.unavailable` (`kind` is `outage` or `result`). Compatible cases and cases without a known repair are listed separately. npm gets its own table. Whether there is also a total for all ecosystems is decided in the protocol of the final evaluation, before Day 58.

**Report format.** Version 2 got one new optional object, `npm`. Old reports stay readable. The diff now shows every changed file; for Python this is the same as before.

| | Known limit | Status |
|---|---|---|
| 1 | Only direct dependencies can be changed, and only one package for each repair. Packages that must change together, such as `react` and `react-dom`, cannot be repaired. | accepted |
| 2 | Only versions such as `1.2.3`, `^1.2.3` and `~1.2.3` can be changed. A name in two lists of `package.json` is refused. | accepted |
| 3 | A package that also works without its native part can be left out wrongly. The report shows it. | accepted (condition 5) |
| 4 | Packages that the chosen one needs may also change for other packages, also to an older version. | accepted |
| 5 | If the oracle reports a missing native part, the search does not start. Only npm's own refusal starts it. | deadline Day 43, together with limit 6 |
| 6 | The search does not change to the package for the matching CPU (same scope, version and repository). | deadline Day 43 (condition 9) |
| 7 | Without an oracle, a version that installs but does not work can be offered. In a try, a package for macOS was "repaired" with a very old version. It is marked as limited. | accepted: never "verified" |
| 8 | A missing image counts as a result and not as an outage, because Docker answered and the same would happen again. | accepted: check the images before a comparison |
| 9 | A range such as `1.0.0-0` with a pre-release is read differently from npm in one rare form, and forms such as `x.2.3` are unclear to us. Pre-releases are never suggested. | accepted |
| 10 | If a diff is longer than 400,000 characters, the report shows the hashes of the file. The ZIP holds the whole file. | accepted |
| 11 | A network that hangs, without an error, until the time of a step is over counts as used-up time, so as a result. npm's own limit for one request is longer than a step. | open: the user decides, before Day 52 |
| 12 | Without a lockfile, an answer of the registry that was cut off looks like a missing optional package (limit 15 of part 2), and now this counts as a result. The report says so. | deadline Day 52, with limit 15 of part 2 |
| 13 | If an optional package exists, but something that it needs does not, npm leaves it out. This looks like a lost network and ends as an outage. | accepted: at most two repeats |
| 14 | If npm moves a package that already lacked an optional one to another place in the lockfile, this looks like a lost network and ends as an outage. | accepted: at most two repeats |
| 15 | If Docker does not confirm that the last container was removed, the repair still counts. The reason in the report says so. The container has all limits and ends at its own time limit. | accepted for the result; the same text for Python has the deadline Day 52 (limits 3 and 4 of p73) |
| 16 | The registry refuses a request with 401 or 403: this counts as an outage, as for npm itself since part 2, because the public registry needs no sign-in. A lasting block of this computer would be repeated twice. | accepted |
| 17 | The report says 24 proposals. For npm only versions that the registry data allows are proposals, and the 8 tries end the search first. Versions left out are counted in `npm.skipped_count`. | shown to the user |
| 18 | If the old lockfile lacks a package that is not related to the chosen one, and npm adds it now, the try fails. | accepted (condition 4) |
| 19 | If npm removes two nested copies of the same unrelated package and puts one shared copy at another place, one user can get the inner version of the other. The reviewer knows no case where npm does this by itself. Both clean runs test these exact files. | accepted: a small exception to condition 4 |
| 20 | If Docker hangs while a project container starts, with time left, this counts as used-up time and not as an outage. It can only make our own number worse. | deadline Day 52, with limit 11 |
| 21 | If Docker refuses to start a project container for a lasting reason, such as a folder that is not shared, this counts as an outage. The same holds for a refusal of the probe with words that are not in our list. | accepted: a mistake in the setup, at most two useless repeats |
| 22 | If the registry hangs and the second request has little time left, this counts as used-up time. | deadline Day 52, with limit 11 |

**Tried in real containers** with made-up projects and packages of no case: a project with a lockfile, one without, and one with a package for macOS. All three were repaired as "limited" in 5 to 7 seconds, and no container was left.

**Deliberate bugs:** 24 of our 29 were caught at the first try. The five others showed missing tests, which were added.

**Independent review:** one finding blocked, and it is fixed. A short loss of the network while npm wrote the lockfile counted as "not repaired". The reviewer showed it with real npm and a made-up registry on the same computer: a dropped connection, a code 503 and a cut-off answer. With the same three losses, the new check finds the missing package, and it finds nothing after a healthy answer. Also fixed: a name or an answer that the registry client always refuses is no outage any more; half a character in `package.json` and a very long version number gave an internal error; a note about a container that was perhaps not removed got lost; sleep directly before publishing counted as used-up time. The reviewer found no way to a wrong "verified". 17 of 20 changes by the reviewer were not caught by the npm tests, so tests were added. Of 17 deliberate bugs made from them and from the fixes, 16 were caught at the first try; the last needed a better test. An 18th was left out, because another check refuses the same case. The recheck of the fixes found nothing that blocks. Two smaller gaps of the new check were fixed with tests: an old gap of the chosen package could hide a new loss, and `*` with a pre-release looked like a loss. Limit 14 comes from the recheck.

**Codex review (run 1):** seven findings, all marked as blocking. We agree with five and a half:

- an unrelated inner package could change in the lockfile (condition 4 of the user);
- a job with more than 600 seconds could count as repaired in the live script;
- an image that we refuse, or that is missing, counted as an outage of Docker. In the same place we found the opposite mistake: a Docker that was lost between two steps of the probe counted as a result;
- a lost optional package that was asked for with a tag such as `latest` counted as "not repaired";
- if the registry was lost after npm had written the lockfile, the try was missing in the report;
- a very long patch of a Python project was replaced by hashes. Now this happens only for `package-lock.json`.

Not changed, with a reason: an unconfirmed removal of a container does not make the result wrong, so it is now named in the reason (limit 15). 403 of the registry stays an outage (limit 16). Versions that the registry data rules out are no proposals (limit 17).

The new rule for the lockfile was tried with real npm on this computer, without containers: eight made-up projects with many shared packages. All eight lockfiles were accepted, also where npm moved packages to other places. Codex caught 6 of its 7 deliberate bugs at the first try; the seventh needed `sh`, which was missing in its first run. All 12 deliberate bugs for these fixes were caught at the first try.

**Codex recheck (run 2, the last one):** three of the seven fixes still had a blocking problem. The user decided on 2 January 2027 to fix all five cases and to let the independent reviewer recheck only these:

- two copies of the same unrelated package could swap their inner versions. Now a copy that stays at its place is compared with itself, and only a copy that moved is compared with the old copies that are gone;
- a good lockfile was refused if the chosen package and another one got the same new archive at separate places. Now everything that the chosen package needs is allowed at every place;
- an image that does not fit the platform ends with 125 and counted as an outage. Docker's own words for this, and for a missing image, now make it a result. Any other 125 stays an outage;
- Docker lost in the last second counted as used-up time. Now a recorded outage is stronger than the time limit, in the probe and in every run;
- the same for the registry. Only an answer that did not come within our own time counts as used-up time.

12 of the 13 deliberate bugs for this were caught at the first try. The missed one (registry lost during the search) got a test of its own. The eight lockfiles of real npm are still accepted.

**Recheck by the independent reviewer (only these five fixes):** nothing blocks. Limits 19 to 22 come from it. It also tried 27 changes of its own, and 13 were not noticed by the tests. We added tests for a slow registry with time left, a moved copy, a second copy of a needed package, and two more texts of Docker. The rest are checks that cover each other, and the reviewer saw no wrong final result from them.

**Final checks on 2 January 2027:** the first full run had 45 failures. Two tests did not know the new report field `npm` and the new option `--ecosystem`; both lists were completed, and the program was not changed. The second run: 10345 passed, 10 skipped. All 86 deliberate bugs are caught on the final program code. At the first try, 66 of our 73 and 6 of 7 of Codex were caught. The last 6 were written together with their tests, so they have no first try.

**Live run of the user with the final code** (2 January 2027, real containers, one run for each case, no container left):

| Case | Result | Counts as repaired |
|---|---|---|
| `npm-swc-arm64-repair` | repaired and verified at the first try, 1.2.36 to 1.2.43, 31 seconds | yes |
| `npm-esbuild-ppc64le-repair` | not repaired: 113 versions were left out, no try | no |
| `npm-esbuild-ppc64le-compatible` | compatible | it needs no repair |
| `npm-lightningcss-ppc64le-unrepairable` | unavailable, a result and no outage: no lockfile | it cannot be repaired |
| `py-ormsgpack-arm64-repair` | repaired and verified at the first try, 13 seconds | the npm rule does not apply |

So npm repairs one of its two repair cases. The esbuild case asks for a package that is made for another CPU only, and the search does not change to the package for the matching CPU (limit 6, deadline Day 43). The lightningcss case is limit 12 of part 2. Nothing was changed because of these results. The record of the script says `counts_as_repaired: false` for the Python case, because this field is only about npm.
