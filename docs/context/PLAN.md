# Implementation Plan Revision 4 (reference copy)

Reference copy converted from the Word plan kept in the Claude Project. In a conflict, sections 15-15H govern; the Word original is the approved version.

Source: ReproProof_Implementation_Plan_Revision_4.docx (Revision 4 baseline, 11 December 2026). Converted to markdown for the planner; tables kept as tables. Revision precedence: Sections 15–15H (Revision 4) govern delivery and acceptance in a conflict; Revision 3 (Section 14) and Revision 2 (Section 13) follow; Revision 1 is Section 3A. Prepared for the student, the college. Planning date 10 Dec 2026; 70 days.

Title in the plan: "A Middleware for Cross-Architecture Interoperability in Software Development"; "ReproProof – temporary internal reference name". The final title confirmed on 15 Dec 2026 is "A Middleware for Cross-Architecture Interoperability for Software Implementation" (see Part A and the naming decision in Part C). The plan was left unchanged.

## 1. Project definition and scope approval

The product accepts software projects, identifies target dependency incompatibilities, repairs supported dependency/build configurations, and validates the result. A successful job returns the complete repaired source and evidence. Development proceeds CLI first, externally usable REST API second, and website last; all use the same middleware.

The research objective is to implement and evaluate three dependency repair search strategies: rule-based RADRS (RADRS-R), agentic AI RADRS (RADRS-A), and hybrid RADRS (RADRS-H). The final default strategy will be selected using measured results rather than assuming AI improves performance.

| Scope decision | Planning baseline |
|---|---|
| Coverage | At least 3 CPU architectures, target 4; Linux, Windows and macOS; at least 6 language ecosystems. |
| AI | Mandatory multi-model agentic search; free inference tiers and local models only; no paid fallback. |
| Release | Controlled-access research prototype with actual repairs, not a report-only tool. |
| Status | Proposed scope for guide review; platform support and research claims require verification. G0 readiness and approved preparation window required (15A–15B). |

Revision colour notes in the original: Yellow = Revision 1 (automatic detection, Section 3A); light blue = Revision 2 (deployment, Sections 13–13D); green = Revision 3 (delivery controls, Section 14); lavender = Revision 4 (resilience, Sections 15–15H). 70 days, 17 features, 21 modules and nine versions unchanged. Approx. 5 preparation days require approval; the 70 formal days are unchanged.

## 2. Functional scope and feature baseline

| ID / feature | Expected behaviour and acceptance |
|---|---|
| F01 Source acquisition | Accept local project (CLI), ZIP or approved HTTPS Git URL; record commit/hash; preserve original. |
| F02 Environment detection / target selection | Automatically probe OS, CPU, runtime and relevant ABI; allow manual target or imported profile. Verify target capability; label unknowns. |
| F03 Project detection | Detect manifests, package manager and declared runtime/platform constraints; require selection when ambiguous. |
| F04 Dependency analysis | Read direct and resolved transitive dependencies when available; detect target constraints and failure evidence. |
| F05 Rule-based search | Discover, filter and rank bounded repair candidates using registry metadata and deterministic rules. |
| F06 Agentic search | Model plans tool calls, retrieves evidence, proposes structured candidates and revises after validation feedback. |
| F07 Hybrid search | Combine rule and agent proposals; deduplicate and validate against a common policy. |
| F08 Model failover | Resume on another independent free provider; preserve completed tool work and global budgets; prove with injected failure and live secondary. |
| F09 Automatic repair | Modify a copy of manifests, lockfiles and approved build/environment configuration; regenerate lockfiles via native tools. |
| F10 Target execution | Probe actual runner OS/CPU/runtime/ABI; dispatch, install, build and execute; return verified evidence or explicit unavailable status. |
| F11 Validation | Verify install/build/run, run supplied tests or expected-output checks, and repeat clean executions when feasible. |
| F12 Downloadable output | Return repaired source ZIP, dependency diff, JSON/HTML report, logs and run instructions; no secrets or caches in ZIP. |
| F13 Strategy modes | Analyse only, automatic repair, explicit R/A/H, and research comparison; distinguish fallback from strict experiments. |
| F14 CLI, API and web | CLI first; documented external REST API next; website last. Submit jobs, check status/logs, cancel and download artifacts. Publish and deploy per Sections 13A–13C. |
| F15 Research evidence | Record attempts, failure categories, timing, candidate changes, tokens, tool calls, model IDs and validation outcome. |
| F16 Security and reliability | Restricted execution, bounded resources, safe ZIP extraction, URL and tool allowlists, redacted logs, no host secrets. |
| F17 Configuration and cache | Persist job state, registry data, model allowlist and benchmark traces; retain reproducibility provenance. |

Priority rule: F01–F17 are release requirements. Scope is deliberately limited to declared repair classes and verified platform combinations. Universal architecture is an extensibility objective, not a promise to repair every application.

Out of scope for version 1.0: unrestricted public execution of arbitrary user submissions; full source rewriting; cross-language translation; GUI or device-driver porting; automatic migration of proprietary SDKs; guaranteed repair of every transitive conflict; all possible OS/architecture/runtime combinations; paid model APIs; production-grade multi-tenant hosting.

Output contract: Successful repair = complete source ZIP and verified evidence. Already compatible = unchanged project and report. Partial repair = clearly labelled candidate ZIP only if requested, with failed checks. Unrepairable or unavailable platform = report with reasons; never label a failed or untested candidate as a verified repair.

## 3. Target compatibility matrix

Normalize detected OS, CPU, runtime, package manager, relevant ABI/libc and execution backend. Keep user, source, host and target profiles separate. This is the intended matrix, not an achieved support claim.

| CPU | Linux | Windows | macOS |
|---|---|---|---|
| x86-64 / amd64 | Native remote or emulated | Native runner | Native runner if available |
| ARM64 / aarch64 | Native WSL2/Docker | Native local or remote | Apple Silicon runner |
| PowerPC / ppc64le | QEMU; candidate third CPU | Not planned | Not planned |
| RISC-V / riscv64 | QEMU; candidate third/fourth CPU | Not planned | Not planned |

Six required language ecosystems:

| Language | Manifest / tools | Initial repair boundary |
|---|---|---|
| Python | requirements.txt / pyproject.toml; pip | Version pins, compatible wheels, resolver checks. |
| JavaScript | package.json; npm | Versions, optional native packages, lockfile. |
| Rust | Cargo.toml; Cargo | Crate versions/features; target-specific entries. |
| Java | pom.xml; Maven | Artifact versions; selected native classifiers. |
| Go | go.mod; Go Modules | Module versions and supported build targets. |
| C++ | conanfile; CMake/Conan | Conan dependency versions and supported profiles. |

Candidate matrix is illustrative (48 theoretical pairs for the original four CPUs). Third CPU may be ppc64le, riscv64, s390x or armv7 with guide approval. Each of six languages, three CPUs and three OS families needs actual repair evidence. No full Cartesian coverage promised; Docker Linux is not native Windows/macOS. Select at G0; verify at G6.

## 3A. Revision 1 – automatic environment detection

Detect factual environment information deterministically; all three RADRS variants use the same verified target profile. No AI inference is required for environment detection.

