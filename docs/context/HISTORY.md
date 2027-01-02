# ReproProof - finished history and module notes

This file is not loaded at the start of a session. `STATE.md` holds the current status, rules, open tasks and next task.

- **Part A** gets one short entry for each finished task, newest first. New notes about modules also go there.
- **Part B** is the complete `STATE.md` of 29 December 2026 (commit `9c36db5`), word for word. Nothing was left out. Its section 4 describes what
  each module does and what a caller must respect: read the entry of a module before you change it.
- **Part B is old.** Its rules, open tasks and next steps are not updated. If it disagrees with `STATE.md`, `AGENTS.md` or `CLAUDE.md`, those files count.

# Part A: finished tasks since 29 December 2026

- **p54-d24-ai-agent** (Day 24: facts and agent for the AI) merged 29 Dec 2026 as `9c36db5` (PR 73), tag `p54-d24-complete`. Day 24 is complete.
  Part B still says "not merged yet".

# Part B: STATE.md of 29 December 2026, word for word

# ReproProof - current state

Updated at the end of every task. If this file disagrees with the code or git tags, the code and tags win; fix this file.

## 1. Who and what
- Student: the student, MCA major project, the college. Guide: the guide. Timezone Asia/Calcutta.
- Final title (confirmed 15 Dec 2026): "A Middleware for Cross-Architecture Interoperability for Software Implementation". "ReproProof" is only the repo/working name.
- Repo: https://github.com/SABARISH0014/ReproProof (local E:\ReproProof). Python 3.12 middleware + CLI that detects dependency incompatibilities for a target OS/CPU/runtime, repairs supported manifests, validates the result. Three repair-search strategies: RADRS-R (rule), RADRS-A (agentic AI), RADRS-H (hybrid). Development order: CLI -> external HTTPS API (Day 53-54) -> website.
- Plan: Implementation Plan Revision 4 (70 days, modules M01-M21, gates G0-G7). Documentation/diary use the three-layer view (Layer 1 Input and analysis; Layer 2 Repair search; Layer 3 Repair, validation and execution), no module numbers. See the Project docs (plan docx, problem statement docx, naming decision md, diary format PDF).
- Machine: Windows ARM64 laptop, PowerShell 5.1, Docker Desktop, WSL2; editor was Antigravity; now Claude Code in the Claude desktop app.

## 2. Roles from now on
- Claude Code (desktop app, Code tab): plans each day and sends the user a short plain-language plan; writes no code until the user approves it. Then it implements, debugs, runs all checks, runs an independent read-only review in a fresh session/subagent, then stops with the changes uncommitted for the user's Codex check. It commits and pushes the branch ONLY when the reviewer says exactly "Ready to commit", full pytest is green, the key-shape grep is clean and the user says to commit. Never merges. Max 3 fix rounds then stops.
- ChatGPT: optional, for second opinions. It cannot see the repo or run anything.
- The user: approves each day's plan before coding; rechecks the uncommitted changes with Codex and says when to commit; runs the live/privileged steps (Docker binfmt, live verify), opens/merges PRs after all three CI jobs (ubuntu, windows, macos) are green, tags and deletes the branch.
- Repo rule files: AGENTS.md (project rules) and CLAUDE.md (workflow, hard stops, steps) imported by Claude Code; .claude/settings.json deny rules (do not add more reader patterns; if one blocks a needed command, tell the user which command); .claude/agents/reviewer.md read-only reviewer.

