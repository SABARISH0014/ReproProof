# ReproProof - current state

Loaded in every session, so keep it at about 8 KB. If it disagrees with the code or git tags, they win; fix this file. Finished work and notes about each
module are in [HISTORY.md](HISTORY.md), decisions in `docs/decisions.md`, and the full plan in [PLAN.md](PLAN.md).

## 1. Project

- "A Middleware for Cross-Architecture Interoperability for Software Implementation", MCA major project. "ReproProof" is only the working name.
- Python 3.12 middleware and CLI. It finds dependency problems for a target OS, CPU and runtime, repairs supported manifests and validates the result.
  Three searches: rules (RADRS-R), AI (RADRS-A) and hybrid (RADRS-H).
- Repo: https://github.com/SABARISH0014/ReproProof, local `E:\ReproProof`. Windows ARM64, Docker Desktop, WSL2.

## 2. Status (30 December 2026)

- Latest version tag: v0.2.0. Gates G1, G2 and G3 passed. Days 0 to 28 are complete (tag `p61-d28-complete`).
- **Built:** `repair` with the strategies `rule`, `ai` and `hybrid`, three AI providers with switching, hiding rules, key guard, report version 2, CI in parts.
- **Last full suite:** 8255 passed, 10 skipped (p62). `check_g0_signoff` shows S7 as "partly", a known open item.
- **Gates ahead:** G4 Day 31, G5a Day 35, G5 Day 43, G6 Day 52, G7 Day 54, evaluation Days 59-65, v1.0 Day 70.

## 3. Next task

**Day 29. The plan is approved:** `E:\rp-logs\day29-plan.md`, and the last section of decisions.md. One session for each step, in this order:
1. `p64-measure-9-to-18`: the measuring script can measure the versions 9 to 18. Then the user measures. This session does not touch the searches.
2. `p65-d29-shared-list`: one list of at most 18 versions for all three searches, and the newest AI answer first.
3. `p66-d29-fixed-versions`: upper limits and saved index data. It needs the user's measuring.

No session that built or measured the harder cases may work on the searches, and none that works on the searches may see the results of 9 to 18.

- The cases are in `benchmarks/harder-cases/`; `freeze.json` holds their hashes. **Never change a case because of a search result.** Rule and conditions: `docs/reports/harder-cases-proposal.md`
  and decisions.md ("Harder Python cases").
- One step may take 120 seconds for the new cases, 60 for the existing ones. pip 25.0.1 in our image has no `--uploaded-prior-to` (new in 26.0), so Day 29 uses upper limits.
- **Never open `E:\rp-backup\harder-cases-2026-12-29` in a session that works on the searches.** It holds the fixes, groups and measured results.
  Nothing from it may reach the repo, a prompt or an AI request.

## 4. Open tasks with deadlines

**For every comparison:** read `comparison` first. A hybrid or AI job can be `verified` and still be "unavailable", and then it is no repair in the comparison. Accept only report version 2.
Single-pass repairs stay in the total as "not repaired by search", for `rule` and `hybrid` alike.

**Day 29:** the shared list and `PIP_CONSTRAINT` as decided on 30 December (decisions.md). The same allowed changes, runs, second checks and 600 seconds for all three searches.
The user also repeats the five G2 cases and makes one live AI run with ormsgpack.
Waiting for a provider counts and is also reported separately.

**Before Day 31**
- Save the daily AI request counts between runs (OpenRouter 50 a day, Groq 100).
- Fixed model for all AI and hybrid runs: Gemini `gemini-3.5-flash-lite`, no switching. Check its free limits again on Day 31, and show the user the budget table
  (decisions.md, Day 29) with new numbers before the protocol is frozen.
- After the searches are final: the new file with the cases that only a version of 9 to 18 repairs. They count as repairable; also report the rate without them.
- Comparison script and written protocol, frozen before the first run (Day 30, decisions.md). Every "unavailable" job is repeated in the same way, with or without a repair.
  Its first run stays in the raw results, and the number of such jobs is reported for each strategy.

**Day 31:** 13 cases: the 10 harder ones, psutil and ormsgpack (easy, separate), and `py-orjson-ppc64le-compatible` as control.
Say that groups A and B mostly show tries and time. Report repairs within 1, 2, 4 and 8 tries, total tries and time, each group (A, B, C) separately, and how many group B cases share a similar cause (number in the private folder).
Report jobs with `comparison` "unavailable", "stopped" and "interrupted", and never count "excluded" ones. Fallback repairs do not count as rule search.

**Before Day 58:** choose separate held-out cases. After the pilot the 10 harder cases no longer count as unseen.

**Day 44 and G6:** decide about hosting (AWS/EC2); Windows and macOS evidence.

**Before Day 53 (API)**
- Shared hiding rule leaves `b@host` of `https://user:a@b@host` in our logs and reports. It also decides which projects are refused, so take care.
- Reports leave out invisible characters (`job_output.clean_text`).
- A locked file during cleanup can show a path that holds a key instead of the refusal.
- One 402 stops all providers until the program ends: a server needs a safe way to clear it. After an own key, a second job in the same run also stops.

**Before any parallel AI jobs:** check for a payment demand again directly before the first byte (gap A, decisions.md, Day 22). Until then, one job at a time.

**At every gate, next G4 on Day 31:** review the known limits (AGENTS.md). Each one is fixed, accepted with a reason, or given a deadline.

**Without a deadline**
- Dependency conflicts as facts, only with a real recorded conflict log (decisions.md, Day 25). Until then no name that is only in the log is sent or checked.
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
- During an AI search, the output of every install is searched for own keys, but not the output of a build, an import, a test or the oracle.
- Our own logs, reports and accepted projects can hold `api_key=...` and other forms that only `ai_hiding.py` knows (the user's decision).

## 7. Handover

Replace this at the end of each task: what was done, what is open, what the next session must know.

- **p63-d29-decisions** (documents only): the rules for Day 29, the measuring of 9 to 18 and the cases of Day 31 are fixed. Nothing is coded yet.
- **p62-process-update**: `scripts/run_tests.py` runs the full suite in parallel parts, `scripts/run_deliberate_bugs.py` tries a list of deliberate bugs in copies (HISTORY.md, section 11).
  Four new rules are in AGENTS.md. Day 29 already follows them. Older handovers are in HISTORY.md, sections 13 and 14.
- From Day 28: read old and new reports with `read_report` (`job_report_v1.py`), and never compare their `verified` values.
- Before the comparison the user repeats the measuring of the harder cases. The 3 tries of the rules must never be changed because of those cases.