| Detection source | Method / scope | Acceptance evidence |
|---|---|---|
| Browser (user) | User-Agent Client Hints where available; manual override. | OS/CPU hints only; runtime/ABI unknown. |
| Source project | Read manifests, lockfiles, CI, Dockerfiles and build configs. | Declared constraints; original environment unknown if absent. |
| Host / target runner | platform, uname, OS APIs; probe actual runtime, process CPU and emulation. | Separate host and target; record observed values. |
| Python / JavaScript | sysconfig, packaging.tags; Node process.versions. | SOABI/wheel tags; Node module ABI/Node-API. |
| Rust / Java | rustc target cfg; JVM properties and native classifiers. | Target triple, compiler/JDK; JNI platform. |
| Go / C++ | go env; compiler and Conan profile; binary inspection if needed. | GOOS/GOARCH/CGO; compiler, libc and C++ ABI. |

Profile contract and acceptance: record requested vs observed values, provenance, confidence/unknown status, CPU bitness, relevant ABI and native/emulated status. CLI: `reproproof detect --output environment.json`; allow profile import and manual selection. Browser cannot reliably inspect installed runtimes or ABIs. Probe inside the selected runner before repair; reject mismatches. ABI is ecosystem-specific, not a single universal identifier.

Change summary: F02/F03/F10/F14; M03/M12/M13/M16/M17; environment tooling; CLI → API → web gates in v0.1/v0.6/v0.7. Existing version durations and module identifiers unchanged.

## 4. System architecture and processing contracts

Architecture: modular Python middleware with acquisition, environment profiling, ecosystem adapters, platform runners, search, validation and reporting. The CLI is the first client; the external REST API is the second; the website is the final client. No interface contains repair logic.

| Layer | Responsibilities |
|---|---|
| CLI → API → Web | Typer CLI uses the shared job service; FastAPI exposes it to external clients; React consumes the stable API only after its gate passes. |
| Job orchestration | Normalize inputs, allocate workspaces, select adapter/runner and strategy; enforce budgets and job transitions. |
| Dependency model | Represent package identity, constraints, resolved graph, platform evidence, candidate edit set and repair cost. |
| RADRS strategy | R generates rule candidates; A uses agent tools; H combines both. Shared candidate verification and execution. |
| Ecosystem adapters | Detect manifests, parse constraints, resolve and edit dependency files, construct install/build/test commands. |
| Platform runners | Verify target profile; dispatch to isolated Linux Docker/QEMU or approved native/remote worker; authenticate, transfer immutable inputs, track status/cancel and collect evidence (15F). |
| Validation and storage | Collect exit codes, test results, repeated-output evidence, artifacts, traces and benchmark metrics. |

End-to-end workflow: submit source and target → acquire immutable snapshot → detect ecosystem and environment → verify target profile → baseline install/build/test → classify failure → discover and verify candidates → apply to clean copy → validate → accept, reject or continue within budget → package output.

Core contracts: JobSpec and TargetSpec identify inputs and target. EnvironmentProfile stores requested/observed OS, CPU, runtime, ABI and provenance. DependencyGraph and RepairCandidate represent search state. ExecutionResult, ValidationResult and RepairResult preserve observed evidence, final status, patch and artifacts. Adapters/runners implement typed interfaces.

## 5. Individual implementation modules

### Foundation

| Module / version | Implementation tasks | Definition of done |
|---|---|---|
| M01 Foundation v0.1 | Repository, environment lock, CI, common schemas, adapters and runner contracts. | Unit tests and runtime capability probes pass. |
| M02 Acquisition v0.1, v0.6 | Safe local copy first; Git URL/ZIP import before CLI completion; hash, cleanup and archive checks. | Original unchanged; unsafe inputs rejected. |
| M03 Environment model v0.1, v0.5–0.7 | Probe OS, CPU, runtime and relevant ABI; distinguish host/target and native/emulated; export profile. | Verified target profile; unknowns and mismatches handled. |
| M04 Job controller v0.1, v0.7 | Bounded jobs, status, cancellation, failure transitions and workspace isolation. | End-to-end job and cancellation tests. |
| M05 Dependency graph v0.1–0.2 | Parse manifest; resolve graph through package manager; distinguish direct/transitive constraints. | Fixture graphs and resolution tests pass. |
| M06 Failure classifier v0.1–0.2 | Parse errors; classify version, platform, runtime, conflict, build or unknown. | Labelled fixtures; unknown errors not overclaimed. |
| M07 Rule search v0.2 | Registry retrieval, candidate generation, constraints, scoring, priority queue and visited set. | Multiple candidates explored; bounded termination. |
| M08 Candidate executor v0.1–0.2 | Apply typed edits in clean workspace; regenerate lockfiles; reject invalid changes. | Original preserved; repeatable patch and validation. |

Dependencies: M01 precedes M02–M06; M05 and M06 feed M07; M08 is shared by all search strategies. Implement vertical slices, not every possible feature at once.

### AI and expansion

| Module / version | Implementation tasks | Definition of done |
|---|---|---|
| M09 AI gateway v0.3 | Provider adapters, free allowlist, capability checks, quotas, retries, circuit breaker, state. | Two independent free providers: injected failure, live secondary, preserved state; extra models capability-tested as available. |
| M10 Agentic search v0.3 | Tool registry, bounded planning loop, evidence retrieval, candidate schema and feedback. | Multi-step tool use and recovery from failed candidate. |
| M11 Hybrid search v0.4 | Rule and AI candidate merge, deduplication, shared ranking, rule-first escalation. | R/A/H run on identical fixtures; trace records source. |
| M12 Ecosystem adapters v0.1, v0.5 | Six adapters; manifest and runtime/ABI probes; contract tests and bounded repair. | Six ecosystems: one verified repair and one negative control each; R/A/H regression. |
| M13 Execution backends v0.1, v0.6 | Linux native/emulated; approved Windows/macOS runners; dispatch, secure artifact transfer, status/cancel, target probe and result retrieval (15F). | Actual repair on 3 CPUs/3 OS families; integrated remote job path; CI install alone insufficient. |
| M14 Validation engine v0.1–0.8 | Baseline, build/run/test gates, repeated execution, output oracle and failure statuses. | Reject known bad repairs; report missing test oracle. |
| M15 Evidence / artifacts v0.1, v0.7 | JSON/HTML, patch, ZIP, sanitized logs, checksums, run guide and job storage. | Download opens; changes and status match evidence. |

Dependencies: M09 and M05 feed M10; M07 and M10 feed M11. M12 and M13 implement shared contracts, and M14 validates all strategies. M15 collects outputs from the shared pipeline.

### Product and evaluation

| Module / version | Implementation tasks | Definition of done |
|---|---|---|
| M16 CLI → API v0.1, v0.6–0.7 | CLI run/analyse/detect/compare first; then versioned REST jobs, logs, cancel and artifacts; OpenAPI docs. Package CLI; deploy authorized API (13A–13B). | CLI tests pass; independent HTTP client passes before web starts. |
| M17 Website v0.7 | After API gate: source input, auto/manual/profile target, status/logs, cancel, results, reports, ZIP and matrix; comparison view may be basic. Deploy static frontend (13B). | Browser end-to-end test for successful and failed job. |
| M18 Security v0.1–1.0 | From first execution: safe ZIP/URL, allowlisted tools, isolated workers, no host secrets, resource/egress limits, auth and redaction (15F). | Adversarial input tests pass; controlled access enforced. |
| M19 Benchmark suite v0.1–0.8 | Collect fixtures, labelled failures, real projects, test oracle, environment pins and baselines. | Versioned cases and reproducible commands. |
| M20 Evaluation v0.4–0.8 | Run matched R/A/H trials; measure outcomes, analyse results, select default. | Raw results, scripts, plots and documented selection. |
| M21 Release / docs all; v1.0 | README, architecture, status, decisions, setup, user guide, viva and report. | Tagged release; clean installation and demo rehearsal. Verify published package and deployment (13C). |

