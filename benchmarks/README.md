# Golden cases

The inventory has 17 cases, including five Python cases. The two native
`linux/arm64` Python repair cases are `py-psutil-arm64-repair` and
`py-ormsgpack-arm64-repair`. They use the committed Python arm64 image pin.
The [arm64 wheel evidence](../docs/evidence/s5_gaps_arm64_python.json) records
the index scan and binary-only pip dry runs. Both cases passed live native arm64 verification with two baseline failures, two successful fix runs, and a failing negative control.

Each case has a `benchmarks/cases/<case_id>/case.json`, a `project/` directory containing the original source, and the independent oracle files next to `case.json`. Keep positive and negative patches in a private directory outside the repository and inaccessible to agents and discovery code. Pass the directory to the independent verifier with `--fixes-dir` or `REPROPROOF_GOLDEN_FIXES`. The repository stores only `benchmarks/fixes-manifest.json`, an object keyed by case ID whose values map patch filenames to lowercase SHA-256 hashes. The positive patch is named `<case_id>.patch`. Both patch files are checked before Docker is invoked.

## Case metadata

Every field below is required except `negative_patch` for non-repair cases. Use JSON `null` only for fields explicitly marked nullable.

| Field | Contents |
| --- | --- |
| `id` | Lowercase ID matching the case directory. Use letters, digits, hyphens, and underscores, starting with a letter or digit. |
| `ecosystem` | `python`, `node`, `rust`, `go`, `maven`, or `cpp`. |
| `outcome_class` | `repair`, `compatible`, or `unrepairable`. |
| `target` | `os` (`linux`, `windows`, or `macos`), `cpu`, `runtime`, `label` (Docker platform or runner label), and `image` (Docker image reference for Linux, nullable). |
| `failure_description` | What the baseline does and why it matters. |
| `expected_failure_class` | Baseline class identifier, or `null` when no baseline failure is expected. |
| `allowed_edits` | Exact project-relative file paths with forward slashes. Edits to oracle files are forbidden. |
| `executable_files` | Project-relative executable paths with forward slashes. Use an empty array when there are none. |
| `oracle` | `files` lists the case-local filenames. `command` is a nonempty argv array that references a declared file, for example `["python", "{oracle}/oracle.py"]`. `expected_exit_status` is an integer from 0 to 255. |
| `pins` | `source_tree_sha256`, `oracle_sha256` (a filename-to-SHA-256 map covering exactly the declared oracle files), `dependency_artifacts` (array of filename and nullable SHA-256 pairs), and `runner_image_digest` (a `sha256:` digest required for repairs, nullable otherwise). Artifact entries use `filename` and `sha256`. |
| `negative_patch` | A distinct patch filename from the private directory, required for repairs, nullable otherwise. |
| `synthetic` | Boolean identifying a constructed case. |
| `notes` | Provenance, limitations, or other case notes. |

Compute the source tree hash over the regular files in `project/`. Sort by relative path using forward slashes. For each file, write its lowercase SHA-256, two spaces, `0755` if it is listed in `executable_files` or `0644` otherwise, two spaces, and its path, followed by LF. Hash those UTF-8 lines with SHA-256. The case list supplies the executable bit on Windows, Linux, and macOS. Hash file bytes as stored, including the original line endings. Symlinks, junctions, and paths containing line breaks are rejected.

## Verification

Run `python scripts/verify_case.py <case_id>` from the repository root. Repair cases also require `--fixes-dir <private-directory>` or the `REPROPROOF_GOLDEN_FIXES` environment variable. The verifier prints one JSON result to stdout and exits with status 0 on pass.

S5a verifies Linux `repair` cases with five fresh copies. Both baselines must fail with the expected class. Both positive-patch runs must return the oracle's expected status, and the negative-patch run must fail. On baseline failure, the oracle must exit nonzero and emit one line of the form `REPROPROOF_FAILURE_CLASS=ClassName` on stdout or stderr. A failing run must differ from the expected status for a repaired copy. The verifier checks the oracle hashes before Docker, pre-pulls the pinned image, and copies the project and oracle separately into each bounded container. A verification error or interrupt stops subsequent runs.

