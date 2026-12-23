# ReproProof - current state

Updated at the end of every task. If this file disagrees with the code or git tags, the code and tags win; fix this file.

## 1. Who and what
- Student: the student, MCA major project, the college. Guide: the guide. Timezone Asia/Calcutta.
- Final title (confirmed 15 Dec 2026): "A Middleware for Cross-Architecture Interoperability for Software Implementation". "ReproProof" is only the repo/working name.
- Repo: https://github.com/SABARISH0014/ReproProof (local E:\ReproProof). Python 3.12 middleware + CLI that detects dependency incompatibilities for a target OS/CPU/runtime, repairs supported manifests, validates the result. Three repair-search strategies: RADRS-R (rule), RADRS-A (agentic AI), RADRS-H (hybrid). Development order: CLI -> external HTTPS API (Day 53-54) -> website.
- Plan: Implementation Plan Revision 4 (70 days, modules M01-M21, gates G0-G7). Documentation/diary use the three-layer view (Layer 1 Input and analysis; Layer 2 Repair search; Layer 3 Repair, validation and execution), no module numbers. See the Project docs (plan docx, problem statement docx, naming decision md, diary format PDF).
- Machine: Windows ARM64 laptop, PowerShell 5.1, Docker Desktop, WSL2; editor was Antigravity; now Claude Code in the Claude desktop app.

## 2. Roles from now on
- ChatGPT (planner): writes the task spec for each day (scope, boundaries, what to report), triages review findings, explains design. It cannot see the repo or run anything.
- Claude Code (desktop app, Code tab): implements, debugs, runs all checks, runs an independent read-only review in a fresh session/subagent, and pushes the branch ONLY when the reviewer says exactly "Ready to commit", full pytest is green and the key-shape grep is clean. Never merges. Max 3 fix rounds then stops.
- The user: runs the live/privileged steps (Docker binfmt, live verify), opens/merges PRs after all three CI jobs (ubuntu, windows, macos) are green, tags and deletes the branch.
- Repo rule files: AGENTS.md (project rules) and CLAUDE.md (workflow, hard stops, steps) imported by Claude Code; .claude/settings.json deny rules (do not add more reader patterns; if one blocks a needed command, tell the user which command); .claude/agents/reviewer.md read-only reviewer.

## 3. Status
Completed and tagged on main: g0-final, p26-d2 .. p32-d8 complete, v0.1.0 (G1 passed 22 Dec 2026; evidence under docs/evidence/g1/), p33-d9-complete (search core), p34-g2-cases-complete (two native arm64 Python repair cases, 16 golden cases), p35-d10-complete (search nodes/results/patch/merge), p36-d11-complete (dependency graph), p37-d12 (failure evidence + graph-linked repair targets) merged 23 Dec 2026 (tags p36-d11-complete and p37-d12-complete checked on 23 Dec 2026: both exist).
Latest full suite: about 2000+ passed, 5 skipped (Day 12 round: 2027 passed). Checkers: check_golden_cases (16 cases), check_g0_signoff (34 evidence paths; S7 "partly" is a known open item), check_g1_signoff.

Plan position: v0.2 (Days 9-18). Done: D9-10 logic/data structures, D11-12 graph/classifier. Remaining: D13-14 registry/candidates, D15 profile constraints, D16 score/queue, D17 search, D18 tests -> gate G2 (Day 18): at least 3 verified Python repairs (orjson ppc64le + psutil and ormsgpack arm64 are the three cases already verified), rejects known bad candidates, no AI calls, bounded termination, patch recorded.
After G2: v0.3 Days 19-26 AI gateway/agent (G3), v0.4 Days 27-31 hybrid (G4), v0.5 Days 32-43 six ecosystems (G5a D35, G5 D43), v0.6 Days 44-52 three CPUs/three OS (G6), v0.7 Days 53-58 API then website (G7 D54), v0.8 Days 59-65 evaluation, v1.0 Days 66-70.
Rough calendar if one plan day per calendar day: Day 13 ~ 27 Dec; G2 ~ 1 Jan; G4 ~ 14 Jan; G6 ~ 4 Feb; G7 ~ 6 Feb; v1.0 ~ 22 Feb.