Feature-to-module traceability: F01–F04: M02, M03, M05, M06, M12, M13. F05–F08: M07, M09–M11. F09–F11: M08, M12–M14. F12: M15. F13–F14: M04, M16, M17. F15: M19, M20. F16–F17: M01, M04, M09, M15, M18. M21 covers all features. Every module requires a specification, implementation, automated tests, actual results, documented limitations and a Git commit. No module is complete merely because an AI coding agent reports completion.

## 6. Selected technology stack

| Layer | Technology and purpose |
|---|---|
| Development | Python 3.12; Ubuntu WSL2; Git/GitHub, worktrees; locked environment; Python cross-platform bootstrap (Make optional). |
| Core middleware | Python, Pydantic, pathlib, tempfile, subprocess, hashlib, logging; platform, sysconfig, struct, ctypes and packaging.tags for probes. |
| Search | dict/list/set, adjacency lists, heapq; bounded best-first search, visited states, repair scoring and constraints. |
| Registry / manifest | HTTPX; packaging; tomllib/TOMLKit; PyYAML; JSON/XML standard library; ecosystem-specific tooling. |
| Backend | FastAPI, Uvicorn, versioned REST/OpenAPI, bounded worker, Server-Sent Events; curl/HTTPX external client tests. |
| Frontend | React, Vite, TypeScript, Tailwind, shadcn/ui, React Router; TanStack Query/Recharts as needed; Client Hints; after API gate. |
| CLI | Typer and Rich; first functional interface; detect/export profile and common job service. |
| Persistence | SQLite and SQLAlchemy; local filesystem for source/artifacts; schema migration as needed. |
| Artifacts | zipfile, difflib/Git diff, Jinja2; JSON, CSV and HTML. |
| Execution | Docker/Buildx, QEMU, approved native runners/CI; OS probes, rustc/go env/Conan profiles and optional readelf/LIEF. |
| Quality | Pytest, pytest-cov, Ruff, mypy; Vitest, ESLint, Playwright; three-OS CI, adapter conformance, fault injection and replay fixtures. |
| Evaluation | Pandas, NumPy, Matplotlib; SciPy if justified; psutil for local monitoring. |

Version pins, image digests and package-manager versions are recorded during environment preflight. Use a single-worker local prototype; no Kubernetes, Redis or production database needed. Deployment tooling and alternatives: Section 13 (Revision 2).

## 7. Agentic AI and multi-model gateway stack

The AI agent uses custom Python tool calling with Pydantic schemas, HTTPX, google-genai, Groq SDK and an OpenAI-compatible OpenRouter client. Ollama or llama.cpp supplies the local fallback. Tenacity or a small explicit retry controller handles bounded retries; SQLite/JSON stores normalized agent state.

| Provider / candidate model | Role / condition |
|---|---|
| Google: gemini-3.5-flash-lite | Initial primary; confirm free project access and tool calling. |
| Groq: openai/gpt-oss-120b | Independent provider fallback; free-plan eligibility. |
| Groq: qwen/qwen3.8-27b | Alternative tool-capable model; preflight required. |
| Groq: openai/gpt-oss-20b | Lower-complexity fallback; test actual availability. |
| Google: gemini-3.1-flash-lite | Secondary Google option; quotas may be shared. |
| OpenRouter: openrouter/free | Free routing; require tool support and actual model trace. |
| Local: qwen3.5:4b | Quantized offline inference; test RAM and speed. |

Fallback policy: retry transient errors once, then switch to a healthy free model, preferably an independent provider. Keep search state, evidence, visited candidates and remaining global budgets. Reject invalid tool calls; do not treat ordinary failed candidate validation as provider failure.

Start with 5 model iterations, 10 tool calls, 12,000 total tokens and shared candidate/time budgets. Cap actual provider requests separately (including retries). Enforce free-only billing; automatic mode may use R if AI fails; strict A/H records unavailable status. See Section 15E for budget checks.

Models are candidates, not a verified live account configuration. Free-tier limits, routing, privacy terms and local performance require preflight. See references [1]–[6]. G3 requires live failover between two independent free AI providers; additional model options remain targets, not guaranteed active services. Rule fallback does not meet G3.

## 8. RADRS implementation and acceptance logic

RADRS-R (deterministic rule-based search): classify baseline failure; use adapter-specific metadata to generate allowed edits; filter incompatible candidates; rank by repair cost; enqueue candidates; apply highest-priority unvisited state in a fresh workspace; validate; expand or stop within limits. Do not implement a replacement package manager.

RADRS-A (agentic AI search): provide sanitized failure context and verified target environment profile (OS, CPU, runtime, relevant ABI). The model chooses allowlisted registry/documentation tools and proposes structured edits with evidence. Deterministic checks verify identity, constraints and policy. Validation feedback guides further search.

RADRS-H (hybrid search): generate rule candidates first and escalate to AI when candidates are exhausted or insufficient under a predeclared rule. Merge and deduplicate proposals, rank them under the shared policy and test in clean workspaces. Record whether each candidate came from rule or AI discovery.

Shared verification and search policy: candidate cost may combine number of edits, normalized version deviation, risk and estimated execution cost. Weights and normalization remain provisional until pilot evaluation. Mandatory gates: permitted edit, existing package, valid constraints, correct target, successful applicable build/run and test oracle. No test oracle means limited validation, not functional equivalence. Stop on a verified candidate, exhaustion, cancellation, timeout or resource limit. Record no-repair, partial, unsupported, infrastructure unavailable or verified status. A bounded search cannot establish global optimality.

## 9. Version-wise master implementation timeline

The nine formal versions use 70 development days. G0 preparation precedes Day 1 (approximately 5 working days, subject to guide approval). If the limit includes preparation, explicitly replan before starting. Security, tests, research and documentation continue throughout. Sections 15–15H govern resilience and G0; G1–G7 and Day 52 freeze remain.

| Version | Days / duration | Primary milestone / modules |
|---|---|---|
| v0.1 MVP | 1–8 / 8 days | CLI-first Python vertical slice and detection; M01–06, M08, M12–16, M18–19. |
| v0.2 Rule RADRS | 9–18 / 10 days | Independent search and graph; M05–08, M14. |
| v0.3 Agentic RADRS | 19–26 / 8 days | AI agent and multi-model failover; M09–10, M18. |
| v0.4 Hybrid RADRS | 27–31 / 5 days | Combined strategy and pilot comparison; M11, M20. |
| v0.5 Six ecosystems | 32–43 / 12 days | Six bounded adapters and runtime/ABI probes; M03, M12, M05–08, M14. |
| v0.6 Platform expansion | 44–52 / 9 days | Three CPUs and three OS families, complete CLI; M02, M03, M13, M16. Freeze engine at G6. |
| v0.7 API → website | 53–58 / 6 days | External API gate first; then web/downloads; M02, M04, M15–18. |
| v0.8 Research evaluation | 59–65 / 7 days | Protected matched trials and strategy selection; M19–20. No feature expansion. |
| v1.0 Final release | 66–70 / 5 days | Security, regression, docs and demo; M18, M21. |

Total: 70 formal development days plus approximately 5 preparation days if approved. Start probes at G0; automate benchmarks from the first slice. Day 70 is release/conditional contingency, not new feature work. See Sections 13C and 15D for milestones and actual slack.


## 10. Detailed implementation plan

### MVP to hybrid

