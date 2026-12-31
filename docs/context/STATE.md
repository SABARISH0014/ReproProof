# ReproProof - current state

Loaded in every session, so keep it at about 8 KB. If it disagrees with the code or git tags, they win; fix this file. Finished work and notes about each
module are in [HISTORY.md](HISTORY.md), decisions in `docs/decisions.md`, and the full plan in [PLAN.md](PLAN.md).

## 1. Project

- "A Middleware for Cross-Architecture Interoperability for Software Implementation", MCA major project. "ReproProof" is only the working name.
- Python 3.12 middleware and CLI. It finds dependency problems for a target OS, CPU and runtime, repairs supported manifests and validates the result.
  Three searches: rules (RADRS-R), AI (RADRS-A) and hybrid (RADRS-H).
- Repo: https://github.com/SABARISH0014/ReproProof, local `E:\ReproProof`. Windows ARM64, Docker Desktop, WSL2.

## 2. Status (31 December 2026)

- Latest version tag: v0.2.0. Gates G1, G2 and G3 passed. Days 0 to 29 are complete (tag `p66-d29-complete`, set by the user after the merge).
- **Built:** `repair` with the strategies `rule`, `ai` and `hybrid`, three AI providers with switching, hiding rules, key guard, report version 2, CI in parts.
- **Last full suite:** 8742 passed, 10 skipped (p67). `check_g0_signoff` shows S7 as "partly", a known open item.
- **Gates ahead:** G4 Day 31, G5a Day 35, G5 Day 43, G6 Day 52, G7 Day 54, evaluation Days 59-65, v1.0 Day 70.

## 3. Next task

**`p68-d30-comparison`:** the comparison script, the checks and the draft of the protocol, in a new session and with a coding plan first. The plan is `E:\rp-logs\day30-plan.md` (sections 4 to 12 and 17), the rules are in decisions.md, "Day 30, part 1". Starting prompt: `E:\rp-logs\prompt-p68-comparison.md`.
`p67-d30-connection` is part 1 (planned tag `p67-d30-complete`).

No session that built or measured the harder cases may work on the searches, and none that works on the searches may see the results of 9 to 18.

- The cases are in `benchmarks/harder-cases/`; `freeze.json` holds their hashes. **Never change a case because of a search result.** Rule and conditions: `docs/reports/harder-cases-proposal.md`
  and decisions.md ("Harder Python cases").
- One step may take 120 seconds for the new cases, 60 for the existing ones.
- **Never open `E:\rp-backup\harder-cases-2026-12-29` or the folders made by `make_fixed_versions.py` in a session that works on the searches.** They hold fixes, groups, measured results and versions.
  Nothing from them may reach the repo, a prompt or an AI request.

## 4. Open tasks with deadlines

**For every comparison** (decisions.md, "Day 30, part 1", replaces older rules): read `comparison` first, because it decides about the repeat. A verified repair counts and is marked, also after an outage in the last allowed run or a wrong, refused
or cut-off answer of the model, but never after a payment demand, a wrong model or an own key. Accept only report version 2.
Single-pass repairs stay in the total as "not repaired by search", for `rule` and `hybrid` alike.

**Before Day 31**
- Before the comparison the user repeats the measuring of the harder cases.
- Before the protocol is frozen, the user reads the free limits again and sees the budget table (decisions.md, Day 29) with new numbers.
- After the searches are final: the new file with the cases that only a version of 9 to 18 repairs. They count as repairable; also report the rate without them.
- The script and the protocol (`p68`), frozen before the first run. The rules for repeats, the request counter and what is reported are in decisions.md, "Day 30, part 1", and in "For the Day 30 protocol" of "Day 29, part 2".

**Day 31:** 13 cases: the 10 harder ones, psutil and ormsgpack (easy, separate), and `py-orjson-ppc64le-compatible` as control.
Say that groups A and B mostly show tries and time. Report repairs within 1, 2, 4 and 8 tries, total tries and time, each group (A, B, C) separately, and how many group B cases share a similar cause (number in the private folder).
Report the runs under the rule for pip conflicts (`limit_conflicts`) for each strategy. Claim nothing about repairs that depend on conflicts between project lines.
Report jobs with `comparison` "unavailable", "stopped" and "interrupted", and never count "excluded" ones. Fallback repairs do not count as rule search.

**After the evaluation:** publish the limits files with their random lines.

**Before Day 58:** choose separate held-out cases. After the pilot the 10 harder cases no longer count as unseen.

**Day 44 and G6:** decide about hosting (AWS/EC2); Windows and macOS evidence.

**Before Day 52 (engine freeze):** repairs that need two packages have fewer tries since p65. Fix this or decide again (decisions.md, "Day 29, part 1").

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
- Later, as an experiment of its own with its own cases: the AI may change packages that the failure does not name.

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

The full lists are in `docs/decisions.md` (each day) and `docs/ai-provider-contract.md`. A short list is in HISTORY.md, section 16.

## 7. Handover

Replace this at the end of each task: what was done, what is open, what the next session must know.

- **p67-d30-connection** (decisions.md, "Day 30, part 1"): IPv4 when IPv6 hangs, one new prompt sentence, a reply cut off by the connection is an outage, and the hybrid search with a fixed model goes on with the rules after a wrong answer.
- The live runs passed: the five G2 cases as in the saved evidence, and one AI run on ormsgpack (verified, 1 request).
- **The searches, the prompt and the limits are now final.** Change them only for a blocking error, and then repeat all live runs.
- For `p68`: send AI requests through `JobService.send`, read `ai.ending_reason` with `wrong_answer`, and report the seconds of `ipv4_fallbacks` for each strategy.
- `benchmarks/fixed-versions.json` holds only hashes. A new `build` of the limits makes new random lines, so its hash file must be copied and the full suite run again.
- Full suite in parts: `scripts/run_tests.py`. Deliberate bugs: `scripts/run_deliberate_bugs.py`. Older handovers are in HISTORY.md, sections 13 to 20.
- From Day 28: read old and new reports with `read_report` (`job_report_v1.py`), and never compare their `verified` values.
- The 3 tries of the rules must never be changed because of the harder cases.