## 4. What exists (v0.1 + v0.2 so far)
- Frozen v1 contracts (must not be edited; stop and report): contracts.py, interfaces.py, conformance.py, credential_patterns.py, docs/contracts/v1/*. Contract changes need a docs/decisions.md entry.
- CLI `reproproof`: detect, analyse, repair, doctor; options --project, --case, --target (not with --case), --image (digest-pinned), --profile, --install-policy wheel-only|allow-source, --step-timeout, --total-timeout, --allow, --strategy rule, --json, required --output-dir (must not exist, not inside project/benchmarks). Exit codes 0 success/compatible, 1 baseline failed or not repaired, 2 input error, 3 unavailable, 4 internal error, 130 cancelled. Outputs on verified repair: repaired-source.zip, dependency.diff, report.json, report.html, logs.txt, RUN.txt, SHA256SUMS.
- Repair path (Day 6-7): wheel-only default, one container per attempt, oracle validates (never selects), candidates max 3 nearest-first, wheel-first filter, timeouts clamped via remaining_seconds.
- Search modules: search_state (immutable edits, canonical keys, PEP 503 names, plain requirements.txt bridge), search_control (visited set, Budget/Meter latching clock guard, deterministic heapq queue, EmptyQueue), search_constraints (allowlist, only requirements.txt rows editable), search_trace (bounded, typed, redaction before truncation), search_structures (SearchNode with canonical id and ordered edit path, Termination statuses verified/exhausted/cancelled/timeout/resource_limit/no_repair/partial/unsupported/infrastructure_unavailable, SearchResult, Candidate provenance rule|ai, merge_candidates first-seen), search_patch (record_patch: deterministic unified diff, LF and consistent CRLF preserved, lone CR and mixed refused), dependency_graph (graph from manifest rows + injected metadata, unknown dependencies distinct from leaf, attribution with `complete` flag, constraints, satisfies), failure_targets (extract offending package names/specifiers from classified failures with exact/inferred/unknown precision; build-tooling sub-reasons; recognised system tooling gives not_editable; repair_targets links evidence to editable rows with statuses targets_found/not_editable/unknown_package/no_package_in_evidence/incomplete_metadata).
- Not built yet in v0.2: registry retrieval and candidate generation (D13-14, needs recorded package-index data, no network in tests), profile constraints (D15), scoring and queue use (D16), the search loop and execution wiring (D17), tests/G2 evidence (D18).
- Golden cases (16): cargo/go/maven/conan arm64 native; npm and Python ppc64le emulated; py-psutil-arm64-repair and py-ormsgpack-arm64-repair native arm64. Case layout benchmarks/cases/<id>/{case.json, oracle.py, project/}; known-fix and negative patches live OUTSIDE the repo in reproproof-golden (never read by agents). scripts/verify_case.py does live verification (user runs it).
- Pins: Python ppc64le image python@sha256:916d9f5fca009a95d591ee72fb758d75758923ae9fac57df3899b08eec73cfb4; Python arm64 python@sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35 (3.12.16).

## 5. Rules and constraints (keep verbatim)
- Never paste or read API keys; keys live only in local gitignored .env; agents must not read .env; before Day 19 move keys outside the repo.
- The golden-fixes folder reproproof-golden is outside the repo; no agent reads it; only the user runs verify_case.py.
- Tests use no network (pytest-socket) and no real Docker (injected fakes). Docker runs only with safety limits (--rm, --memory 2g, --cpus 2, --pids-limit 256, --cap-drop=ALL, no-new-privileges, no --privileged, timeouts). The privileged binfmt setup (docker run --privileged --rm tonistiigi/binfmt --install all) is run manually by the user after any Docker/WSL restart. Agents never pull images.
- Zero-cost rule: no billing beyond free-plan credits, no paid fallback.
- No oracle leakage: no package or case names from benchmarks/cases in src/ or rule text (benchmarks/ and docs/ may name packages; verbatim classifier logs named real-*.log may contain recorded names).
- Commit by named paths only (git status --short first); never git add . / -A; never bare git clean; fixtures/toolchains/cpp/requirements-tools.txt may show line-ending changes -> git restore, never commit. Key-shape grep must print nothing new: git grep -n -E "AIza[0-9A-Za-z_-]{30,}|gsk_[0-9A-Za-z]{20,}|sk-or-[0-9A-Za-z_-]{20,}|ghp_[0-9A-Za-z]{20,}".
- Wait for ALL three CI jobs green before merging; do not use Copilot "Watch and fix". A tag and a branch must not share a name (push tags as refs/tags/<tag>, delete branches as refs/heads/<branch>). Never commit tokens, tunnel hostnames, account IDs, emails or IPs in docs/evidence. Re-run full pytest after generating evidence files.
- Heavy shell tests (Conan/Go/Maven) can time out under load: laptop on AC power and idle; rerun alone then rerun the full suite. pytest --basetemp E:\pytest-tmp (wiped each run); keep logs outside the repo (E:\rp-logs).
- PowerShell 5.1: use cmd /c for native stderr capture; here-string closing '@ must be at column 1.

## 6. How each task was run (keep doing this)
1. Planner writes a task spec: branch name, scope, hard boundaries (what NOT to build), required tests (including N deliberate mutations that must be caught), verification commands, "do not commit".
2. Implementer builds, runs ruff, `python -m mypy src tests scripts fixtures` (from the `.venv`), check_golden_cases, check_g0_signoff, check_g1_signoff --allow-missing, focused tests (plain and FORCE_COLOR=1), full pytest, git diff --check, git ls-files --eol, key-shape grep, and mutations.
3. Independent read-only review in a fresh session: MUST FIX / SHOULD FIX / NOTES, each with file, line and concrete failing input; says exactly "Ready to commit" if clean. Reviewer reads diffs of modified existing files first, probes hostile inputs, re-runs mutations, checks checkers were not loosened.
4. Planner triages: accept real defects (wrong behaviour, weak tests, loosened checks, leaks); decline style and uncovered-shape chasing; write ONE fix prompt; narrow re-verify. Cap at 3 rounds.
5. Push only when clean; user opens the PR, waits for 3 green CI jobs, merges, tags (e.g. p38-d13-complete), deletes branch.
Lessons that recurred: reviews found real bugs the writer missed (CR line-ending handling, unknown metadata treated as leaf, data-file over-match, synthetic fixtures not matching real pip output). Prefer real recorded logs over synthetic; mark synthetic fixtures as such.

## 7. Cleanup list (small later branch)
1. "pinned image does not resolve" wording for a label/CPU mismatch in scripts/check_golden_cases.py is misleading.
2. src/reproproof/search_constraints.py:69 uses plain `manifest.path in allowed_edits`; a bare str would substring-match (graph and patch modules already refuse a bare str).
3. Add a test for the backslash normalisation in failure_targets._is_system_diagnostic (mutation survived).
4. Other open items: S7 matched native/emulated pair; Windows/macOS evidence for G6; AWS/EC2 hosting decision at Day 44+; Dependabot upload-artifact bump (wait for 3 green CI jobs); ruff format flags job_output.py:106 (CI runs only ruff check); redaction known gaps (absolute paths, api_key=, xtoken=, NUL-interleaved tokens); packaging>=26.4 floor not a measured minimum.

## 8. Day 13 starting point (for the planner)
Plan text: "D13-14 registry/candidates". Needed: registry retrieval (PyPI index data as recorded fixtures; no network in tests), candidate generation for an editable requirements.txt row given repair_targets output (which version to try: nearest-first, wheel-first for the target tags, constraints from the dependency graph, install policy), bounded and deterministic, results as Day 9/10 Candidate/edit types with source_rule ids, trace entries through the Day 9 trace API. Index scan notes: psutil 5.9.4-5.9.8 no cp312 aarch64 wheel (fix 6.0.0); ormsgpack 1.3.0-1.4.1 (fix 1.4.2); orjson ppc64le case; real index client is injected (tests use recorded data). Registry data for Day 13 should be researched from current PyPI JSON/simple API documentation before the spec is written (the plan recommends current sources, not memory). Day 15 profile constraints, Day 16 scoring (provisional weights: edits, normalised version deviation, risk, execution cost), Day 17 search loop (bounded best-first, stop on verified/exhausted/cancelled/timeout/resource limit), Day 18 tests and G2 evidence follow.

## 9. Diary (project diary format in the Project PDF)
Format: Date, Tasks, Forenoon/Afternoon points, Status (Completed/Pending). Points are kept generalized, not technical-specific; two points per day. Entries given for 21-23 Dec; 19-20 Dec not written.