| Period | Implementation sequence | Release gate |
|---|---|---|
| v0.1 Days 1–8 | D1 confirm G0/CI; D2 freeze all-six contracts and conformance kit; D3 source/Python parse; D4 Docker/probes; D5 failure; D6 repair; D7 CLI/ZIP/JSON; D8 tests/doctor. Deferred S5–S8 due D2. | G1: real Python repair; compatible and unrepairable controls; original preserved. Probe second Linux target if available. |
| v0.2 Days 9–18 | D9–10 logic/data structures; D11–12 graph/classifier; D13–14 registry/candidates; D15 profile constraints; D16 score/queue; D17 search; D18 tests. | G2: at least 3 Python repair cases; no AI calls; reject bad candidates; bounded search and recorded patch. |
| v0.3 Days 19–26 | D19 provider contract; D20 Gemini/Groq; D21 OpenRouter/local smoke tests; D22 failover/quotas; D23 tools; D24 agent/state; D25 validation feedback; D26 failure tests. | G3: live tool-directed repair; injected 429/timeout and live independent secondary; state preserved; no paid fallback. |
| v0.4 Days 27–31 | D27 hybrid design; D28 merge/dedup; D29 shared scoring; D30 conditional escalation; D31 matched pilot. | G4: matched CLI R/A/H pilot; measure quota and throughput; predeclare comparison protocol. |

Implementation checkpoint: by Day 31, all three strategies should be usable through the CLI. No website work until the CLI is complete and the externally usable API passes its gate. Local model performance and free cloud fallback are checked early.

### Ecosystem and product

| Period | Implementation sequence | Release gate |
|---|---|---|
| v0.5 Days 32–43 | D32–33 npm; D34–35 Cargo; D36–37 Go; D38–39 Maven; D40–41 Conan/CMake; D42–43 integration and Python regression. MVA/conformance per 15C; optional separate worktrees. | G5a D35: Python/npm/Cargo each repair + negative control. G5 D43: all six pass bounded repair and negative control; R/A/H regression. |
| v0.6 Days 44–52 | D44 runner integration and ZIP/URL checks; D45 Linux ARM64/amd64; D46–47 third CPU; D48 fourth CPU or buffer; D49 Windows; D50 macOS; D51 remote dispatch/profile/matrix/CLI; D52 packaging/regression. | G6: actual repair across 3 CPUs and 3 OS families; integrated dispatch, observed target evidence; full CLI. Day 52 freeze. |
| v0.7 Days 53–58 | D53 REST/artifacts; D54 OpenAPI, auth, external HTTPS gate; D55 web source/target/profile; D56 progress/results/download; D57 matrix/basic comparison or reduced polish; D58 browser/security and corpus freeze. | G7 D54: independent remote HTTPS repair/download. Only then build website; test success/failure and profile import. |

External API release gate (Day 54): publish versioned endpoints for capabilities, job creation, status, logs, cancellation, reports and downloads, with OpenAPI schemas and curl/HTTPX examples. An independent client must complete a repair and retrieve the ZIP without the CLI or website. Test invalid inputs, failed jobs and access controls. External use means authorized clients on the configured endpoint, not unrestricted public hosting. Include authenticated HTTPS access and external download tests (13B).

Web product minimum: website starts only after CLI and external API gates. Minimum: source URL/ZIP, auto/manual/profile target, progress/logs, cancel, results, report and ZIP download, verified matrix and basic R/A/H comparison. Use simple tables rather than advanced charts. Controlled authentication is required; no elaborate account system. Deploy static client after API gate.

### Evaluation and release

| Period | Implementation sequence | Release gate |
|---|---|---|
| v0.8 Days 59–65 | D59 verify frozen cases, metrics and budgets; D60–62 balanced matched R/A/H batches; D63 repeats and held-out evaluation; D64 analyse/plot/audit; D65 choose default. Evaluation window protected. | Raw logs and reproducible metrics, paired results, default selection rationale, limitations. |
| v1.0 Days 66–70 | D66 integrate default and explicit modes; D67 security and regression; D68 final documentation; D69 rehearsal and viva; D70 package, tag, contingency. | Fresh setup works; real browser repair/download demo; report and source match measured evidence. |

Evaluation design: minimum 18 cases across six ecosystems, target 24 by D58; separate held-out cases where feasible. Three matched repetitions give 216 jobs at 24 cases (18 h at 5 min/job). If quota/compute requires, approve two matched repetitions before evaluation. Section 15E defines budgets, controls and reporting. Compare R/A/H using identical cases, target runtime, allowed changes, candidate/time limits and oracle; same fixed A/H model, no fallback. Record actual requests, tokens, cache conditions, model ID, failures and timeouts. Test failover separately. Freeze corpus/metrics at D58, verify D59; held-out cases must not tune the algorithm.

Metrics and selection: primary = verified repair rate on failing cases. Secondary: functional/repeat validation, median wall time including failures, candidate attempts, edit count, version deviation, tokens, tool calls and zero API charges. Choose highest verified repair rate subject to validity; break near-ties using lower latency and fewer edits according to a predeclared policy. Report paired uncertainty and per-category results, not unsupported novelty claims.

## 11. Development workflow, risks and final deliverables

Original tool roles in the plan (superseded for implementation by Part A section 2: ChatGPT is planner; Claude Code implements, reviews and pushes):

| Tool | Original responsibility |
|---|---|
| ChatGPT Plus | Planning, algorithm reasoning, task specs and research; Codex for core, CLI, runners, API, tests and packaging. |
| Antigravity IDE / Gemini | Language adapters, integration and frontend. |
| Claude Pro / Claude Code | Implement complex RADRS/validation modules; independently review critical diffs from other agents. |

Keep AGENTS.md, requirements, architecture, adapter contract, RADRS design, platform matrix, current status and decision log in the repository. Assign one bounded module per agent task, share relevant files/diffs and actual test output, and commit only verified changes. Product API models are separate from paid development subscriptions. One implementation owner per task; another agent reviews critical changes only. Use separate branches/worktrees for independent work.

| Key risk | Mitigation / fallback |
|---|---|
| Runtime images or native runners unavailable | G0 preflight; approved CPU/provider/hosting alternatives; prove real repair and integrated dispatch; label unavailable combinations. |
| Free AI quota or provider failure | Free-only gateway; cache, cap usage, local fallback; strict research runs remain labelled. |
| Untrusted source / secrets | Approved projects only; isolate workers; no host mounts, privileged mode or credentials; restrict network and downloads. |
| Time overrun | Cut UI polish, fourth CPU, extra OS/CPU pairs and advanced repair depth first. Keep six bounded adapters and two-provider failover; any mandatory scope reduction needs guide approval (Section 14). |

Final deliverables: tagged middleware source, working CLI and documented externally usable API, website, six adapters, environment profiles and runner matrix, R/A/H, AI gateway, benchmark fixtures, raw data, charts, tests, documentation, repaired ZIP demonstration, academic report and presentation. Installable CLI package, API access instructions, OpenAPI contract, hosted web client and release artifacts (Sections 13A–13D).

## 12. Approval checklist and technical references

Decisions pending guide/user approval: exact six ecosystems and third/fourth CPU choice; acceptance threshold for each platform; 70-day start date; permitted source edits; benchmark size; free-provider accounts; controlled-access deployment. The project title is formal; ReproProof is an internal shorthand. No implementation or measured results are claimed by the plan document. Approve G0 preparation, equivalence pools and any cost/scope exceptions separately (15H).

