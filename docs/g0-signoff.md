# G0 sign-off (15 Dec 2026)

| Spike | Status | Result | Evidence |
| --- | --- | --- | --- |
| S1 | passed | Gemini and Groq completed live tool-call loops. OpenRouter also completed its optional probe. | [Gemini](evidence/s1_gemini.json), [Groq](evidence/s1_groq.json), [OpenRouter](evidence/s1_openrouter.json) |
| S2 | passed | Native arm64 and five emulated Linux targets ran Python, with at least one working wheel on each target. | [CPU results](evidence/s2_summary.json) |
| S3 | passed | The approved fixture returned checksum-verified artifacts on Linux x64, Windows x64 and ARM64, and macOS Apple Silicon and Intel. | [Linux](evidence/s3_ubuntu-latest.json), [Windows x64](evidence/s3_windows-2025.json), [Windows ARM64](evidence/s3_windows-11-arm.json), [Apple Silicon](evidence/s3_macos-15.json), [Intel](evidence/s3_macos-15-intel.json) |
| S4 | passed | Fixtures passed in 12 of 12 toolchain and platform cells. Under QEMU on the ARM64 laptop, the Rust linux/amd64 cell fails because rustc crashes with a segmentation fault. The same cell passes on a native x86_64 GitHub Ubuntu runner: manual CI job `s4-rust-amd64-native`, run 49586951824 on main commit 6ce1b06, with status ok, rustc 1.100.1, the same base image digest as the failing emulated cell, and three fixture samples without errors. Rust amd64 is therefore verified natively, not under emulation on the laptop. Rust linux/arm64 passed natively, and the Cargo golden cases use it. | [Toolchains](evidence/s4_summary.json), [Rust amd64 native](evidence/s4_rust_amd64_native.json), [Rust amd64 emulated cell](evidence/s4_rust_amd64.json), [QEMU crash output](evidence/s4_rust_amd64_qemu.txt), [Rust arm64 cell](evidence/s4_rust_arm64.json) |
| S5 | passed | Independent verification passed for all 14 golden cases in six ecosystems. Python on linux/ppc64le: `py-orjson-ppc64le-repair`, `py-orjson-ppc64le-compatible`, `py-pyyaml-ppc64le-unrepairable`. npm on linux/ppc64le: `npm-esbuild-ppc64le-repair`, `npm-esbuild-ppc64le-compatible`, `npm-lightningcss-ppc64le-unrepairable`. Cargo, Go, Maven, and C++ (Conan) on linux/arm64: `cargo-tokio-arm64-repair`, `cargo-tokio-arm64-compatible`, `go-chi-arm64-repair`, `go-chi-arm64-compatible`, `maven-logback-arm64-repair`, `maven-logback-arm64-compatible`, `conan-ut-arm64-repair`, `conan-ut-arm64-compatible`. `scripts/check_golden_cases.py` checks the pins, isolation, and coverage of all 14 cases offline and runs in CI. | Python: [repair](evidence/s5b_verify_py-orjson-ppc64le-repair.json), [compatible](evidence/s5b_verify_py-orjson-ppc64le-compatible.json), [unrepairable](evidence/s5b_verify_py-pyyaml-ppc64le-unrepairable.json). npm: [repair](evidence/s7_verify_npm-esbuild-ppc64le-repair.json), [compatible](evidence/s7_verify_npm-esbuild-ppc64le-compatible.json), [unrepairable](evidence/s7_verify_npm-lightningcss-ppc64le-unrepairable.json). Cargo: [repair](evidence/cargo_verify_cargo-tokio-arm64-repair.json), [compatible](evidence/cargo_verify_cargo-tokio-arm64-compatible.json). Go: [repair](evidence/go_verify_go-chi-arm64-repair.json), [compatible](evidence/go_verify_go-chi-arm64-compatible.json). Maven: [repair](evidence/maven_verify_maven-logback-arm64-repair.json), [compatible](evidence/maven_verify_maven-logback-arm64-compatible.json). Conan: [repair](evidence/conan_verify_conan-ut-arm64-repair.json), [compatible](evidence/conan_verify_conan-ut-arm64-compatible.json) |
| S6 | partly | The hotspot tunnel served public health checks from a second network. An authenticated call from a second network is pending. | [Hosting probe](evidence/s6_hosting_probe.md) |
| S7 | partly | Case timings and an evaluation projection are available. The timing sample has no matched native/emulated pair. | [Timing summary](evidence/s7_timing_summary.json) |
| S8 | passed | The clean-clone scaffold check passed. | [Clean clone](evidence/s8_clean_clone.json) |

## Decision record

- Fix the evaluation model at Gemini `gemini-3.5-flash-lite` and use Groq `openai/gpt-oss-120b` for failover. [Gemini probe](evidence/s1_gemini.json), [Groq probe](evidence/s1_groq.json)
- Use ppc64le as the third CPU. It had the lowest median pure-Python install time among the emulated targets. [CPU results](evidence/s2_summary.json)
- Use the pinned Python, Node, Rust, Go, Maven, and C++ images for approved fixtures on arm64. Use the verified amd64 images for the five toolchains that pass under emulation. Verify Rust amd64 on a native amd64 runner with the manual `s4-rust-amd64-native` CI job, which has run and passed. [Image pins and results](evidence/s4_summary.json), [Rust amd64 native](evidence/s4_rust_amd64_native.json)
- Host on the laptop and start the Cloudflare quick tunnel from a phone hotspot. Poll for progress because the tunnel buffers SSE. The college network blocks access to `api.trycloudflare.com`. [Hosting probe](evidence/s6_hosting_probe.md)

## Open items

- S6 still needs an authenticated call from a second network.
- No college VM is available. There is no stable hostname, and any domain cost needs guide consent.
- S7 has no matched native/emulated pair. The AI latency in the projection comes from synthetic tool loops. [Timing summary](evidence/s7_timing_summary.json)
- G6 still needs Windows and macOS case evidence. S3 used an approved dispatch fixture.

## Optional hosting

An AWS Free-plan account with credits is an option for an on-demand worker. There is no paid fallback.
