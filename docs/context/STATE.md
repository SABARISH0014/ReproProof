# ReproProof - current state

Loaded in every session, so keep it at about 8 KB. If it disagrees with the code or git tags, they win; fix this file. Finished work and notes about each
module are in [HISTORY.md](HISTORY.md), decisions in `docs/decisions.md`, and the full plan in [PLAN.md](PLAN.md).

## 1. Project

- "A Middleware for Cross-Architecture Interoperability for Software Implementation", MCA major project. "ReproProof" is only the working name.
- Python 3.12 middleware and CLI. It finds dependency problems for a target OS, CPU and runtime, repairs supported manifests and validates the result.
  Three searches: rules (RADRS-R), AI (RADRS-A) and hybrid (RADRS-H).
- Repo: https://github.com/SABARISH0014/ReproProof, local `E:\ReproProof`. Windows ARM64, Docker Desktop, WSL2.

## 2. Status (29 December 2026)

- **Day 24 is complete.** `p54-d24-ai-agent` was merged as `9c36db5`, tag `p54-d24-complete`. Latest version tag: v0.2.0. G1 and G2 passed.
- **Built:** the rule search in the `repair` command, three AI providers with switching, hiding rules, key guard, AI tools and AI agent.
- **Not built:** the AI parts are not connected to the CLI.
- **Last full suite:** 7797 passed, 10 skipped (p56). `check_g0_signoff` shows S7 as "partly", a known open item.
- **Gates ahead:** G3 Day 26, G4 Day 31, G5a Day 35, G5 Day 43, G6 Day 52, G7 Day 54, evaluation Days 59-65, v1.0 Day 70.

## 3. Next task

**Commit and merge p56 (harder cases, frozen on 29 December 2026). Then write the Day 25 plan in a new session.**

- The cases are in `benchmarks/harder-cases/`; `freeze.json` holds their hashes. **Never change a case because of a search result.** Rule and conditions: `docs/reports/harder-cases-proposal.md`
  and decisions.md ("Harder Python cases").
- One step may take 120 seconds for the new cases, 60 for the existing ones. pip 25.0.1 in our image has no `--uploaded-prior-to` (new in 26.0): decide on Day 29.
- **Never open `E:\rp-backup\harder-cases-2026-12-29` in a session that works on the searches.** It holds the fixes, groups and measured results.
  Nothing from it may reach the repo, a prompt or an AI request.

## 4. Open tasks with deadlines

**Day 25**
- `--strategy ai`, loading the key file, learning from failed attempts, and the privacy notice. The user decides after reading it. It says:
  - Google may use free-tier prompts and replies to improve its products, and people may read them.
  - NVIDIA (the OpenRouter model) logs use, uses it to improve its products and asks for no confidential or personal data.
  - Names and pins of the project's packages are sent, and which names from the log are sent (decisions.md, 29 December 2026).
- Pass `own_keys` to `JobService` and `project` to `load_keys`. `read_log` must return the outputs from before the cut in `_InstallLog`.
  The `AiJob` gets only the time that the search has left. The caller ends the job on `OwnKeyFound`.
- Dependency conflicts as facts: the rule for package names is decided. The rest of the proposal (decisions.md, Day 24) needs the user's approval.

**Day 26:** gate G3, a live repair led by the AI, with switching after a simulated failure.

**Days 27-30 (hybrid):** if no AI provider is available, automatic mode uses the rule search. AI-only and hybrid research runs record "unavailable".

**Day 29** (its plan must show options, with an example, for cutting the list at the limit)
- One shared list for all three searches: only packages that the failure names, and the 8 nearest installable versions of each. The same allowed
  changes, runs, second checks and 600 seconds. Waiting for a provider counts and is also reported separately.
- Order: AI uses its own; hybrid uses the rules first, then the shared ranking.
- Fixing all versions for Day 31: one option is to save the 84 package files of the measuring run with their hashes, outside the repo. That takes about 487 MB (decisions.md).

**Before Day 31**
- Correct `verified` for repairs with limited validation (needs a new report format version). Until then, never count repairs by `verified`.
- Save the daily AI request counts between runs (OpenRouter 50 a day, Groq 100).
- Check the free limits again. Groq looks too small to be the fixed model for 144 jobs.