Technical references (checked 10 December 2026): [1] Google Gemini API pricing https://ai.google.dev/gemini-api/docs/pricing; [2] Groq model catalogue https://console.groq.com/docs/models; [3] Groq rate limits https://console.groq.com/docs/rate-limits; [4] OpenRouter free model router https://openrouter.ai/openrouter/free; [5] Ollama Qwen 3.5 model library https://ollama.com/library/qwen3.5; [6] Google Gemini API documentation https://ai.google.dev/gemini-api/docs; [7] Docker multi-platform builds https://docs.docker.com/build/building/multi-platform/; [8] GitHub-hosted runners reference https://docs.github.com/en/actions/reference/runners/github-hosted-runners. References [7]–[8] support the proposed execution approach, not proof of availability for every language/platform combination. Check account-specific free quotas and terms before activation; use only approved benchmark source on public CI. Provider prices and runner images can change.

Scope freeze decision: proceed with v0.1 CLI-first after confirming requirements and contracts. Automatic detection is part of existing modules. Finish and test the external REST API before website development. Preserve 70 days; reduce UI extras if needed. Record future changes and their acceptance tests. Revision 2 adopts the distribution plan in Sections 13–13D, subject to provider and account preflight; no extra development days. Revision 3 uses the revised schedule's decision gates but retains the Revision 2 scope; see Section 14. No silent downgrade of mandatory targets. Revision 4 adds G0 and Sections 15–15H; no reduction in six repair adapters without explicit scope amendment.

## 13. Revision 2 – deployment stack and technology decisions

Objective: distribute one middleware core through a locally installable CLI, an independently usable REST API and a web client. CLI → API → website remains the required development order. Existing algorithm, scope, features, module IDs and 70-day version windows are unchanged.

| Layer | Selected deployment technology / decision |
|---|---|
| CLI packaging | pyproject.toml; Hatchling or setuptools (choose one at MVP); Python build; TestPyPI, PyPI, pipx and uv; GitHub Releases. |
| API and HTTPS | FastAPI/Uvicorn, versioned OpenAPI; local WSL2 server first, named Cloudflare Tunnel and controlled access for authorized remote clients. |
| Website | React/Vite static build on Vercel Hobby (eligible use); same REST API, HTTPS and explicit CORS origins. |
| Execution and storage | Docker/Buildx, QEMU, approved native workers; SQLite and local artifact directory. Optional GHCR image distribution. |
| Release automation | GitHub Actions CI, platform installation tests, Git tags and PyPI Trusted Publishing. |
| AI gateway | Retain custom free-only gateway; LiteLLM may be evaluated for provider routing, not a replacement for agent state or RADRS. |

Alternatives considered (not additional mandatory scope): Python over Go/Rust; Typer over Click/argparse; FastAPI over Flask/Django; React/Vite over Next.js/Vue; SQLite over PostgreSQL; Docker over Podman; REST/SSE over gRPC/WebSockets. Celery/RQ, MinIO and PostgreSQL are future scaling options; PyInstaller standalone builds and Caddy/Nginx are optional. No stack migration is proposed.

## 13A. CLI distribution and installation

M01, M16 and M21: package the shared Python engine and Typer entry point from the MVP. Expose the CLI as a real developer tool, not a collection of scripts. The proposed PyPI name is reproproof; check availability and ownership before publication.

| Milestone | Implementation and verification |
|---|---|
| Development build | Define project metadata, Python requirement, dependencies and console entry point in pyproject.toml. Install editable locally; verify --help and --version. |
| Package build | Use Hatchling or setuptools and python -m build; create wheel and source distribution. Test installation in clean environments, not only the development directory. |
| Pre-release | Publish to TestPyPI or distribute a versioned wheel. Test on Linux, Windows and macOS where available; verify ARM64/x64 installation independently of target execution support. |
| Stable release | Publish verified package to PyPI using Trusted Publishing; tag release and attach checksums, installation guide, changelog and limitations on GitHub Releases. |

Proposed user commands: `pipx install reproproof` / `uv tool install reproproof`; `reproproof --help` / `--version`; `reproproof doctor`; `reproproof detect --output environment.json`; `reproproof repair ./project --target linux/arm64 --strategy hybrid`. Local mode: doctor verifies Git, required runtimes, Docker/QEMU or approved native runner and configured free AI credentials. The repaired ZIP, report and patch are saved locally. Installing the CLI alone does not install all runtime dependencies. Optional extension: a CLI remote mode calls the documented REST API and downloads results without local Docker. Standalone executables (PyInstaller) may be built on supported native OS/CPU targets; not mandatory for v1.0. Commands are proposed interfaces, not published software.

## 13B. External API and website deployment

M04, M15–M18: run one bounded job worker with a persistent local job/artifact store. Publish an externally usable versioned REST contract and test it with curl/HTTPX before implementing the website.

| REST contract (proposed) | Purpose |
|---|---|
| GET /api/v1/health; /platforms; /languages; /models | Health and verified capabilities; never expose AI credentials. |
| POST /api/v1/jobs; /jobs/upload | Submit approved HTTPS URL or ZIP; validate limits; return job ID and queued status. |
| GET /api/v1/jobs/{id} | Job state, requested/observed target and validation status. |
| GET /api/v1/jobs/{id}/logs; /report; /download | Authorized logs, evidence and repaired ZIP. Use SSE where supported; polling fallback. |
| POST /api/v1/jobs/{id}/cancel | Cancel bounded job and clean temporary resources. |
| GET /docs; /redoc; /openapi.json | Swagger UI, API reference and machine-readable schema. |

Deployment sequence: first bind Uvicorn locally and test the API. Then use a named Cloudflare Tunnel with Access and scoped API authentication for authorized external users; do not expose raw Docker sockets or execution ports. Independent HTTPS client must submit, poll and download an actual repair before web work. Quick Tunnels may not support SSE; use polling if needed. After the Day 54 API gate, deploy the Vite static build on Vercel. Configure the HTTPS API base URL and restricted CORS; authenticate browser users without embedding long-lived secrets in frontend code. The UI contains no repair logic. Hosting and actual domain names are conditional on account and configuration checks.

## 13C. Deployment milestones within the existing 70 days

Integrated with M01, M13, M16–M18 and M21. No new modules, features or version durations. If infrastructure is not available, retain a documented local/controlled deployment and escalate any unmet external-access requirement.

| Version / period | Deployment milestone and completion evidence |
|---|---|
| v0.1 Days 1–8 | Package scaffolding, editable installation, doctor and first CLI repair; verify runner prerequisites. |
| v0.2 Days 9–18 | CLI alpha installation and rule-based repair smoke test. |
| v0.3 Days 19–26 | Free-provider configuration, safe secrets and fallback smoke tests. |
| v0.4 Days 27–31 | Internal CLI release; three strategies available through CLI. |
| v0.5 Days 32–43 | Install CLI across available OS/CPU clients; six ecosystem prerequisites documented. |
| v0.6 Days 44–52 | Complete CLI, third CPU/three OS repair and integrated dispatch; wheel/TestPyPI regression; G6 freeze. |
| v0.7 Days 53–54 | Deploy controlled external API, OpenAPI docs and independent HTTPS repair/download test. Day 54 gate. |
| v0.7 Days 55–58 | Deploy website only after API gate; browser repair/download, profile import, auth and failure tests. |
| v0.8 Days 59–65 | Verify deployed interfaces and benchmark runs; record actual latency and quotas. |
| v1.0 Days 66–70 | Release package, Git tag, documented endpoint and web client, clean setup and rehearsal. Day 70 contingency. |

Release rule: do not mark a public PyPI package or hosted endpoint as available until it has actually been published and tested. A self-hosted CLI/API may remain usable when a demonstration server is offline.

## 13D. Hosting feasibility, security and release boundaries

