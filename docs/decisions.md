# Decisions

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