**Day 31:** report repairs within 1, 2, 4 and 8 tries, total tries and time, each group (A, B, C) separately, and how many group B cases share a similar cause (number in the private folder).
Report jobs with `comparison` "unavailable", "stopped" and "interrupted", and never count "excluded" ones. Fallback repairs do not count as rule search.

**Day 44 and G6:** decide about hosting (AWS/EC2); Windows and macOS evidence.

**Before Day 53 (API)**
- Shared hiding rule leaves `b@host` of `https://user:a@b@host` in our logs and reports. It also decides which projects are refused, so take care.
- Reports leave out invisible characters (`job_output.clean_text`).
- A locked file during cleanup can show a path that holds a key instead of the refusal.
- One 402 stops all providers until the program ends: a server needs a safe way to clear it. After an own key, a second job in the same run also stops.

**Before any parallel AI jobs:** check for a payment demand again directly before the first byte (gap A, decisions.md, Day 22). Until then, one job at a time.

**Without a deadline**
- `check_golden_cases.py`: misleading "pinned image does not resolve" for a CPU mismatch. `find_wheel_gaps.py` still reads the old PyPI address.
- `search_constraints.py:69` accepts a bare `str`. No test for backslashes in `failure_targets._is_system_diagnostic`.
- Let the search skip unrelated lines it cannot read and files with mixed line endings, so that the fallback can go.
- Reports refuse a diff with a byte order mark. `sanitized_log` cuts before it hides, so a part of a known key can stay.
- Hiding gaps: absolute paths, `xtoken=`, tokens split by NUL. `probe_ai.py` and `probe_throughput.py` still look for `.env` in the repo.
- S7 native/emulated pair, Dependabot PRs, `ruff format` on `job_output.py`, `packaging>=26.4` is not a measured minimum.
- Unrepairable cases for Rust, C++, Go and Maven, and a Python case that needs two packages changed.

## 5. Rules that are not in AGENTS.md or CLAUDE.md

- **Roles:** the user approves each plan before coding, runs Codex, live and privileged steps, says when to commit, merges and tags.
- **Keys** are outside the repo. Agents never open, print or ask for them. Only the user runs live scripts (`run_ai_live.py`, `run_ai_failover_live.py`,
  `run_g2_acceptance.py`, `verify_case.py`).
- **Real AI calls** get only made-up text or our approved test cases, until the user decides otherwise. If a live record shows `above_estimate` true, tell the user.
- **`OwnKeyFound` stops the whole job:** no retry, no switch. Record only the fixed place, never a part of the key or its line.
- **Never print, log or save a tool result or a `Request`.** Tests read the real contents, such as `str(asdict(request))`, not the printed form.
- **Zero cost:** nothing beyond free plans, no paid fallback. No local AI models.
- **Containers** always run with `--rm`, 2 GB, 2 CPUs, 256 processes, no capabilities, `no-new-privileges` and a time limit.
- **Evidence** never holds tokens, tunnel names, account IDs, email or IP addresses.
- **Merge** only after all three systems are green. Do not use Copilot "Watch and fix".
- **Tests here:** `E:\pytest-tmp` cannot be opened. Use another `--basetemp`, such as `E:\pytest-tmp-d25`, and `-p no:cacheprovider`. Symlink tests are skipped
  here and run in CI. Prefer real recorded logs; mark made-up ones.

## 6. Known limits

The full lists are in `docs/decisions.md` (each day) and `docs/ai-provider-contract.md`.

- The search tries only two candidates with several packages. Conflicts such as "X depends on Y" mostly end as `unsupported`.
- An index that answers pip with HTTP 503 leaves no trace in pip's output.
- The AI gets no log text. Without a named package it is not asked, and facts can miss details of a conflict.
- During a search, only logs of failed installs are searched for own keys, not the output of a failed import or test.
- Our own logs, reports and accepted projects can hold `api_key=...` and other forms that only `ai_hiding.py` knows (the user's decision).

## 7. Handover

Replace this at the end of each task: what was done, what is open, what the next session must know.

- **p56-harder-cases:** ten new Python cases are built, measured, verified by the user and frozen. No search was run on them. The private folder is blocked in `.claude/settings.json`.
  Before the comparison the user repeats the measuring, to see whether the package index changed. Docker once stopped removing containers (`CleanupFailed`); a restart helped.
- **Next session:** Day 25. Start with section 4 and write the plan first. It must not be the session that built or measured the harder cases.