| Hosting option | Decision / limitation |
|---|---|
| Local WSL2 + named tunnel | Initial backend; zero additional hosting fees if eligible. Laptop must be on, internet connected; one bounded worker. |
| Oracle Cloud VM / student credits | Future option for always-on Linux worker; free capacity, account eligibility, quotas and VM availability unverified. |
| Render free / Vercel | Render may host a lightweight gateway only; sleep/ephemeral storage constraints. Vercel hosts static frontend, not Docker/QEMU jobs. |
| Native remote workers | Windows/macOS require matching native OS and architecture or approved isolated runner. GitHub Actions for controlled CI/benchmarks, not unrestricted user jobs. |

Security gate and cost boundary: limit service to approved projects and authorized clients. Apply URL/SSRF and ZIP checks, disposable least-privilege workers, network and resource limits, no host secrets or privileged mounts, job ownership, artifact expiry, log redaction and rate limits. A tunnel or container alone is not a safe boundary for hostile code. Target additional API/hosting fees: ₹0 within eligible free quotas, excluding electricity, internet, subscriptions and domain renewals. No paid model fallback or automatic paid compute. Continuous public availability and native worker access are not guaranteed.

Deployment documentation for preflight: PyPI packaging (packaging.python.org); Trusted Publishing (docs.pypi.org/trusted-publishers/); Cloudflare Tunnel (developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/); Vercel (vercel.com/docs); GitHub runners [8]. Confirm terms and account limits before use. Revision 2 decision record: selected PyPI/pipx, GitHub Releases, named tunnel and Vercel as the initial distribution path; optional alternatives remain conditional. No service, package name, domain or account has been provisioned.

## 14. Revision 3 – combined scope and delivery strategy

Revision 2 remains the product specification and technology baseline. The separate Revised 70-Day Schedule with Tiers and Decision Gates (11 Dec 2026) supplies risk controls, not permission to reduce mandatory scope. The integrated schedule in Sections 9–10 and the gates below take precedence over the companion schedule. No framework, language ecosystem, feature ID, module ID or version window is removed.

| Priority | Delivery boundary |
|---|---|
| Mandatory – Tier 1 | All 17 features and 21 modules: six bounded repair adapters; at least 3 CPU architectures and Linux, Windows and macOS with actual repair evidence; R/A/H; two independent free AI providers with working failover; CLI, external HTTPS API, functional website, ZIP and validation evidence. |
| Stretch – Tier 2 | Fourth CPU, extra OS/CPU pairs, deeper replacement or source edits, additional tested model options (including OpenRouter/local), advanced charts/UI polish, standalone binaries and always-on cloud hosting. Keep the seven-model registry target; do not claim untested options. |
| Repair depth | Python/Rust: deeper bounded search; npm: standard repair; Go, Maven and Conan/CMake: minimal manifest/version repair with real tests. Do not replace a repair adapter with detection-only support. |
| Platform coverage | Evidence covers each mandatory CPU, OS family and language at least once; no requirement to prove all 48 theoretical combinations. Publish exact tested combinations and unsupported cases. |

Change record: compared with Revision 2, add early infrastructure and six-adapter contract preflight; explicit G1–G7, Day 52 engine freeze, ongoing benchmarks, protected evaluation and multi-agent coding ownership. Python is established in v0.1–v0.4, freeing two days for six-adapter integration in v0.5. Neither a three-language outcome nor one-provider fallback is accepted as full scope. A reduced outcome requires recorded guide approval.

## 14A. Decision gates and recovery rules

Use G0 plus G1–G7 and G5a. Review evidence every five days. Individual tasks may be timeboxed and deferred, but failed mandatory gates block dependent releases; escalate unresolved gaps. Section 15D governs recovery and slack. No automatic extension or false success.

| Gate / deadline | Pass criteria and action if not met |
|---|---|
| G1 – Day 8 | One real Python repair; compatible/unrepairable controls; source unchanged. If blocked, simplify first repair and defer extra probes; do not build on broken execution. |
| G2 – Day 18 | Three verified Python repairs; rejects known bad candidates, no AI calls, bounded termination. Simplify scoring before cutting validation. |
| G3 – Day 26 | Live tool-directed repair; fault-injected primary failure; real independent secondary resumes state. Defer extra models/local inference, not two-provider failover. |
| G4 – Day 31 | All three strategies run through CLI on matched Python cases; shared validation and frozen protocol. Resolve blockers before expanding adapters. |
| G5a – Day 35; G5 – Day 43 | D35: Python/npm/Cargo repair and negative control. D43: six conformant adapters and R/A/H regression. Protect D42–43 integration; reduce depth, not count. |
| G6 – Day 52 | Three CPUs with native/emulated evidence as applicable; native Windows/macOS repairs; integrated dispatch; packaged CLI. Cut fourth CPU/extra pairs; freeze engine. |
| G7 – Day 54 | Authorized independent HTTPS client submits, polls and downloads actual repair; auth/invalid input tested. Fix endpoint or use approved alternative hosting; localhost is a fallback demo, not external acceptance. Website starts only after gate. |

Gates supplement the existing version acceptance criteria. Day 70 is contingency, not a place to add features.

## 14B. Benchmark pacing and protected evaluation

| Checkpoint | Cumulative target / evidence |
|---|---|
| Day 8 | 3 cases: repair, compatible and unrepairable; automated CLI output checks. |
| Day 18 | About 8 cases; include three actual Python repairs and negative controls. |
| Day 31 | About 12 cases; matched R/A/H pilot and fixed-model protocol. |
| Day 43 | At least 18 cases spanning six ecosystems; one verified repair and one negative control per ecosystem. |
| Day 58 | Aim for 24 cases, plus separate held-out cases where feasible; freeze corpus, environment pins and metrics before evaluation. |
| Days 59–65 | Protected evaluation; matched, balanced order; fixed model for A/H, no fallback in main comparison. Test operational failover separately. Raw results, plots and default selection. |

Each case records source commit/hash, manifests, registry snapshot or pinned artifacts, target image/runtime/ABI, oracle, allowed edits, budgets and actual outcomes. Record infrastructure failures and timeouts; do not count compatible controls as repairs. Report paired results and limited statistical power. Run held-out evaluation after selecting the default if feasible. No invented results.

Contingency order: remove UI polish/advanced charts; extra OS/CPU combinations and the fourth CPU; extra AI models and local inference beyond smoke tests; advanced repair operations. Preserve the minimal website, real repaired ZIP, six bounded language adapters, three CPU and OS-family repair evidence, two-provider failover, R/A/H and Days 59–65. If these cannot be delivered, document the shortfall and obtain guide approval before changing the baseline.

## 14C. Agent allocation and readiness checklist (original plan; superseded by Part A section 2)

| Version / task | Original preferred owner / review |
|---|---|
| v0.1, v0.6, API, packaging | Codex: core, CLI, detection, runners, REST and deployment; Claude Code reviews critical security and portability changes. |
| v0.2, v0.4 | Claude Code: approved rule/hybrid logic and validation; Codex independently checks tests/search behaviour. |
| v0.3 | Codex: AI gateway/agent loop; Claude reviews state, tool policy and failover. |
| v0.5 and website | Antigravity Gemini: adapters, integration and frontend; Codex or Claude reviews critical diffs. |
| v0.8 and v1.0 | Codex benchmark automation; Claude research/technical audit; ChatGPT planning, analysis, documentation and viva. |

