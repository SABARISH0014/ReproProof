# ReproProof - current state

Loaded in every session, so keep it at about 8 KB. If it disagrees with the code or git tags, they win; fix this file. Finished work and notes about each
module are in [HISTORY.md](HISTORY.md), decisions in `docs/decisions.md`, and the full plan in [PLAN.md](PLAN.md).

## 1. Project

- "A Middleware for Cross-Architecture Interoperability for Software Implementation", MCA major project. "ReproProof" is only the working name.
- Python 3.12 middleware and CLI. It finds dependency problems for a target OS, CPU and runtime, repairs supported manifests and validates the result.
  Three searches: rules (RADRS-R), AI (RADRS-A) and hybrid (RADRS-H).
- Repo: https://github.com/SABARISH0014/ReproProof, local `E:\ReproProof`. Windows ARM64, Docker Desktop, WSL2.

## 2. Status (30 December 2026)

- Latest version tag: v0.2.0. Gates G1, G2 and G3 passed. Days 0 to 26 are complete (tag `p58-d26-complete`).
- **Built:** the rule search in the `repair` command, three AI providers with switching, hiding rules, key guard, AI tools and AI agent.
- **Day 27:** the hybrid search is merged (tag `p59-d27-complete`). It is not connected to a command.
- **CI in parts:** `p60-ci-split` splits pytest into 8 parts, and `ci-result` checks them (tag `p60-ci-split-complete` after the merge).
- **Last full suite:** 8100 passed, 10 skipped (p60). `check_g0_signoff` shows S7 as "partly", a known open item.
- **Gates ahead:** G4 Day 31, G5a Day 35, G5 Day 43, G6 Day 52, G7 Day 54, evaluation Days 59-65, v1.0 Day 70.

## 3. Next task

**After `p60-ci-split` is merged: the plan for Day 28, in a new session.** The user approves it before any code. It covers `repair --strategy hybrid` and report version 2 with a correct `verified` and
the origins (`HybridStrategy.record`). The overview of Days 27 to 31 is in decisions.md. No session that built or measured the harder cases may work on the searches.

- The cases are in `benchmarks/harder-cases/`; `freeze.json` holds their hashes. **Never change a case because of a search result.** Rule and conditions: `docs/reports/harder-cases-proposal.md`
  and decisions.md ("Harder Python cases").
- One step may take 120 seconds for the new cases, 60 for the existing ones. pip 25.0.1 in our image has no `--uploaded-prior-to` (new in 26.0), so Day 29 uses upper limits.
- **Never open `E:\rp-backup\harder-cases-2026-12-29` in a session that works on the searches.** It holds the fixes, groups and measured results.
  Nothing from it may reach the repo, a prompt or an AI request.

## 4. Open tasks with deadlines

**Left from Day 25**
- The live run passed on 29 December 2026 (decisions.md, Day 25). Own projects are allowed after the notice is accepted.
- Later task: dependency conflicts as facts. Only with a real recorded conflict log (decisions.md, Day 25). Until then no name that is only in the log is sent or checked.

**Day 28:** if no AI provider is available, normal use goes on with the rules, and research runs record "unavailable". A payment demand or a wrong model stops the job. Limited repairs get `verified: false`
(report version 2). Until then, never count repairs by `verified`. Read `comparison` first: a hybrid or AI job can be `verified` and still be "unavailable". Such a job is no repair in the comparison.

**Day 29** (decided on 30 December, decisions.md)
- One shared list for all three searches: only packages that the failure names, and the 8 nearest installable versions of each. The AI search uses its own order. If the list is too long, take the
  nearest version of each package in turn.
- Dependencies get upper limits (`PIP_CONSTRAINT`), one list for each case, without the package tested there. The user makes the lists with a script.
- The same allowed changes, runs, second checks and 600 seconds. Waiting for a provider counts and is also reported separately.

**Before Day 31**
- Save the daily AI request counts between runs (OpenRouter 50 a day, Groq 100).
- Fixed model for all AI and hybrid runs: Gemini `gemini-3.5-flash-lite`, no switching. Check its free limits again on Day 31.
- Comparison script and written protocol, frozen before the first run (Day 30, decisions.md). Every "unavailable" job is repeated in the same way, with or without a repair.
  Its first run stays in the raw results, and the number of such jobs is reported for each strategy.

**Day 31:** report repairs within 1, 2, 4 and 8 tries, total tries and time, each group (A, B, C) separately, and how many group B cases share a similar cause (number in the private folder).
Report jobs with `comparison` "unavailable", "stopped" and "interrupted", and never count "excluded" ones. Fallback repairs do not count as rule search.

**Before Day 58:** choose separate held-out cases. After the pilot the 10 harder cases no longer count as unseen.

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
  `run_g2_acceptance.py`, `run_g3_live.py`, `verify_case.py`).
- **Real AI calls** by our scripts get only made-up text or our approved test cases. The user may use own projects with `--strategy ai`. If a live record shows `above_estimate` true, tell the user.
- **`OwnKeyFound` stops the whole job:** no retry, no switch. Record only the fixed place, never a part of the key or its line.
- **Never print, log or save a tool result or a `Request`.** Tests read the real contents, such as `str(asdict(request))`, not the printed form.
- **Zero cost:** nothing beyond free plans, no paid fallback. No local AI models.
- **Containers** always run with `--rm`, 2 GB, 2 CPUs, 256 processes, no capabilities, `no-new-privileges` and a time limit.
- **Evidence** never holds tokens, tunnel names, account IDs, email or IP addresses.
- **Merge** only after `ci-result` and all other CI jobs are green. Do not use Copilot "Watch and fix".
- **Tests here:** `E:\pytest-tmp` cannot be opened. Use another `--basetemp`, such as `E:\pytest-tmp-d25`, and `-p no:cacheprovider`. Symlink tests are skipped
  here and run in CI. Prefer real recorded logs; mark made-up ones.

## 6. Known limits

The full lists are in `docs/decisions.md` (each day) and `docs/ai-provider-contract.md`.

- The search tries only two candidates with several packages. Conflicts such as "X depends on Y" mostly end as `unsupported`.
- An index that answers pip with HTTP 503 leaves no trace in pip's output.
- The AI gets no log text. Without a named package it is not asked, and facts can miss details of a conflict.
- During an AI search, the output of every install is searched for own keys, but not the output of an import, a test or the oracle.
- Our own logs, reports and accepted projects can hold `api_key=...` and other forms that only `ai_hiding.py` knows (the user's decision).

## 7. Handover

Replace this at the end of each task: what was done, what is open, what the next session must know.

- **From p56** (merged as `8c63242`): before the comparison the user repeats the measuring of the harder cases, to see whether the package index changed. Docker once stopped removing
  containers (`CleanupFailed`); a restart helped.
- **p59-d27-hybrid**: the rules go first for 3 tries, then the AI, and its suggestions are tested before the remaining rule candidates. The 3 must never be changed because of the harder cases.
  Every candidate has its origins, its place and whether the AI was asked before. Module notes are in HISTORY.md, section 11. Merged as `616bd04`.
- **p60-ci-split**: before the merge the user adds `ci-result` to the ruleset of `main`, because the `checks (...)` jobs no longer run pytest. Open Dependabot PRs then need a rebase.