Use dispatch (S5b) for Windows and macOS. The metadata can describe compatible and unrepairable cases, which use different acceptance criteria from the S5a known-fix verifier.

For the Python `linux/ppc64le` cases, the platform manifest digest was obtained with this registry query, which does not pull the image:

```powershell
docker buildx imagetools inspect python:3.12.16-slim
```

Use the digest beside `linux/ppc64le` in the manifest list. The verifier appends that digest to the image reference and separately requests the platform.

Repair agents and the evaluation harness receive only a copy of the selected case's `project/` and its failure output. The `benchmarks/` tree, including the compatible case's project, stays outside their view.

Compatible cases require two successful baselines. Unrepairable cases require two matching baseline failures and an empty allowed-edit list. Neither class uses patches or the private directory. For repair cases, a negative control must fail with the expected baseline class. An infrastructure failure is inconclusive and stops verification.

The wheel-gap finder reports release candidates from PyPI metadata. Linux matching uses `--libc glibc` by default and caps manylinux tags at `--max-glibc 2.36`. Use `--libc musl` for musllinux tags. Untagged Linux libc families are excluded. macOS matching defaults to `--max-macos 15.0` and includes applicable universal2 tags. `--include-prereleases` opts in to pre-release and development versions. `--include-yanked` independently opts in to yanked files and all-yanked releases. Invalid version strings appear in `skipped_releases` for the affected package.

Supply package names as positional arguments, with `--packages-file PATH`, or both. The file accepts one package name per line, blank lines, and `#` comments. The built-in list is used when neither input is supplied.

`candidates` reports packages with a wheel gap after an older compatible release. The latest release is summarized by `latest_wheel_count` and, when nonzero, `latest_other_platform_wheel_count`. An incompatible Python ABI alone does not make a wheel count as another platform. `never_available` reports packages with no compatible wheel under the same policy, with `releases_checked` and `latest_version` for each. If no releases are eligible, the count is zero and the version is `null`.

### npm case with a lockfile

`npm-swc-arm64-repair` runs on native `linux/arm64` with the Node image pin of
[the toolchain evidence](../docs/evidence/s4_node_arm64.json). Its project has a
`package-lock.json`, and the oracle installs with `npm ci`, so `package.json` and the
lockfile must match. The oracle refuses a project with `.npmrc`, `npm-shrinkwrap.json`,
scripts, overrides, links or aliases. Every download must be the named package from
`registry.npmjs.org` and have a SHA-512 hash. A network error is inconclusive and not
a failure of the project, also if npm silently leaves out an optional package. The starting lockfile was written from registry metadata with
npm 11.21.3 and `--force`, because npm refuses to lock the project on arm64.

### npm platform gaps

The npm `linux/ppc64le` cases pin the platform manifest digest obtained with this registry-only query:

```powershell
docker buildx imagetools inspect node:26.15.0-bookworm-slim
```

```powershell
python scripts/find_npm_gaps.py --target "linux ppc64" esbuild rollup "@swc/core"
python scripts/find_npm_gaps.py --target "linux arm64" --libc musl --max-versions 20 --packages-file npm-packages.txt
```

Use npm's CPU name `ppc64` for the Linux ppc64le target. Package files accept one name per line and `#` comments. With no names or file, the finder uses its built-in list. It checks up to 10 stable releases per package by default and stops at the first compatible release. `--max-versions` changes the cap, and `--include-prereleases` allows a separate scan up to that cap when no stable match is found. Examined deprecated versions remain eligible and appear under `deprecated_releases`.

Independent optional-dependency requests use four workers by default (`--workers`, maximum eight) with at least 0.1 seconds between request starts (`--delay`). Progress goes to stderr. Stdout contains the JSON report.

`gap-direct` means the package's own metadata excludes the target. `gap-native` means its platform-restricted optional packages exclude the target. The report lists those optional package names for native candidates. The finder reports unreadable metadata under `errors` and excludes unknown outcomes from confirmed gaps. Exact dependency versions, dist-tags, and common stable semver ranges are supported. Unsupported specifications are reported as unknown. Use these results to select cases for runtime verification.