G0 preflight replaces the larger Day 1 setup list; confirm all S1–S4 before formal start and complete S5–S8 by D2 at latest if approved. Day 2 validates all-six adapter/runner contracts and conformance tests (see 15A–15B). Use AGENTS.md and tool-specific rules referencing common requirements, architecture, RADRS design, task files and decision log. One agent edits a task at a time; share targeted diffs and test outputs, not the full repository repeatedly. Switch agents when quotas or blockers arise only after saving work and recording status. Paid development subscriptions are separate from free product inference. Status: proposed integrated plan; feasibility depends on preflight, time, actual test results and guide approval.

## 15. Revision 4 – resilience and change control

Basis: Revision 3 plus the ReproProof resilience plan (Revision 3 hardening), 11 Dec 2026. This revision adopts the resilience mechanisms and corrects conflicts found in the technical review. All 17 functional requirements (F01–F17), 21 modules (M01–M21), nine formal versions, six repair ecosystems, R/A/H and the CLI → external HTTPS API → website order remain the product baseline.

| Change area | Revision 4 decision |
|---|---|
| Preparation / time | G0: approximately five working days before the 70-day formal schedule, subject to approval. Total planned effort ≈ 75 working days, not 70 inclusive. |
| Equivalence pools | Any approved third CPU and any two independent free tool-capable providers, verified by real evidence. No silent substitution of analysis for repair. |
| Execution | Actual repair and integrated runner dispatch, not only CI detection. Security from the first execution. |
| Adapters | Minimum viable repair adapter for each of six languages; conformance tests, timeboxes and controlled worktrees. |
| Research | Computed quota/compute budget, matched repeats, fixed model, separate failover testing, held-out cases and protected evaluation. |
| Delivery | Realistic buffer accounting, backups, independent review, guide approvals and restore drill. |

Revision precedence: in a conflict, Sections 15–15H govern delivery and acceptance. No framework migration, new feature/module ID or formal version window is introduced. This is a proposed plan; no tests, quotas, approvals, hosting accounts or platform availability were verified by the document.

## 15A. G0 readiness – infrastructure spikes (S1–S4)

A spike is a timeboxed experiment that proves an assumption before dependent work. S1–S4 are hard blockers; no formal start unless they pass or a documented scope decision is approved.

| Spike / owner modules | Test and pass evidence | Failure route |
|---|---|---|
| S1 Free AI (M09–10) | Live structured tool call from two independent free providers; record model IDs, RPM/TPM/RPD or equivalent quotas and billing controls. Smoke-test OpenRouter/local if possible. | Replace failing provider with approved free tool-capable alternative. Confirm live secondary; no paid usage. |
| S2 Third CPU (M03/M13) | Run Python 3.12 or approved compatible runtime under QEMU on candidate CPUs. At least one installs and tests a native-wheel or compiled dependency; save observed CPU, ABI and timing. | Try ppc64le, riscv64, s390x or armv7; approved CI QEMU if local fails. No third CPU claim without repair evidence at G6. |
| S3 Native OS (M13/M16) | Windows and macOS native runner access; CLI skeleton doctor/detect outputs and CI artifacts. Verify ability to submit and retrieve an approved job, not only runner availability. | Windows local/CI; macOS approved hosted or borrowed Mac. If dispatch unavailable, escalate before promising web repair. |
| S4 Toolchains (M01/M12) | Pinned runtime images for Python, Node, Rust, Go, JDK/Maven, GCC/CMake/Conan on amd64 and arm64. Build/test trivial fixtures; save digests, versions and timing. | Select different base images or install pinned tooling. Record unavailable cells and guide decision. |

Gate G0: retain command, exit code, observed environment, elapsed time and artifact hash per experiment. A smoke test is not a full repair acceptance test.

## 15B. G0 readiness – fixtures, deployment and schedule

| Spike | Test / evidence | Failure route |
|---|---|---|
| S5 Golden cases | Six platform-related failures with known fix, independent oracle, pinned source/artifacts; baseline fails and fixed case passes twice from clean state. | Use alternate real case or clearly labelled synthetic fixture. Do not encode oracle fix in discovery. |
| S6 Hosting | Authenticated HTTPS hello-world from another network; SSE/polling; domain/tunnel and college VM check. | Approved VM or named tunnel; domain cost exception only with consent. |
| S7 Throughput | Measure native and emulated install/build/test, including Maven/Conan; project complete-job times and quota needs. | Reduce candidate budget or matched repeats only via documented pre-freeze protocol. |
| S8 Scaffold | Clean clone, bootstrap, three-OS CI and initial conformance kit with available golden fixtures. | Simplify tools; use Python bootstrap on Windows; finish full kit D2. |

Five preparation days (proposed): P1 S1, repo/CI skeleton and package name, API calls and quotas; P2 S2, Docker/QEMU CPU probes and throughput sample; P3 S3–S4 native runners and six toolchains, initial dispatch feasibility; P4 S5/S7 golden fixtures, test oracles, measured cycle times; P5 S6/S8 HTTPS, bootstrap, outstanding checks and decision record. S5–S8 should pass before Day 1; if approved, defer outstanding work to Day 2 only if at least four of six golden cases are ready. All four spikes must pass by Day 2 before dependent implementation. If preparation must fit within 70 days, obtain a revised schedule.

## 15C. Six minimum viable adapters and worktree policy

M12 conformance contract: detect/parse manifest, probe runtime and relevant ABI, retrieve registry evidence, apply bounded manifest/lockfile edit in a copy, install/build/test on target, report verified result. Each ecosystem needs at least one real repair and one negative control; all three strategies must run through the shared contract. One successful fixture does not establish general support.

| Ecosystem / days | Required minimum repair | Deferred depth |
|---|---|---|
| Python v0.1–v0.4 | Pin change for compatible wheel; check resolver; validate application. | Complex markers/extras and wider search. |
| npm 32–33 | Version and lockfile regeneration; one native package compatibility case. | Workspaces and overrides. |
| Cargo 34–35 | Crate version/feature or target-specific entry; compile and test. | Workspace/patch complexity. |
| Go 36–37 | Module version, target GOOS/GOARCH/CGO and test. | Replace directives and wider CGO. |
| Maven 38–39 | Artifact version or native classifier; build and test. | Profiles/BOM imports. |
| Conan/CMake 40–41 | Dependency version, profile-aware build and test. | Options/build-type matrix. |
| Integration 42–43 | All-six conformance and R/A/H regression; Python regression. | More fixtures if ahead. |

Timeboxes and parallel lanes: sequential order is the baseline. If contracts and tests are stable, use separate Git worktrees: A = npm/Cargo; B = Go/Maven/Conan. One owner per task, no shared-file edits, separate workspaces and caches; serialize heavy builds on the 16 GB laptop. Review and merge tested diffs only. An incomplete adapter is never marked shipped; defer extra depth, record gaps and protect integration. G5a is Day 35; G5 is Day 43.

## 15D. Decision gates, time reserves and recovery

| Gate | Additional R4 acceptance / recovery |
|---|---|
| G0 before Day 1 | S1–S4 passed or explicit revised scope; S5–S8 passed or approved D2 deadline; provider/CPU/hosting decision record. |
| G1 D8 / G2 D18 | Real Python repair + controls; original preserved; three-OS CLI CI. R has ≥3 verified Python repairs, bounded termination, no AI. |
| G3 D26 / G4 D31 | Injected provider failure and live independent secondary; no repeat of completed tool work. Matched R/A/H pilot and budget review. |
| G5a D35 / G5 D43 | First three conformant by D35; all six with repair/control and R/A/H regression by D43. Failed tasks may defer optional depth; failed gate blocks dependent release. |
| G6 D52 | 3 CPU and 3 native OS-family repair evidence (CPU emulation labelled); end-to-end remote dispatch; CLI install; freeze engine. |
| G7 D54 / D58 | Authorized remote HTTPS repair/download, invalid-input and auth tests. Website only after G7; D58 browser success/failure, profile, cancel, report, ZIP and corpus freeze. |
| D65 / D70 | Raw paired evidence and default rationale; release tag, clean install, documentation and demo. |