## 3. Status
Completed and tagged on main: g0-final, p26-d2 .. p32-d8 complete, v0.1.0 (G1 passed 22 Dec 2026; evidence under docs/evidence/g1/), p33-d9-complete (search core), p34-g2-cases-complete (two native arm64 Python repair cases, 16 golden cases), p35-d10-complete (search nodes/results/patch/merge), p36-d11-complete (dependency graph), p37-d12 (failure evidence + graph-linked repair targets) merged 23 Dec 2026 (tags p36-d11-complete and p37-d12-complete checked on 23 Dec 2026: both exist). p38-d13 (registry retrieval) merged 24 Dec 2026 as 1b6f93d, tag p38-d13-complete. p39-d14 (candidate generation) merged 24 Dec 2026 as dca72ac, tag p39-d14-complete (both tags checked on GitHub 25 Dec 2026). p40-d15 (profile constraints) merged 25 Dec 2026 as 9d73f6c, tag p40-d15-complete. p41-d16 (scoring and queue) merged 25 Dec 2026 as eabd83a, tag p41-d16-complete. p42-d16-fixes (fixes found by a Codex check) merged 25 Dec 2026 as aa6ac51, tag p42-d16-fixes-complete. p43-d17 (search loop) merged 25 Dec 2026 as 64e29c9, tag p43-d17-complete. p44-d18-switch (D18 part 1: search in the repair command, G2 tools, version 0.2.0) merged 25 Dec 2026 as 6229fff, tag p44-d18-switch-complete. p45-d18-g2 (D18 part 2: live G2 evidence) merged 25 Dec 2026 as cdae4a7, tags p45-d18-g2-complete and v0.2.0. Day 18 is complete and G2 passed. p46-d19-provider-contract (AI provider contract) merged 26 Dec 2026 as 11f8ee3, tag p46-d19-complete. Day 19 is complete. p47-d20-live-adapters (Day 20: exact key search, Gemini and Groq adapters) merged 26 Dec 2026 as 159ea47, tag p47-d20-complete. Day 20 is complete. p48-d21-openrouter-local (Day 21: OpenRouter; local models were dropped at the user's request, only the branch name still says local) merged 26 Dec 2026 as 44ca1be, tag p48-d21-complete, after the user's live run with all three providers. Day 21 is complete. p49-d22-failover (Day 22: waiting, one retry and switching) merged 27 Dec 2026 as be05fdf, tag p49-d22-complete. Day 22 is complete. p50-d23-ai-hiding (Day 23 part 1: hiding rules only for AI text) merged 27 Dec 2026 as a2ddf21, tag p50-d23-hiding-complete, after three Codex reviews. An exception for `Unexpected token:` was tried and removed, because it showed values (docs/decisions.md): do not build it again without a new idea. p52-d23-key-guard (API keys in project files are refused before a container starts) merged 27 Dec 2026 as e6c4f55, tag p52-d23-key-guard-complete, after two Codex reviews. p51-d23-ai-tools (Day 23 part 2: five tools for the AI) merged 28 Dec 2026 as 0c78150, tag p51-d23-complete. p53-d23-at-sign (passwords with `@` in web addresses, only for AI text) merged 29 Dec 2026 as 3ecbabe, tag p53-d23-at-sign-complete. Day 23 is complete. p54-d24-ai-agent (Day 24: facts and agent for the AI) is built and not merged yet. The live G2 run passed on 25 Dec 2026 on all five Python cases (evidence in docs/evidence/g2, summary in docs/gates/g2.md; 9.6 to 72.8 s per job, so the 600 s limit stays). The clean CLI install with one repair also passed. The two real failure logs are in tests/fixtures/classifier as real-wheel-only-3.log and real-wheel-only-4.log, with an offline test.
Latest full suite: 7612 passed, 10 skipped locally (Day 24, 29 Dec 2026, in seven parallel parts; five of the skips are the symlink tests). Checkers: check_golden_cases (16 cases), check_g0_signoff (34 evidence paths; S7 "partly" is a known open item), check_g1_signoff, check_g2_signoff (passes on the retained evidence).

Plan position: v0.2 (Days 9-18). Done: D9-10 logic/data structures, D11-12 graph/classifier, D13 registry retrieval, D14 candidate generation, D15 profile constraints, D16 score/queue, D17 search loop. D18 tests and gate G2 (passed): at least 3 verified Python repairs (orjson ppc64le + psutil and ormsgpack arm64 are the three cases already verified), rejects known bad candidates, no AI calls, bounded termination, patch recorded.
After G2: v0.3 Days 19-26 AI gateway/agent (G3), v0.4 Days 27-31 hybrid (G4), v0.5 Days 32-43 six ecosystems (G5a D35, G5 D43), v0.6 Days 44-52 three CPUs/three OS (G6), v0.7 Days 53-58 API then website (G7 D54), v0.8 Days 59-65 evaluation, v1.0 Days 66-70.
Rough calendar if one plan day per calendar day: Day 13 ~ 27 Dec; G2 ~ 1 Jan; G4 ~ 14 Jan; G6 ~ 4 Feb; G7 ~ 6 Feb; v1.0 ~ 22 Feb.

## 4. What exists (v0.1 + v0.2 so far)
- Frozen v1 contracts (must not be edited; stop and report): contracts.py, interfaces.py, conformance.py, credential_patterns.py, docs/contracts/v1/*. Contract changes need a docs/decisions.md entry.
- CLI `reproproof`: detect, analyse, repair, doctor; options --project, --case, --target (not with --case), --image (digest-pinned), --profile, --install-policy wheel-only|allow-source, --step-timeout, --total-timeout, --allow, --strategy rule, --json, required --output-dir (must not exist, not inside project/benchmarks). Exit codes 0 success/compatible, 1 baseline failed or not repaired, 2 input error, 3 unavailable, 4 internal error, 130 cancelled. Outputs on verified repair: repaired-source.zip, dependency.diff, report.json, report.html, logs.txt, RUN.txt, SHA256SUMS.
- Repair path (Day 6-7): wheel-only default, one container per attempt, oracle validates (never selects), candidates max 3 nearest-first, wheel-first filter, timeouts clamped via remaining_seconds.
- Search modules: search_state (immutable edits, canonical keys, PEP 503 names, plain requirements.txt bridge), search_control (visited set, Budget/Meter latching clock guard, deterministic heapq queue, EmptyQueue), search_constraints (allowlist, only requirements.txt rows editable), search_trace (bounded, typed, redaction before truncation), search_structures (SearchNode with canonical id and ordered edit path, Termination statuses verified/exhausted/cancelled/timeout/resource_limit/no_repair/partial/unsupported/infrastructure_unavailable, SearchResult, Candidate provenance rule|ai, merge_candidates first-seen), search_patch (record_patch: deterministic unified diff, LF and consistent CRLF preserved, lone CR and mixed refused), dependency_graph (graph from manifest rows + injected metadata, unknown dependencies distinct from leaf, attribution with `complete` flag, constraints, satisfies), failure_targets (extract offending package names/specifiers from classified failures with exact/inferred/unknown precision; build-tooling sub-reasons; recognised system tooling gives not_editable; repair_targets links evidence to editable rows with statuses targets_found/not_editable/unknown_package/no_package_in_evidence/incomplete_metadata).
- Package index (python_index.py): PyPIClient reads PyPI's Simple API (JSON v1); parse_simple_index(data, package=...) reads live and recorded responses with the same rules and returns sorted, immutable Release/Distribution tuples. Malformed or contradictory responses raise IndexErrorResponse; single odd files are skipped. Limits: 16 MiB, 15 s, no redirects or proxies. A basic index client and the pin selector (python_candidates.py: select_versions, propose_candidates, max 3) have existed since v0.1; Day 13 replaced the client's data source and left the selector unchanged.
- Search candidates (search_candidates.py): generate_candidates(targets, graph, index, target, category=..., timeout=...) turns repair_targets output into a CandidateBatch of single-pin edits, nearest first for each package with packages alternating. Known requirements of other packages filter releases before the selector picks at most 3; only plain == pins are edited; at most 8 packages (a caller can lower this, not raise it) and one shared time limit. Index failures raise IndexErrorResponse, an expired time limit raises BudgetExceeded. CandidateBatch.unknown lists what was not checked. Not wired into the CLI yet.
- Profile constraints (search_profile.py, D15): target_facts(profile, target) refuses a profile (ProfileRefused) unless it matches the target and has exactly one container probe record holding the observed system, CPU and Python version, and returns the probed marker values. apply_facts(graph, facts) drops requirements whose markers are false on the target and packages needed only through them; undecided ones are kept and counted. evaluate_marker returns True, False or None (unknown) and never uses host values: do not use packaging's Marker.evaluate() for a target. generate_candidates applies both itself. CandidateBatch.unknown can now also hold target_only_packages (always), target_profile, target_files and markers.
- repair_targets exception (D14): with incomplete dependency metadata, rows are returned only when the evidence is exact and fully_named (every naming line read from the log was understood), every named package is an editable line, and any requested version equals its pin. Conflicts whose details say "X depends on Y" are refused, which covers most real pip conflicts. RepairTargets.complete stays False.
- Scoring and queue (search_score.py, D16): score_edits gives an exact Fraction cost from edits, install, distance and risk with provisional Weights; Score.record() is the JSON-ready form and includes the weights. CandidateQueue.add(batch) goes through for_execution(), merges duplicates while keeping all origins, and raises CapacityExceeded without changing anything when full; pop() returns a QueuedCandidate, cheapest first; ordered() and first_positions() show the order. Candidate.wheels holds a WheelStatus (wheel/source/unknown) for each edit. PriorityQueue.rescore() is new. Not wired into the CLI yet.
- Search loop (search_loop.py, D17): search_repair(manifest, baseline, run=..., propose=..., limits=...) is shared by the rule, AI and hybrid strategies; a strategy is only a Proposer. SearchLimits: 24 candidates for the whole search (first batch at most 18), 8 normal runs, 2 extra runs only for two or more edited packages, 2 second checks with their own budget, 3 packages edited together, 600 seconds including the baseline. Verified needs two clean runs and a supplied oracle; without one the ending is limited_validation. An oracle rejection ends the search. SearchOutcome.record() is the JSON-ready result. The repair command uses it since D18. Failure evidence comes from the full captured log (256 KiB cap), not from the 300-character excerpt.
- Repair command (D18): JobService passes DEFAULT_LIMITS. Repairs without a supplied oracle are published with repair_validation "limited"; they still say verified: true because report format v1 requires it, so never count repairs by `verified`. report.json has four optional fields: repair_method (search|single-pass), repair_validation (full|limited), search, fallback.
- Fallback (search_fallback.py, D18): find_fallback(project, manifest, log, outcome) returns why the older single-pass method may run, or None. Five cases: extras, marker, comment, byte order mark, and an unrelated line the search cannot read. Never after a candidate, for a cut log, a conflict, credential-like text, or a package that is named again in an unreadable line or an included file. requirements_files.py finds -r/-c includes (moved from jobs.py). Fallback repairs do not count for G2 or as rule search results on Day 31.
- infrastructure_exit in repair.py is the one rule for exit codes that say nothing about the project (Docker 125-127, signals, crashes, none); the command and the G2 checker share it.
- G2 tools (D18): scripts/run_g2_acceptance.py (live, user only) writes docs/evidence/g2; scripts/check_g2_signoff.py checks it offline and prints the checklist. Both reuse the G1 scripts through optional arguments.
- AI provider contract (ai_provider.py, D19): complete(provider, request, usage) is the only way to call a model. It checks the free-model list, hides credentials, reserves tokens, sends one request, counts usage and checks the reply. Adapters implement Provider.send and return a RawReply; they must pass check_provider in tests/provider_kit.py. AiUsage counts one job (8 requests, 30,000 tokens, 10 tool calls). ApiKey and Opaque never print their value. RequestRecord.possible_keys says where something was hidden or refused as a possible credential, never what. Retry and switching are in ai_failover.py (D22). Not wired into the CLI. docs/ai-provider-contract.md lists what does not fit.
- AI adapters (D20): ai_settings.py is the one place for hosts, models, key names and free limits (with the date). ai_keys.load_keys(path, providers) reads the key file that the user names and returns a KeyRing (in ai_provider.py), which finds the user's own keys in any text. ai_http.py sends one HTTPS request (no redirect, proxy or retry) and has HttpProvider, the base of ai_gemini.GeminiProvider and ai_groq.GroqProvider. An own key in a request raises OwnKeyFound and nothing is sent; in a reply it gives own_key and the reply is dropped. A request above the provider's tokens per minute raises LimitReached (MINUTE_TOKENS). New adapters should inherit from HttpProvider: without LiveProvider the key search is skipped, and without HttpProvider._post the last check before sending (Request.guard). tests/ai_wire.py holds fake services in both wire formats.
- OpenRouter (D21): ai_openrouter.OpenRouterProvider uses one fixed free model through NVIDIA only, price zero, plugins off; a reply that reports a cost gives payment_required. A reply or error that names another company gives model_mismatch. The most serious failure in a reply wins (LASTING). ProviderError.reply carries reported tokens from an adapter to complete(), whose own errors never hold a reply. JSON inside texts is read up to fixed limits (MAX_TEXT_ROUNDS and others). tests/test_ai_reply_rules.py holds the rules for all three adapters. The last three Codex fixes were not reviewed by Codex, and a fourth, about conflicting token numbers, was undone and is a known limit in the contract document. The OpenRouter key is optional: needed only when OpenRouter is used, always loaded and searched for if present. read_key_file refuses misspelled key names and returns the numbers of other unread lines.
- Waiting and switching (D22): ai_failover.AiJob.ask(request) goes through complete() and returns a Reply or a final Ending. Order Gemini, Groq, OpenRouter; one retry for each provider and question if the budget leaves a request for the next provider; never back to an earlier provider. Mode.FIXED takes one provider and never switches. One Breaker per run of the program is shared by all jobs. record()["comparison"] says how Day 31 must treat a job. tokens_needed() in ai_provider.py says what a request would reserve. Request.guard is called by HttpProvider directly before sending; it limits the timeout or raises HeldBack (not sent, not counted). Late replies and replies above the token budget are not used. A status 402 counts as soon as it arrives, and then no job of the run sends another request to any provider (Breaker.payment). A refusal by the caller's guard gives held_back_by_caller. ai_http.head_lines lists every line before the body that is searched for own keys. Codex did not review the last four fixes (docs/decisions.md, Day 22). Not wired into the CLI, and without the fallback to the rule-based search.
- Hiding for AI text (ai_hiding.py, D23): ALL_RULES, credential_spans, stepwise_spans (what the shared rules hide one after another), merge_spans, hide_spans, finds_more and has_marker add rules on top of the shared ones, only for ai_provider.py. Do not use them for projects, logs or reports. A tool call with a credential or with the marker [redacted] refuses the reply (HiddenMark, PossibleKey); arguments are never altered. ProviderError.refusal holds a Refusal, one of three fixed sentences; AiJob sets Request.refusal for the one retry, and prepare() adds the sentence after hiding. New rules must stay fast: the hostile-text test in tests/test_ai_hiding.py runs every rule by itself. AI_URL_CREDENTIALS hides up to the last `@` before the host. A new key format goes into KEY_FORMATS only if key_guard.py shall refuse projects with it, otherwise into AI_KEY_FORMATS, as OPENAI_KEY. The remaining gaps are in docs/ai-provider-contract.md.
- Tools for the AI (ai_tools.py, D23): AiTools(log, targets, graph, index, target, own_keys=..., profile=..., timeout=...) belongs to one failed install. run(message) answers every call of a checked message and returns ToolResults; batch is the CandidateBatch of the suggested fixes (source "ai"), checked with the selector of generate_candidates. Every result goes through the hiding rules. Keeping keys out of the containers (key_guard.py) is the main protection; the searches of the log are a second one. The constructor first searches the original log for the user's own keys and raises OwnKeyFound with the place `log`; it needs a KeyRing and does not keep it. A KeyRing refuses a key that could be a package version (digits, or digits with `post`). Color codes written as text are left out in three more searches (WRITTEN_CODE, ANY_WRITTEN_CODE, WRITTEN_LINK), which can only hide more; keep all three. Hiding stops after 10 s of processor time (MAX_HIDING, hiding_error HidingTooSlow): the AI then works without the log, and a slow computer can refuse a very large ordinary log. _search must give the same result as _hide. hide_log searches the whole log (at most MAX_LOG, 524,289 bytes) with and without its color codes, removes the codes and hides everything found, and only then cuts the log and drops two lines at the cut; shorten comes last: keep this order. hiding_error is the type of an error while hiding. ToolResult prints only its length. BudgetExceeded means that the time is over; index_failed says that the index gave no answer. The AI may change every plain pin that is allowed, the rule-based search only those that the failure names (kept by the user's decision, see section 8).
- AI agent (ai_agent.py and ai_facts.py, D24): AiAgent(job, index, target, read_log=..., own_keys=..., profile=...) is a ContextProposer for search_repair, which gives it a FailureContext (targets, graph, log evidence, edited packages, time left). failure_facts builds the only text about the failure that is sent; no log text, and read_failure is not offered. search_repair calls check_log for every failed install, and read_log must know the output behind each LogEvidence, also of tested candidates. StrategyStopped(status, reason) says that a strategy could not propose anything; waiting candidates are still tested. record() has no text; `order` is the AI's own order and is not used by the search. OwnKeyFound goes through search_repair, so the caller must end the job. AiTools has the options offered and only_shown. Not wired into the CLI. Day 25: --strategy ai, key file, privacy notice, learning from failed attempts, read_log must return the outputs from before the cut in _InstallLog (repair.py), and the AiJob must get the time that the search has left (otherwise `comparison` can say "stopped" for a search that only ran out of time). CandidateBatch.index_failed says that the index gave no answer about another package.
- scripts/run_ai_failover_live.py --key-file <path> (user only): two rounds with simulated failures, at most four real requests, record in docs/evidence/ai-live.
- scripts/run_ai_live.py --key-file <path> (user only) sends at most two made-up requests to each provider and writes a record without texts to docs/evidence/ai-live.
- Not built yet in v0.2: unrepairable cases for Rust, C++, Go and Maven, and a Python case that needs two packages changed.
- API keys in projects (key_guard.py, D23): refuse_api_keys(copy, own_keys, checkpoint) searches every file of a project copy before the first container; JobService and repair_project both call it (repair_project searches only the names if `searched` holds the same tree hash and the same KeyRing), write_source_zip uses holds_key at the end, and refuse_keys_in_validation covers a supplied oracle. Messages with names go through without_key or copy_safely, reports through hide_keys (after cleaning). repair_project itself returns its logs unchanged, so a new caller must use hide_keys. KeyInProject becomes JobInputError (exit code 2, no output). The names of packed files are added to the reason of the report. A new format in ai_hiding.KEY_FORMATS needs its start in STARTS and a sample in tests/test_key_guard.py. Day 25 must pass own_keys to JobService and project to load_keys. .git is never copied. Passwords, Bearer values and private keys are still refused only at the end.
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
- Heavy shell tests (Conan/Go/Maven) can time out under load: laptop on AC power and idle; rerun alone then rerun the full suite. pytest --basetemp E:\pytest-tmp (wiped each run); keep logs outside the repo (E:\rp-logs). E:\pytest-tmp and .pytest_cache belong to the Windows account from before the reinstall and cannot be opened; until the user removes them, use another --basetemp such as E:\pytest-tmp-d15 and -p no:cacheprovider. Three symlink tests are skipped locally because this account may not create links; they run in CI.
- PowerShell 5.1: use cmd /c for native stderr capture; here-string closing '@ must be at column 1.

## 6. How each task was run (keep doing this)
1. Claude Code writes the day's plan and the user approves it before coding: branch name, scope, hard boundaries (what NOT to build), required tests (including N deliberate mutations that must be caught), verification commands, "do not commit".
2. Implementer builds, runs ruff, `python -m mypy src tests scripts fixtures` (from the `.venv`), check_golden_cases, check_g0_signoff, check_g1_signoff --allow-missing, focused tests (plain and FORCE_COLOR=1), full pytest, git diff --check, git ls-files --eol, key-shape grep, and mutations.
3. Independent read-only review in a fresh session: MUST FIX / SHOULD FIX / NOTES, each with file, line and concrete failing input; says exactly "Ready to commit" if clean. Reviewer reads diffs of modified existing files first, probes hostile inputs, re-runs mutations, checks checkers were not loosened.
4. Triage: accept real defects (wrong behaviour, weak tests, loosened checks, leaks); decline style and uncovered-shape chasing; write ONE fix prompt; narrow re-verify. Cap at 3 rounds.
5. Stop uncommitted for the user's Codex check; fix real findings and rerun the checks; commit, push and open the PR only when the user says to commit. The user waits for 3 green CI jobs, merges, tags (e.g. p38-d13-complete), deletes branch.
Lessons that recurred: reviews found real bugs the writer missed (CR line-ending handling, unknown metadata treated as leaf, data-file over-match, synthetic fixtures not matching real pip output). Prefer real recorded logs over synthetic; mark synthetic fixtures as such.

## 7. Cleanup list (small later branch)
1. "pinned image does not resolve" wording for a label/CPU mismatch in scripts/check_golden_cases.py is misleading.
2. src/reproproof/search_constraints.py:69 uses plain `manifest.path in allowed_edits`; a bare str would substring-match (graph and patch modules already refuse a bare str).
3. Add a test for the backslash normalisation in failure_targets._is_system_diagnostic (mutation survived).
4. Other open items: S7 matched native/emulated pair; Windows/macOS evidence for G6; AWS/EC2 hosting decision at Day 44+; Dependabot upload-artifact bump (wait for 3 green CI jobs); ruff format flags job_output.py:106 (CI runs only ruff check); redaction known gaps (absolute paths, api_key=, xtoken=, NUL-interleaved tokens); packaging>=26.4 floor not a measured minimum.
5. scripts/find_wheel_gaps.py (and its test in tests/test_golden_cases.py) still reads the old PyPI JSON address, whose `releases` key is deprecated.
6. Before Day 31: correct `verified` for repairs with limited validation (needs a new report format version).
7. Before Day 31: save daily AI request counts between runs of the program (OpenRouter 50 a day, Groq 100).
8. Let the search skip unrelated lines it cannot read, and files that mix LF and CRLF, so that the fallback can go.
9. A diff with a byte order mark is refused by the report, so such a repair is never published.
10. Before the API work (Day 53): reports leave out invisible characters (job_output.clean_text), such as a no-break space in a comment, although the repaired file is correct. G1 and G2 refuse such repairs.
11. Before any parallel AI jobs, also for the API (Day 53) or the comparison runs: check for a payment demand again after connecting, directly before the first byte (gap A in docs/decisions.md, Day 22). Until then, run AI jobs one at a time.
12. Day 53: one 402 stops every provider until the program ends. A server runs for a long time, so it needs a safe way for the user to clear this stop after checking the accounts.
13. Known gap, left by the user's decision (27 Dec 2026): our own logs, reports and accepted projects can hold `api_key=...` and the other forms that only ai_hiding.py knows.
14. Before the API work (Day 53): the shared rule leaves `b@host` of `https://user:a@b@host` in our own logs and reports (approved by the user, 28 Dec 2026). ai_hiding.AI_URL_CREDENTIALS closes this gap only for AI text. Take care: the shared rule also decides which projects are refused.
15. Day 53: if a file name holds a key, the project is refused, and another program locks the copied file during cleanup, the system's own error with the path replaces the refusal in JobService. The CLI prints only `Internal error.` Before the API logs exceptions, hide this one too.
16. sanitized_log cuts a log to about 300 characters before hide_keys sees it. A known key that is cut there can leave a part of itself in the report, never the whole key. Hiding before cutting would close this.
17. Before the Day 31 comparison (the user, 28 Dec 2026): the rule, AI and hybrid search must choose from the same versions, with the same allowed changes and limits. This replaces the wider choice of the AI for the comparison. Bring a proposal with the Day 24 plan.

## 8. Next steps for the AI providers
Day 20: the user's two live runs of 26 Dec 2026 passed with both providers (results in docs/ai-provider-contract.md, records in docs/evidence/ai-live). The first used older code; the second used the final product code. Both providers answered with the requested model name and gave call IDs; Groq's daily limit for this account is 100 requests. Not proven: that call IDs never repeat.
The keys are outside the repo; agents never open them. scripts/probe_ai.py and probe_throughput.py still look for .env in the repo, so they find no keys; run_ai_live.py replaces them for Gemini and Groq.
Day 21: OpenRouter is built, and the live run of 26 Dec 2026 passed with all three providers on the final code. Our token estimate was too low for OpenRouter's first request (238 for 306 real tokens), so Day 22 adds 200 tokens or 10%. No local models: only the three free online models. If no provider is available, automatic mode uses the rule-based search, and AI-only or hybrid research runs record "unavailable" (build this on its planned day). Day 22: built (see section 4), and the live run of 26 Dec 2026 (UTC) passed: two rounds, four real requests, no input above its estimate. If a later live run shows above_estimate true, tell the user. Before Day 31, a separate task: save the daily request counts between runs, because OpenRouter allows 50 a day and Groq 100. Day 31 must report the jobs with comparison "unavailable", "stopped" and "interrupted", and never count "excluded" ones. Day 31: recheck both providers' free limits; Groq looks too small to be the fixed model for 144 jobs.
Before any user project goes to an AI provider: tell users that Google may use free-tier prompts and replies to improve its products and that people may read them, and that NVIDIA (the OpenRouter model) logs use, uses it to improve its products and asks for no confidential or personal data. Let them decide.
Rule, also after Day 23: send only made-up text or our own approved test cases to a real AI provider, until the user decides otherwise.
Day 23 part 2, the user's conditions: "read the failure" removes color codes, then hides secrets, then shortens, with a test for a secret exactly at the cut. All tool results, also error messages and package index data, go through the hiding rules. A suggested fix that was altered or holds the marker is refused a second time in the tool. No real AI calls.

Decided by the user on 27 Dec 2026: the AI keeps its wider choice (every allowed pin and every version that passes the checks; no code change). Day 24: save for each suggestion whether the failure named the package, and whether the rule-based search could have tried that version. Day 31: give both searches the same number of tries, and report separately the fixes that only the wider choice made possible.

Decided for Day 31 (the user, 29 Dec 2026), to build on Day 29: all three searches use one shared list, only packages named by the failure and the 8 nearest installable versions of each, with the same runs, second checks and 600 seconds. Waiting for an AI provider counts and is also reported separately. Still open, to decide by Day 29: whether the AI's own order counts in the search.
Harder cases (the user, 29 Dec 2026), a separate task to finish before Day 29: first write the selection rule (real failures; how many cases where the nearest version works, where it fails, and where no repair exists), freeze the cases before any strategy runs on them, never drop one because of its result, label made-up cases, and keep the known fix away from all searches. Bring the rule and a list of candidates for approval before Day 27.
Day 25: the proposal for dependency conflicts as facts is in docs/decisions.md (Day 24); the user must approve it first.

From 28 Dec 2026 a full and a lighter process apply (AGENTS.md, "Full and lighter process"). Where section 6 or CLAUDE.md differs, AGENTS.md counts.

Conditions of the user that stay after Day 24 (27 and 28 Dec 2026):
- OwnKeyFound from AiTools stops the whole job: no retry, no switch. Record only the fixed place `log`, never a part of the key or its line.
- Never print, log or save a tool result or a Request. ToolResult, Request, UserMessage, AssistantMessage, TextPart and ToolCall print only their size.
- Tests must read the real contents of a request, such as `str(asdict(request))`, not its printed form. Otherwise a test for a missing secret always passes once the printed form hides the text (28 Dec 2026).

### Notes from Day 18
On branch p45-d18-g2, after part 1 is merged: add the two real failure logs (outside the repo, recorded by the user) as real-*.log fixtures and to the offline check; run the full suite; the user runs scripts/run_g2_acceptance.py live on the five Python cases; check the evidence; write docs/gates/g2.md with the checklist, run times and the CI run that shows the CLI checks green on three systems; count the benchmark cases against the target of about 8 (16 now: Python 5, Node 3, Rust 2, C++ 2, Go 2, Maven 2); clean CLI install with one repair smoke test; tell the user what does not fit in Day 18. Tag v0.2.0 only after G2 passes. Record run times before proposing any change to the 600 seconds.
Known limits of the search: only two multi-package candidates are tried after the normal runs; conflicts of the form "X depends on Y" mostly end unsupported because no dependency metadata is downloaded; an index that answers pip with HTTP 503 leaves no trace in pip's output. build_graph does not resolve packages: it only expands versions and metadata given by the caller. Keep the order of CandidateBatch.candidates: merge_candidates sorts by state key and loses it, and drops origins. Tests replay index data through parse_simple_index; tests/fixtures/index/ holds a documentation excerpt, not a live capture. An advertised release can have no files; it is not installable. Index scan notes: psutil 5.9.4-5.9.8 no cp312 aarch64 wheel (fix 6.0.0); ormsgpack 1.3.0-1.4.1 (fix 1.4.2); orjson ppc64le case; the index client is injected (tests use recorded data).

## 9. Diary (project diary format in the Project PDF)
Format: Date, Tasks, Forenoon/Afternoon points, Status (Completed/Pending). Points are kept generalized, not technical-specific; two points per day. Entries given for 21-23 Dec; 19-20 Dec not written.

## 10. Finished handovers moved from STATE.md

- **p55-context-cleanup** (29 Dec 2026, documents only): shortened STATE.md, moved the old text to this file, and added the review limits, the session and model rules and three decisions. No product code changed.
- Why the harder cases are needed: in all three repairable Python cases the nearest version is already right, so they cannot show an advantage of the AI.
- **p56-harder-cases** (29 Dec 2026): `verify_case.py` knows `benchmarks/harder-cases/` (own hash list, product container, results outside the repository, a wrong fix also for cases
  without a repair). `verify_harder_cases.py` verifies all of them, `measure_harder_cases.py` measured them. One independent review, one Codex review, all blocking findings fixed.

## 11. Module notes since Day 25

- **`ai_notice.py`** (Day 25): the text of the privacy notice. It names only providers with a loaded key. Change it whenever a provider gets something new.
- **`search_loop.py`:** `ask_again` asks a `ContextProposer` about the original failure after every failed run (since Day 29; before, when nothing waited). It does nothing for the rule search. `FailureContext` has `edits`, `failed` and `known`.
- **`ai_facts.py`:** `_failed_attempt` builds one failed attempt from checked values. The step `oracle` is never described.
- **`ai_agent.py`:** `chosen` says which provider and model suggested each change of a candidate.
- **`repair.py`:** `_FullLogs` keeps the output of failed installs from before the second cut, only to search it for own keys. `ai=` starts the AI search and switches the single-pass method off.
- **`jobs.py`:** `use_keys` takes the loaded keys. Tests give fake AI services with `start_ai=`.
- **`search_state.py`:** `AI_RULE` marks edits of the AI, and decides between the labels `rule` and `agentic`.
- **Tests:** `tests/test_ai_command.py` runs the whole command with fake services.
- **`scripts/run_g3_live.py`** (Day 26, user only): gate G3. `Board` stands between the product and the providers, answers two Gemini requests with a made-up 429, and notes what was real. `judge`
  reads only the saved record, so `tests/test_run_g3_live.py` can judge it again. A new option of `repair` must be added to the list in that test, on purpose.
- **`hybrid_search.py`** (Day 27): `hybrid_repair` runs `_HybridSearch`, a subclass of the shared loop, with a `HybridStrategy(rules, ai)`. It swaps `self.propose` between the rules and the `AiAgent`.
  `HybridStrategy.record()` has the origins, places and the first difference, also after `OwnKeyFound`. One strategy belongs to one search. `join_paths` keeps the label right if a state was found in two ways.
- **Hooks in `search_loop.py`** for it: `start`, `take`, `is_waiting`, `strategy_ended`, and `follow_up` returns a reason. In the other searches they do what the code did before.
- **`search_state.py`** (Day 27): `BOTH_RULE` marks an edit that both proposed. `SearchState.strategy` gives `rule`, `agentic` or `hybrid`.
- **`tests/test_hybrid_search.py`:** `offer` lets the rules offer less than the shared list (Day 29; the fixture `eight` is gone).
- CI in parts (scripts/ci_split.py, 30 Dec 2026): a pytest plugin (`-p scripts.ci_split`) that keeps the files of one part and writes a record, and a script that `ci-result` runs on all records. PARTS must match the matrix in ci.yml; a test compares them. SLOW only balances the parts.
- **Report versions** (Day 28): `job_output.py` writes version 2, `ReportBase` holds what both share, and `job_report_v1.py` reads version 1. A new field belongs only into `JobReportDraft`, with a new
  `v2.schema.json`. The schema of version 1 must never change, and a test holds its hash.
- **`repair.py`** (Day 28): `hybrid=True` with `ai=` starts the hybrid search. `oracle_passed_twice` decides `verified`, and `check_repair_contract` checks limited repairs as the contract checks verified ones.
- **`AiAgent.rules_may_repair`** (Day 28) says whether the single-pass method may follow a hybrid search. `HybridStrategy.chosen_from_ai` replaces `AiAgent.chosen` there.
- **`tests/test_hybrid_command.py`** (Day 28) runs the whole hybrid command with fake services.
- **`scripts/run_tests.py`** (p62): the full suite in 18 parts, 6 at a time. It is also the pytest plugin of each part. It uses the check of `ci_split.py`, but splits by test and not by file. A run fails if a part
  fails or crashes, a test did not run exactly once, or a file of the project changed.
- **`scripts/run_deliberate_bugs.py`** (p62): reads a JSON list outside the repository and tries each bug in its own copy. The named tests must first pass without a bug. Each bug is caught, missed or invalid. Broken code and tests that never end are invalid.
- **`measure_harder_cases.py`** (p64): `measure` is the first measuring with the private plan, `measure_later` the positions 9 to 18 of the frozen cases. Both use `measure_once` and `Session.version`, so
  the rules for one version are the same. `FrozenIndex` reads the saved index data and downloads only data of other packages, into the new folder. `Refused` means wrong folders or files, before any container.

## 12. Moved from STATE.md on Day 27

- **p57-d25-ai-command** (merged as `8bb922e`, tag `p57-d25-complete`): `repair --strategy ai --key-file` works, and one live run passed. The notice is asked before every run, only at a terminal. The AI learns
  from failed attempts, and no rule repair ever follows it. The report has `strategy` and `ai`.
- **p58-d26-g3** (merged as `3f2d61c`, tag `p58-d26-complete`): the AI goes on if one message repeats a known version and also asks something new. The G3 live run passed at the first attempt.
- Day 24: `p54-d24-ai-agent` was merged as `9c36db5`, tag `p54-d24-complete`.

## 13. Moved from STATE.md on Day 28

- **From p56** (merged as `8c63242`): before the comparison the user repeats the measuring of the harder cases, to see whether the package index changed. Docker once stopped removing
  containers (`CleanupFailed`); a restart helped.
- **p59-d27-hybrid**: the rules go first for 3 tries, then the AI, and its suggestions are tested before the remaining rule candidates. The 3 must never be changed because of the harder cases.
  Every candidate has its origins, its place and whether the AI was asked before. Module notes are in HISTORY.md, section 11. Merged as `616bd04`.
- **p60-ci-split**: before the merge the user adds `ci-result` to the ruleset of `main`, because the `checks (...)` jobs no longer run pytest. Open Dependabot PRs then need a rebase.
- Next task until Day 28: **After `p60-ci-split` is merged: the plan for Day 28, in a new session.** The user approves it before any code. It covers `repair --strategy hybrid` and report version 2 with a correct `verified` and
the origins (`HybridStrategy.record`). The overview of Days 27 to 31 is in decisions.md. No session that built or measured the harder cases may work on the searches.
- Open task until Day 28: **Day 28:** if no AI provider is available, normal use goes on with the rules, and research runs record "unavailable". A payment demand or a wrong model stops the job. Limited repairs get `verified: false`
(report version 2). Until then, never count repairs by `verified`. Read `comparison` first: a hybrid or AI job can be `verified` and still be "unavailable". Such a job is no repair in the comparison.
  *(Replaced on 31 December 2026: a verified repair can count and is marked. See decisions.md, "Day 30, part 1".)*

## 14. Moved from STATE.md after Day 28 (p62)

Word for word. The parts that still count are in STATE.md in a shorter form, or in decisions.md.

- Latest version tag: v0.2.0. Gates G1, G2 and G3 passed. Days 0 to 27 are complete (tag `p59-d27-complete`).

- **Built:** the rule search in the `repair` command, three AI providers with switching, hiding rules, key guard, AI tools and AI agent.
- **Day 28:** `repair --strategy hybrid` and report version 2, on branch `p61-d28-hybrid-command`. Tag after the merge: `p61-d28-complete`. Both live runs passed on 30 December 2026 (decisions.md, Day 28).
- **CI in parts:** `p60-ci-split` splits pytest into 8 parts, and `ci-result` checks them (tag `p60-ci-split-complete`).
- **Last full suite:** 8211 passed, 10 skipped (p61). `check_g0_signoff` shows S7 as "partly", a known open item.

**After Day 28 is merged: the plan for Day 29, in a new session.** The user approves it before any code. It covers one shared list for all three searches, the AI's own order, how the list is
cut, and fixed versions. The overview of Days 27 to 31 is in decisions.md. No session that built or measured the harder cases may work on the searches.

**Left from Day 25**
- The live run passed on 29 December 2026 (decisions.md, Day 25). Own projects are allowed after the notice is accepted.
- Later task: dependency conflicts as facts. Only with a real recorded conflict log (decisions.md, Day 25). Until then no name that is only in the log is sent or checked.

**Day 29** (decided on 30 December, decisions.md)
- One shared list for all three searches: only packages that the failure names, and the 8 nearest installable versions of each. The AI search uses its own order. If the list is too long, take the
  nearest version of each package in turn.
- Dependencies get upper limits (`PIP_CONSTRAINT`), one list for each case, without the package tested there. The user makes the lists with a script.
- The same allowed changes, runs, second checks and 600 seconds. Waiting for a provider counts and is also reported separately.

- **p61-d28-hybrid-command**: `repair --strategy hybrid` and report version 2. `verified` now needs a supplied oracle that passed twice. Read old and new reports with `read_report`
  (`job_report_v1.py`), and never compare their `verified` values. When the single-pass method may follow is a table in decisions.md, Day 28. Older handovers are in HISTORY.md, section 13.
- **The shared list** (Day 29): `shared_versions` in `search_candidates.py` is the only place that chooses versions, for the rules, the tools of the AI and the first message. `SHARED_PLACES` is 18.
  `MAX_CANDIDATES` (3) in `python_candidates.py` is only for the single-pass method.
- **`JobIndex`** (Day 29) in `python_index.py`: one answer for each package and job. `repair.py` makes one and gives it to the rules and the AI. `IndexErrorResponse.temporary` says whether a second request makes sense.
- **Order in `search_loop.py`** (Day 29): `suggested` holds the answer and the place of each AI candidate, and `take` uses it. `arrange` says who gets the last places. The hybrid search overrides both.
- **`Tool.per_reply`** (Day 29) in `ai_provider.py`: how many calls of a tool are used in one reply. `suggest_fix` has 2. `_read_message` leaves out the rest, after a search for credentials.
- **`tests/test_shared_list.py`** (Day 29): the same list for all searches, the order, the limits with waiting suggestions, the index and the token budget.

## 15. Moved from STATE.md after p64

Word for word.

- **p64-measure-9-to-18**: `measure_harder_cases.py` can measure the positions 9 to 18 into a new private folder (decisions.md, last section). No search code changed.
  Next: the user measures, and `p65-d29-shared-list` starts in a new session that never sees the results.
- **p63-d29-decisions** (documents only): the rules for Day 29, the measuring of 9 to 18 and the cases of Day 31 are fixed. Nothing is coded yet.
- **p62-process-update**: `scripts/run_tests.py` runs the full suite in parallel parts, `scripts/run_deliberate_bugs.py` tries a list of deliberate bugs in copies (HISTORY.md, section 11).
  Four new rules are in AGENTS.md. Day 29 already follows them. Older handovers are in HISTORY.md, sections 13 and 14.

## 16. Known limits, moved from STATE.md on Day 29

Word for word.

- The search tries only two candidates with several packages. Conflicts such as "X depends on Y" mostly end as `unsupported`.
- An index that answers pip with HTTP 503 leaves no trace in pip's output.
- The AI gets no log text. Without a named package it is not asked, and facts can miss details of a conflict.
- During an AI search, the output of every install is searched for own keys, but not the output of a build, an import, a test or the oracle.
- Our own logs, reports and accepted projects can hold `api_key=...` and other forms that only `ai_hiding.py` knows (the user's decision).

## 17. Moved from STATE.md after p65

Word for word.

- **p65-d29-shared-list**: one list of at most 18 versions for all three searches, only of packages that the failure names, also in the first message to the AI. The AI search asks after every failed try and tests the
  newest answer first. One index answer per package and job (decisions.md, "Day 29, part 1").
- **Live runs of p65 done:** no G2 case lost its repair, and the AI repaired ormsgpack with 1 request, but with a far version (1.13.1, the rules 1.4.2).
- One answer of the AI has at most 2 suggestions. More are ignored and counted (decisions.md).
- Full suite in parts: `scripts/run_tests.py`. Deliberate bugs: `scripts/run_deliberate_bugs.py`. Older handovers are in HISTORY.md, sections 13 to 15.
- From Day 28: read old and new reports with `read_report` (`job_report_v1.py`), and never compare their `verified` values.
- Before the comparison the user repeats the measuring of the harder cases. The 3 tries of the rules must never be changed because of those cases.
- (section 3) One step may take 120 seconds for the new cases, 60 for the existing ones. pip 25.0.1 in our image has no `--uploaded-prior-to` (new in 26.0), so Day 29 uses upper limits.
- (section 4, Day 29) `PIP_CONSTRAINT` as decided on 30 December (decisions.md). The same allowed changes, runs, second checks and 600 seconds for all three searches. Waiting for a provider counts and is also reported separately.

## 18. Module notes of p66

- **`fixed_versions.py`:** `load_fixed_versions` compares all hashes and returns `FixedVersions`. `SavedIndex` takes the place of the index client and notes packages without data. `limit_in_conflict` holds the rule for pip conflicts.
- **`execution.py`:** `project_container(limits=...)` writes the limits to a new temporary folder for each container and mounts the file read-only.
- **`repair.py`:** `repair_project(fixed=...)` replaces the index for all methods, and notes each run under the conflict rule.
- **`ai_failover.py`:** `_add_time` adds the measured time of pauses and requests. It never lets the clock of a cancelled job hide what the provider said.
- **`make_fixed_versions.py`:** private script with `easy`, `build` and `check`. Its output folders and `reasons.txt` are private too.

## 19. Module notes of p67

- **`connection.py`:** `open_tls` opens a checked connection, `Connection` is the class that `ai_http.py` and `python_index.py` use, and `Ipv4Fallbacks` holds the record of one job. It never holds an address.
- **`jobs.py`:** every `_Job` has its own `fallbacks`. `JobService.send` is the sender of the AI requests, so that they are noted. A caller with its own `start_ai` must use it too.
- **`ai_failover.py`:** `wrong_answer` reads the reason of an ending, only for a job with one fixed model. **`ai_agent.py`:** `only_waiting_suggestions` says whether the rules may not go on.
- **`ai_http.py`:** `_exchange` compares the announced length with the bytes received, only for status 200. `Answer.lost` says why a part is missing. Anyone who calls `https_post` directly must search such a part for own keys and then treat it as failed, as `HttpProvider._post` does.
- **`tests/test_connection.py`:** `Net` is a fake network below the real clients. Waiting only moves its clock.

## 20. Moved from STATE.md after p66

Word for word.

- **p66-d29-fixed-versions** (decisions.md, "Day 29, part 2"): `repair --case ... --fixed-versions <folder>` uses upper limits for pip and saved index data, the same for all three searches. Without the option nothing changes.
- The user made the limits and index data for all 13 cases ("all covered"). `benchmarks/fixed-versions.json` holds only hashes. A new `build` makes new random lines, so its hash file must be copied and the full suite run again.
- The live runs passed; the G2 cases are the same as the saved evidence. The first G2 run failed because IPv6 hung on the laptop: the index client does not change to IPv4. **Check the connection before every comparison run** (decisions.md).
- From section 4. **decisions.md, "Day 30, part 1", replaces parts of this,** such as the rule for "unavailable" jobs:

**For every comparison:** read `comparison` first. A hybrid or AI job can be `verified` and still be "unavailable", and then it is no repair in the comparison. Accept only report version 2.
Single-pass repairs stay in the total as "not repaired by search", for `rule` and `hybrid` alike.

**Day 30, for the protocol:** report version distance (places in the shared list; major, minor or patch) and the number of changed packages for all three searches. Repair rate stays the main measure.
Fixed versions (decisions.md, "Day 29, part 2"): the user's check "same" or "different" of the first failure with and without limits; "unavailable" because of missing index data is not repeated, stays in the total and is listed separately;
a way to start the harder cases; the same rule for all three searches for jobs with a try that was lost to an outage.
Decide about one sentence in the AI prompt, "a smaller change is better" (decisions.md, "Day 29, part 1").

- Save the daily AI request counts between runs (OpenRouter 50 a day, Groq 100).
- Fixed model for all AI and hybrid runs: Gemini `gemini-3.5-flash-lite`, no switching. Check its free limits again on Day 31, and show the user the budget table
  (decisions.md, Day 29) with new numbers before the protocol is frozen.

- Comparison script and written protocol, frozen before the first run (Day 30, decisions.md). Every "unavailable" job is repeated in the same way, with or without a repair.
  Its first run stays in the raw results, and the number of such jobs is reported for each strategy.

## 21. Module notes of p68

- **`scripts/comparison/`** has the parts of the comparison: `private.py` (settings, lock, new folders, saving), `counter.py` (requests of the last 24 hours), `cases.py` (the 13 cases after the comparison of all hashes, and their step limits), `check.py`, `first_error.py` and `model_test.py`.
- **`Checker`** has all checks. `all` is for a batch, `around_job` for the moment before and after a job. Give `around_job` all cases, because only the arm64 image asks the package index. Every part from outside can be replaced in tests.
- **`model_test.standing`** reads the saved tests and says which model comes next, whether it passed, when it may be repeated, and whether the user must decide first. A test without a result was stopped by a crash.
- **`RequestCounter.counting(send)`** wraps a sender. Use it around `JobService.send`. If `failed` is set, a request could not be saved and was not sent.
- **`scripts/name_repairable_cases.py`** writes the private D10 list and `measuring-compared.json` with "same" or "different" and the hashes of the summaries. `freeze` must need both, and compare the hashes, because an old list stays after a "different".
- **For a comparison job:** `JobService(more_cases=measuring.CASES)`, `AiJob(mode=Mode.FIXED, model=...)`, and `ComparisonCase.step_timeout`. Make a new service for each job, so that a rate limit in one job does not block the next.

## 22. Moved from STATE.md after p67

Word for word.

- **p67-d30-connection** (decisions.md, "Day 30, part 1"): IPv4 when IPv6 hangs, one new prompt sentence, a reply cut off by the connection is an outage, and the hybrid search with a fixed model goes on with the rules after a wrong answer.
- The live runs passed: the five G2 cases as in the saved evidence, and one AI run on ormsgpack (verified, 1 request).
- `benchmarks/fixed-versions.json` holds only hashes. A new `build` of the limits makes new random lines, so its hash file must be copied and the full suite run again.
- Full suite in parts: `scripts/run_tests.py`. Deliberate bugs: `scripts/run_deliberate_bugs.py`. Older handovers are in HISTORY.md, sections 13 to 20.
- (section 4) S7 native/emulated pair, Dependabot PRs, `ruff format` on `job_output.py`, `packaging>=26.4` is not a measured minimum.
- (section 4) Hiding gaps: absolute paths, `xtoken=`, tokens split by NUL. `probe_ai.py` and `probe_throughput.py` still look for `.env` in the repo.
- (section 4) Reports refuse a diff with a byte order mark. `sanitized_log` cuts before it hides, so a part of a known key can stay.
- (section 4) `check_golden_cases.py`: misleading "pinned image does not resolve" for a CPU mismatch. `find_wheel_gaps.py` still reads the old PyPI address.
- (section 4) `search_constraints.py:69` accepts a bare `str`. No test for backslashes in `failure_targets._is_system_diagnostic`.
- (section 4) Let the search skip unrelated lines it cannot read and files with mixed line endings, so that the fallback can go.

## 23. Module notes of p69

- **`scripts/comparison/verdict.py`:** `read_run` says what one saved run counts as: counted, outage, cancelled, daily limit empty, stop or final stop. The order of its checks is the order of importance. Change it only together with section 5 of the protocol.
- **`rounds.py`:** the 39 jobs and their order, the saved runs, and `State` (`new`, `to_repeat`, `final`, `last`). `ask_decisions` asks for missing reasons before a batch.
- **`batch.py`:** runs the jobs one at a time. First all new ones, then a new check, then the repeats. `trial=True` changes only the number of requests and the waiting for the next day.
- **`freeze.py`:** `current` returns everything that must stay equal, `verify` compares it, `make` writes a freeze. A new input of a job must be added to `current`. `Frozen.cases` describes the cases as they were at the freeze. Reports use only these, and only `run` uses the real files. A serious answer is in `serious.json`, the report and `end.json`; `rounds._saved_answers` reads each place on its own. An own key in an install output is read from the attempt (`verdict._held_own_key`), and `report.unnoticed_key` names the runs that need the user's check.
- **`report.py`:** `result_of` turns a finished job into one line, and the tables are made only from these lines. `events` counts what happened in all runs. `runs_part` shows saved facts for runs, whatever they count as, and says "unknown" if a run did not save them.
- **Tests:** `tests/comparison_world.py` has made-up cases, containers and AI answers for the real job service. A hook replaces the answer of any step.

## 24. Moved from STATE.md after p68

Word for word.

- **p68-d30-comparison** (decisions.md, "Day 30, part 2a"): `scripts/run_comparison.py` with `settings`, `check`, `first-error` and `model-test`, the request counter, and `scripts/name_repairable_cases.py`. No comparison ran, and nothing is frozen.
- **The searches, the prompt and the limits are final.** Change them only for a blocking error, and then repeat all live runs.
- For `p69`: the module notes are in HISTORY.md, section 21. Send AI requests through `JobService.send`, read `ai.ending_reason` with `wrong_answer`, and report the seconds of `ipv4_fallbacks` for each strategy.
- The user's settings and the count of requests are in `reproproof-comparison` in the home folder. Never open that folder.

## 25. Open points without a deadline, moved from STATE.md after p69

Word for word.

- Dependency conflicts as facts, only with a real recorded conflict log (decisions.md, Day 25). Until then no name that is only in the log is sent or checked.
- Unrepairable cases for Rust, C++, Go and Maven, and a Python case that needs two packages changed.
- Later, as an experiment of its own with its own cases: the AI may change packages that the failure does not name.

## 26. Notes of p70 (Day 31, gate G4)

- **The pilot is finished:** 39 final jobs, summary in `docs/reports/comparison-pilot.md`, protocol in `comparison-protocol.md`, hashes in `comparison-freeze.json`, tag `p70-d31-freeze`. G4 passed with six limits (decisions.md, "Day 31").
- **The protocol and the freeze file are evidence of the pilot. Do not change them.** The final evaluation gets a protocol and a freeze of its own.
- `report` can be run again and makes a new folder. After a change of code, Docker or Python it says that not all files are the frozen ones.
- The open report ends for a session at the heading "Runs with an outage, a stop or a pause". After that it names single cases. Its totals may not be compared with totals of all jobs, such as the number on the provider's page.
- **The commands of the comparison need the Python of `.venv`.** The normal Python of the laptop does not know `reproproof`.
- After the freeze file was committed, a test that had needed a change would have made the freeze unusable. So wait for CI on the freeze commit before the first job.
- The session of p70 knows one private number about the groups. It may not work on the searches.

## 27. Moved from STATE.md after p70

Word for word.

**`p70-d31-pilot` (Day 31, gate G4):** the freeze, the 39 jobs and the report, in a new session. Read the protocol first, then decisions.md, "Day 30, part 2b".
`p69-d30-run` is part 2b and is merged. `p69-d30-fixes` adds the last texts, tests and a table in the report. The tag `p69-d30-complete` comes after it.

**Before Day 31**
- **The user's steps before the freeze are done** (1 January 2027): `model-test` (Gemini 3.5 Flash Lite), the trial, the repeated measuring, `name_repairable_cases.py`, `first-error`, reading the protocol, and the free limits (no change). `freeze` checks the saved results again, but not the trial. If it stops, nothing is frozen and the user decides.

**Day 31:** 13 cases: the 10 harder ones, psutil and ormsgpack (easy, separate), and `py-orjson-ppc64le-compatible` as control.
Say that groups A and B mostly show tries and time. Report repairs within 1, 2, 4 and 8 tries, total tries and time. The tables for the groups A, B and C and the number of group B cases with a similar cause stay in the private file until the final evaluation (decisions.md, "Day 31").
Report the runs under the rule for pip conflicts (`limit_conflicts`) for each strategy. Claim nothing about repairs that depend on conflicts between project lines.
Report jobs with `comparison` "unavailable", "stopped" and "interrupted", and never count "excluded" ones. Fallback repairs do not count as rule search.

- **p69-d30-run** and **p69-d30-fixes** (decisions.md, "Day 30, part 2b"): `run`, `run --trial`, `freeze` and `report`, and the draft of the protocol in `docs/reports/comparison-protocol.md`. No comparison ran, and nothing is frozen.
- **The searches, the prompt and the limits are final.** Change them only for a blocking error, and then repeat all live runs. After the freeze, every change of `src/` or `scripts/` starts all 39 jobs again.
- **Day 31, in this order:** the open steps of the user (section 4), then `freeze`, the commit and tag of the freeze file, `run`, `report`. The module notes are in HISTORY.md, section 23.
- The settings, the count of requests and all rounds are in `reproproof-comparison` in the user's home folder. Never open that folder. The report is in the user's output folder; the session may see only what the user shows it.

## 28. Moved from STATE.md after p70, and the module note of p71

- **p70-d31-pilot** (decisions.md, "Day 31"; HISTORY.md, section 26): the protocol was frozen, all 39 jobs are final, and G4 passed with six limits. The summary is `docs/reports/comparison-pilot.md`.
- **`cli.py` (p71):** every command prints its JSON with `_print_json`, never with `typer.echo` directly. `tests/test_json_output.py` runs them with the encodings of Windows.

## 29. Moved from STATE.md after p71, and the module note of p72

- **p71-json-output** (decisions.md, "Check of Days 0 to 31"): `--json` prints only ASCII, so no output of Windows can stop it, and `detect --json` prints the host facts without a target. The check of Days 0 to 31 found nothing that blocks Day 32.
- **`benchmarks/cases/npm-swc-arm64-repair` (p72):** the oracle checks `package.json` and the lockfile before npm runs, then `npm ci` without scripts, then the output of `app.js`. Its tests use a made-up npm in `tests/test_npm_cases.py`. If a file of the case changes, its hashes in `case.json` change too, and the user must verify the case again.
- **mypy:** if it reports that `reproproof` has no attribute `cli`, its cache is old. Run it with a new `--cache-dir`.

## 30. Moved from STATE.md after p72, and the module note of p73

- **p72-d32-npm-case** (decisions.md, "Day 32, part 1"): new golden case `npm-swc-arm64-repair` with a lockfile, verified by the user. No product code changed. The Node arm64 image is now on the laptop.
- **`environment.py` (p73):** `_remove_container` is the only way to remove a container in `src/`, and `is_cleanup` recognises its command. `repair.py` and `jobs.py` use `is_cleanup`, so that neither the end of the job nor a cancelled job stops it. Anything that changes the command must change `CLEANUP_COMMAND`, not a copy of its words.
- **Tests (p73):** `tests/test_container_cleanup.py` has a fake Docker that answers like version 29 and knows which containers are left. `tests/conftest.py` records the pause between two tries instead of waiting.

## 31. Open tasks before Day 52, moved from STATE.md during p73

Word for word. They are still open.

- Shared hiding rule leaves `b@host` of `https://user:a@b@host` in our logs and reports. It also decides which projects are refused, so take care.
- Reports leave out invisible characters (`job_output.clean_text`).
- A locked file during cleanup can show a path that holds a key instead of the refusal.

## 32. Moved from STATE.md after p73, and the module notes of p74

- **p73-container-cleanup** (decisions.md, "Leftover containers"): containers are removed with `docker rm --force`, also after the end of the job and after an unclear start. A job can end up to 12 seconds late, or 27 if the probe hangs. New tag after the merge: `p73-cleanup-complete`.
- **`npm_lockfile.py`** checks the text of `package.json` and `package-lock.json`, and **`adapters/node.py`** plans the commands. Neither runs anything. The adapter writes edits with the code of the Python adapter.
- **`execution.py`:** `Runtime` holds what differs between Python and Node containers. The limits are the same for both and are not part of it. Without a `runtime`, every command is the recorded Python one.
- **`node_runtime.py`:** the settings of npm, the proof that npm ran (`PROVEN_STEP`) and the check of the installed packages (`INSTALL_CHECK`). Both programs run inside the container. Its project must not have run any code before the check.
- **`tests/test_npm_random_trees.py`:** random installs for `INSTALL_CHECK`, with its own copy of npm's placing rules. Run it after every change of the check, and never loosen it.
- **`npm_errors.py`:** what the codes of npm mean. A code of the network or of the container is an outage. The logs in `tests/fixtures/npm` are real.
- **`npm_run.py`:** one clean run (`run_npm_project`) with its result `NpmRun`. Part 3 uses it for the first run, each candidate and the confirming run.
- **Tests:** `LocalDocker` in `tests/test_npm_run.py` runs the real programs on this computer, with a made-up npm. It needs `sh` and `node`; without them these tests are skipped.
- **`scripts/run_npm_live.py`** tries everything with real containers, for arm64 or ppc64le. Only the user runs it for the record, one platform after the other.

## 33. Module notes of p75, and the handover of p74

- **p74-d32-npm-adapter** (decisions.md, "Day 32, part 2"; modules in section 32): adapter, probe, container and error rules for npm. Tag: `p74-npm-adapter-complete`. An npm oracle installs the packages itself and sees no build results. A missing optional package without a lockfile always ends as "unavailable"; the check was wrong five times, so never add other excuses.
- **`npm_repair.py`:** one npm job, `repair_npm_project`. It returns the same `RepairReport` as Python. `_Repair.status` decides what is an outage.
- **`npm_search.py`:** the search. It knows no containers: `attempt` makes the run. A `Strategy` only suggests versions; `VersionFilter` and the limits are the same for all.
- **`npm_candidate.py`:** changes one version in `package.json` as text, prepares the files for npm and checks the lockfile that comes back. Nothing here runs npm.
- **`npm_registry.py`:** the only network access for npm outside the containers. One fixed address, no redirects, no proxy, 16 MB. `JobRegistry` asks once more after a short outage and keeps the answers of one job.
- **`npm_versions.py`:** versions and ranges. `satisfies` answers None if a range is not clear, and then the version stays in. A test compares it with npm's own code.
- **`npm_errors.py`:** `Cause` and `OUTAGES` decide what may be repeated. Never move a cause to the outages without the user.
- **`system_sleep.py`:** how long the computer slept. Without it, a step that ran into its limit during sleep would count as a result.
- **`scripts/run_npm_repair_live.py`:** repairs cases with real containers and applies the counting rule. Only the user runs it.

## 34. Open tasks before Day 52, moved from STATE.md during p75

- Docker 29 reports a lost connection with a new text ("failed to connect to the docker API") and exit code 1, so an outage can count as "not repaired". The old pattern also misses a third text, "error during connect:". npm already knows all three. Fix it on its own branch with the full process, before the protocol of the final evaluation (decisions.md, "Leftover containers", older bug).
- npm (decisions.md, "Day 32, part 2", limits 1 to 3 and 14 to 17; the last four are gaps of the install check): packages with names such as `csrf-token` or `@octokit/auth-token` are refused; lockfile version 2, support it or decide against it; large projects and the time limit of a step.
- npm: if Docker hangs at the start of a project container, or the registry hangs until the time is over, this counts as used-up time (decisions.md, "Day 32, part 3", limits 20 and 22).
- The report must say that a cleanup was not confirmed, also if the job was cancelled, stopped for an own key, or ended late (limits 3 and 4 of p73, decisions.md, "Leftover containers").
- Repairs that need two packages have fewer tries since p65. Fix this or decide again (decisions.md, "Day 29, part 1").
- A project with `pytest.ini` but without pytest in `requirements.txt`, or without tests, always ends as "not repaired" (decisions.md, "Check of Days 0 to 31").
- Install the package again before the next freeze (`python scripts/bootstrap.py`): `freeze.py` reads the old number 0.1.0.
- The plan asks for the commands `run` and `compare`. Build them or decide against them.
- No version tag exists for v0.3 and v0.4, and the program still says 0.2.0. The user decides about version 0.4.0.
- Hiding gaps, limits of the search with odd files, old scripts, checkers and the S7 pair: HISTORY.md, sections 22 and 31.
- **Until the hiding gaps are fixed, raw logs and reports are not committed, shared or published.**
- One 402 stops all providers until the program ends: a server needs a safe way to clear it. After an own key, a second job in the same run also stops.