## Rust compiler version gaps

Run the Cargo gap finder from the repository root.

```powershell
python scripts/find_cargo_gaps.py --rustc 1.85 clap time serde
python scripts/find_cargo_gaps.py --packages-file .\crates.txt --max-versions 10 --delay 2
```

The package file accepts one crate name per line and `#` comments. With no
names, the finder scans its built-in list. Without `--rustc`, it uses the Rust
toolchain Dockerfile's pinned image version. The finder reads crates.io version
metadata using sequential GET requests at least one second apart. It skips
yanked and prerelease versions unless `--include-yanked` or
`--include-prereleases` is set.

Stdout contains one compact JSON report and stderr shows per-crate progress.
A candidate has a latest release that requires a newer compiler and an older
release whose declared minimum Rust version fits the toolchain. Releases
without a declared minimum are flagged in `unknown_msrv` and excluded from
`versions_in_gap`. `never_available` means the scan found no confirmed
compatible release within the checked window after finding a gap in the latest
release. The scanner uses published metadata and does not download or build
crates.

### Cargo cases on native Linux arm64

Use this registry-only lookup to find the platform manifest for the Rust image.

```powershell
docker buildx imagetools inspect rust:1.80.1-slim-bookworm
```

The verifier combines the digest beside `linux/arm64` with the image reference
and requests the same platform. It invokes the case-local oracle with
`/bin/sh`. The oracle checks crates.io connectivity through Cargo, validates
the project, and builds a temporary copy with an isolated Cargo cache and
target directory. The project uses a direct Tokio pin and resolves any
transitive dependencies at verification time.

## Go toolchain version gaps

Run the Go gap finder from the repository root.

```powershell
python scripts/find_go_gaps.py --go 1.22.3 golang.org/x/net github.com/go-chi/chi/v5
python scripts/find_go_gaps.py --packages-file .\go-modules.txt --max-versions 20 --delay 0.5
```

The package file accepts one module path per line and `#` comments. Include
major-version suffixes such as `/v5` in the module path. With no paths, the
finder scans its built-in list. Without `--go`, it uses the version pinned
in the Go toolchain Dockerfile. It reads version lists and go.mod files from
the public Go module proxy, with 0.2 seconds between requests by default and
a minimum delay of 0.1 seconds. Pseudo-versions are always skipped.
`--include-prereleases` adds prerelease tags to the scan.

Stdout contains a compact JSON report and stderr shows per-module progress.
The scan stops at the first compatible release or after checking the newest
10 eligible releases by default. `latest_go` and `newest_older_ok_go` report
the higher of the declared Go version and the suggested toolchain. A missing
`go` directive defaults to 1.16. `never_available` describes a completed scan
that found no compatible release in the checked window. Failed requests and
malformed directives appear in `errors`. The finder does not download module
archives or resolve transitive dependencies.

### Go cases on native Linux arm64

`go-chi-arm64-repair` and `go-chi-arm64-compatible` exercise a Go
toolchain-version incompatibility on native Linux arm64. The dependency
requires a newer Go version independent of CPU architecture. Both cases
pin the arm64 platform manifest of `golang:1.22.12-bookworm` from the
[image inspection evidence](../docs/evidence/go_image_inspect.txt).

The shell oracle disables automatic toolchain downloads with
`GOTOOLCHAIN=local`. It accepts only a `go.mod` with the fixed module line,
a `go 1.22` line with an optional patch component, and a single chi
`require` line, so `replace`, `exclude`, and `toolchain` directives trigger
`InvalidManifest`. It builds a temporary copy through the public Go
module proxy, with fresh caches and Go's default checksum database, and
checks the response body from an in-process HTTP request.

## Maven Java runtime gaps

Run the Maven gap finder from the repository root.

```powershell
python scripts/find_maven_gaps.py --java 11 org.springframework:spring-core ch.qos.logback:logback-classic
python scripts/find_maven_gaps.py --packages-file .\maven-packages.txt --max-versions 20 --workers 2
```