Actual reserve accounting: D48 fourth CPU and D57 advanced UI/chart polish are reclaimable (up to two days), not guaranteed free days. D40–41 are Conan work; D42–43 are protected integration unless all tests already pass. D70 is release first, contingency only for remaining time. Early completion creates conditional slack; do not budget 4–8 guaranteed days. Log lost days immediately; if >3 days lost by D43 or a mandatory gate is at risk, meet the guide that week. Cut optional depth before scope, never Days 59–65.

## 15E. Research quota and compute budget

Use the 24-case target and three matched repeats as the starting budget. A/H share one fixed model with fallback disabled in the main experiment. Hybrid may not call AI on every job. Log real requests (including retries), tokens, tool rounds, cache state and time; use independent fault injection for failover.

| Quantity | Calculation / ceiling |
|---|---|
| Total jobs | 24 × 3 strategies × 3 repeats = 216 |
| AI-capable jobs | 24 × 2 × 3 = 144 maximum |
| Provider calls | 144 × 5 = 720 only if an explicit 5-request/job cap includes retries; otherwise use actual configured request limit. |
| Tokens | 144 × 12,000 = 1,728,000 total ceiling; count provider-billed input/output/reasoning where exposed. |
| Compute | 216 × 5 min = 18 h; 2× planning margin = 36 h. Measure whole job, not only candidate build. |
| 3-day batch ceiling | 720 / 3 × 1.5 = 360 calls/day; 1,728,000 / 3 × 1.5 = 864,000 tokens/day. Also check RPM/TPM and reset times. |
| 2 matched repeats fallback | 24 × 3 × 2 = 144 jobs; 96 AI-capable; 480 calls and 1,152,000 tokens at same caps; 12 h raw / 24 h with margin. |

Recompute at G0, D31 and D58. The 72-hour D60–62 window is theoretical: subtract downtime, queue delays, sleep and supervision. Use measured complete-job times and quota availability; spread A/H across D60–65 if necessary while reserving analysis time. If needed, approve two matched repeats for all strategies before final evaluation; minimum 18 cases only with documented protocol. Do not switch model mid-comparison or discard failures. Replay recorded model responses for development regression, never as live evaluation evidence.

## 15F. Remote execution and security contract

M04/M13 must dispatch jobs from the same middleware used by CLI, API and web. CI runner availability or a standalone OS smoke test is not proof of remote repair functionality. Only approved fixture/source execution is in scope; an unavailable worker is a reported limitation, not a simulated success.

| Contract step | Required implementation / evidence |
|---|---|
| Capability discovery | Runner declares OS, CPU, runtime, ABI, native/emulated mode, supported language and capacity. Verify observed target before execution; reject mismatches. |
| Job transfer | Authenticated dispatch of immutable commit/ZIP and typed JobSpec, target, budget and allowed edits; checksum input. Do not send provider credentials to runner. |
| Worker execution | Disposable or appropriately isolated least-privilege worker. Execute allowed typed commands with time, memory, CPU, disk and egress limits. Native Windows/macOS approved workers only. |
| Job lifecycle | Queued/running/success/failure/unavailable/cancelled; heartbeat/timeout, cancellation, bounded retry and cleanup; return logs, manifest diff, tests, target profile and artifact checksums. |
| G6 integrated test | CLI/controller dispatches approved Windows and macOS repair requests; captures actual native evidence and retrieved artifacts. G7 verifies independent HTTPS job and download; website exposes only verified available targets. |

Security from first execution (M02, M09, M13, M18): allowlist source hosts and approved commits, prevent SSRF/redirect abuse, cap ZIP size/entries/decompression and reject traversal/symlinks. No privileged containers, host credentials, Docker socket or arbitrary shell tool calls. Isolate native jobs, redact logs, restrict AI context and untrusted documentation, enforce job ownership, auth, quotas, artifact expiry and cleanup. A tunnel plus Docker is not a safe boundary for hostile code. Public anonymous execution remains out of scope.

## 15G. Operating rhythm, recovery and evidence

| Activity | Operational rule / proof |
|---|---|
| Daily | Ten-minute status log: completed task, test evidence, blockers, next task and gate risk. Push reviewed changes; record model/tool usage and decisions. Do not commit secrets. |
| Every five days | Review gate evidence and risks; independent agent reviews critical search, security, portability and validation diffs. Tag verified gate passes; agent summaries alone do not count. |
| Clean bootstrap | Python bootstrap script for Linux/Windows/macOS; Make wrapper optional. Rebuild pinned setup from clean clone; verify on approved second machine or runner during week 1. |
| Backup and restore | Off-laptop copy of source, fixtures, model traces and append-only raw logs with checksums. Archive Docker images and pip/npm/Cargo/Go/Maven/Conan caches where permitted; test restoring one fixture and setup. Avoid storing tokens in archives. |
| Hosting recovery | Laptop serves controlled demos; prevent sleep during jobs. College/free VM conditional on approval, access and verified isolation. Test secondary hosting path; if unavailable, label external service unavailable. |
| AI agent ownership | Codex/Claude Code/Antigravity use shared AGENTS.md, contracts and task IDs. Save state and tests before switching; separate worktrees only for independent tasks. |

Evidence integrity and research controls: for each case pin source hash, dependency artifacts/registry metadata, runner image/runtime/ABI, permitted edits, expected outcome and test oracle. Keep golden fix outside agent discovery context. Include compatible and unrepairable controls; compute repair rate only on failing cases and false acceptance separately. Report infrastructure failures separately and in end-to-end reliability. Freeze protocol before final trials; report paired results, limited statistical power and any changes transparently.

## 15H. Approval, fallback boundaries and final release

| Decision to approve | Proposed boundary |
|---|---|
| Preparation | Approximately 5 working days outside the 70 formal days; if denied, explicit rescheduling before start. |
| Third CPU / native OS | Any one approved ppc64le/riscv64/s390x/armv7; native Windows/macOS evidence from approved local or remote workers; actual integrated repairs. |
| AI provider pool | Any two independent free, tool-capable providers. Inject failure and complete live secondary search; natural switches optional evidence. |
| Hosting / fees | Named tunnel or approved VM, static host alternatives; no paid AI/automatic paid compute. Domain costs require explicit consent; always-on availability not promised. |
| Adapter depth / website | Six conformant MVAs; thin website preserves source/target/profile, status/logs/cancel, report/ZIP, matrix and basic comparison. Charts/polish optional. |
| Evaluation | 18 minimum / 24 target with matched repeats (3 preferred, 2 only by approved pre-freeze change); label synthetic cases; hold-out if feasible. |
| Last resort | Four repair adapters plus two parse/probe only is a formal scope reduction, not equivalent six-language support. Activate only with explicit guide approval and revise claims. |

Release decision: retain the existing 17 features, 21 modules and 9 versions as the target. If any mandatory item fails after recovery, report the exact deficit and obtain written approval; no silent downgrade. Confirm G0 and all gates from actual test artifacts. No project can be guaranteed complete by AI tools or by this plan.

Sources: ReproProof Implementation Plan – Revision 3, 11 Dec 2026; ReproProof resilience plan (Revision 3 hardening), 11 Dec 2026. Free provider quotas, runner access, package name, domain, guide approval and actual timings remain unverified.