Supply `groupId:artifactId` coordinates on the command line or one per line
in a package file, which accepts `#` comments. With no coordinates, the finder
uses its built-in list. The default Java major comes from the Maven toolchain
image, with Java 21 as a fallback. The finder uses four workers by default
and spaces their requests to Maven Central by 0.2 seconds. It skips
prereleases unless `--include-prereleases` is set.

The finder checks the maximum class major in the first 30 eligible class
entries of each main JAR, capped at 20 MiB. It excludes descriptors and
multi-release overlays. The result measures sampled bytecode compatibility.
Unreadable JARs and JARs without eligible classes yield `unknown`.
`never_available` means the checked versions all exceeded the Java target.
An older compatible release may lie outside the version window.

### Maven cases on native Linux arm64

`maven-logback-arm64-repair` and `maven-logback-arm64-compatible` exercise a
Java bytecode compatibility gap on JDK 8. Both pin the arm64 platform
manifest for `maven:3.9.16-eclipse-temurin-8-noble` from the
[image inspection evidence](../docs/evidence/maven_image_inspect.txt).
The [toolchain version capture](../docs/evidence/maven_toolchain_version.txt)
records Maven 3.9.16 and Temurin JDK 8u504 on arm64.

The shell oracle accepts only the fixed POM lines and one numeric Logback
version property. Extra dependencies, repositories, properties, or plugin
changes trigger `InvalidManifest`. It builds a temporary copy with a fresh
local repository and empty Maven settings, then checks the Java program's
stdout.

## Conan profile gaps

Run the Conan gap finder from the repository root.

```powershell
python scripts/find_conan_gaps.py glaze ctre
python scripts/find_conan_gaps.py --packages-file .\conan-packages.txt --max-versions 20 --timeout 1800
```

Package files accept one name per line and `#` comments. With no names, the
finder scans its built-in list. It starts one Linux arm64 container and
uses a fixed GCC 14 profile with GNU C++17 for both host and build contexts.
The default image is `python:3.12.16-slim`. The probe installs the hash-pinned
Conan tools and keeps one Conan cache for the run.

`conan install --build=never` exposes the recipe's invalid-package result,
which `conan graph info` missed in the probe. The finder checks acceptance
and binary availability under that profile. A successful install does not
establish source compilation or runtime behavior. A missing binary or failed
lookup interrupts the scan for that package. `never_available` applies only
to the checked version window. Progress goes to stderr and the JSON report
goes to stdout.

### Conan cases on native Linux arm64

`conan-ut-arm64-repair` and `conan-ut-arm64-compatible` measure Conan
resolution under the GNU C++17 profile for GCC 14.4.0 and Linux aarch64,
which mirrors the S4 `gcc:14.4.0-trixie` image. The oracle invokes no compiler
and builds no packages. S4 covers the CMake and GCC build.

The cases use the pinned arm64 manifest of `python:3.12.16-slim` because
the stock GCC image has no usable `ensurepip` for the required venv.
The verifier requires a registry image pin. See the
[image inspection evidence](../docs/evidence/python_slim_image_inspect.txt).

The oracle accepts only the fixed `conanfile.txt` lines and one numeric
Boost.Ext UT pin. Other directives trigger `InvalidManifest`. Successful
resolution must generate both CMakeToolchain and CMakeDeps output.

Because recipe revisions are unpinned and `conan install` resolves the
latest revision, verification applies only to the revisions the live run
will record in `docs/evidence/conan_recipe_revisions.json`, and the cases
must be re-verified if ConanCenter republishes the recipe.

## S8 scaffold gate

Run these commands from the repository root.

```powershell
python scripts/check_golden_cases.py
python scripts/verify_clean_clone.py --output clean-clone-report.json
```

The first command checks case metadata, hashes, patch isolation, and coverage
offline. Its table goes to stderr and JSON goes to stdout unless `--output`
is provided. `--host-arch` selects the architecture counted as native.

The second command clones the tip of `main` from `origin`, runs the
hash-locked bootstrap, and checks the clone with its own virtual environment.
Use `--source`, `--branch`, or `--ref` to select a different checkout. The
report captures step timings and results, and the clone is removed after the
run. A successful gate establishes scaffold conformance without executing
case oracles.
