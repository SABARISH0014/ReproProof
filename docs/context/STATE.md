# ReproProof - current state

Loaded in every session, so keep it at about 8 KB. If it disagrees with the code or git tags, they win; fix this file. Finished work and notes about each
module are in [HISTORY.md](HISTORY.md), decisions in `docs/decisions.md`, and the full plan in [PLAN.md](PLAN.md).

## 1. Project

- "A Middleware for Cross-Architecture Interoperability for Software Implementation", MCA major project. "ReproProof" is only the working name.
- Python 3.12 middleware and CLI. It finds dependency problems for a target OS, CPU and runtime, repairs supported manifests and validates the result.
  Three searches: rules (RADRS-R), AI (RADRS-A) and hybrid (RADRS-H).
- Repo: https://github.com/SABARISH0014/ReproProof, local `E:\ReproProof`. Windows ARM64, Docker Desktop, WSL2.

## 2. Status (31 December 2026)

- Latest version tag: v0.2.0. Gates G1, G2 and G3 passed. Days 0 to 29 are complete, Day 30 parts 1 and 2a as well (tag `p68-d30-complete`).
- **Built:** `repair` with the strategies `rule`, `ai` and `hybrid`, three AI providers with switching, hiding rules, key guard, report version 2, CI in parts.
- **Last full suite:** 9558 passed, 10 skipped (p69). `check_g0_signoff` shows S7 as "partly", a known open item.
- **Gates ahead:** G4 Day 31, G5a Day 35, G5 Day 43, G6 Day 52, G7 Day 54, evaluation Days 59-65, v1.0 Day 70.

## 3. Next task

**`p70-d31-pilot` (Day 31, gate G4):** the freeze, the 39 jobs and the report, in a new session. Read the protocol first, then decisions.md, "Day 30, part 2b".
`p69-d30-run` is part 2b (planned tag `p69-d30-complete`).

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
- **The user's steps before the freeze** (protocol, section 9): the repeated measuring, `name_repairable_cases.py`, the free limits and `first-error`. Done on 1 January 2027: `model-test` passed (Gemini 3.5 Flash Lite), and the trial finished. `name_repairable_cases.py` and `first-error` must run with the code of `p69`. If one says "different" or "not ok", nothing is frozen and the user decides.
- The user reads the protocol and its budget table before the freeze.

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
- Smaller open points (hiding gaps, reports, old scripts, checkers) are in HISTORY.md, section 22.
- Dependency conflicts as facts, only with a real recorded conflict log (decisions.md, Day 25). Until then no name that is only in the log is sent or checked.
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

- **p69-d30-run** (decisions.md, "Day 30, part 2b"): `run`, `run --trial`, `freeze` and `report`, and the draft of the protocol in `docs/reports/comparison-protocol.md`. No comparison ran, and nothing is frozen.
- **The searches, the prompt and the limits are final.** Change them only for a blocking error, and then repeat all live runs. After the freeze, every change of `src/` or `scripts/` starts all 39 jobs again.
- **Day 31, in this order:** the open steps of the user (section 4), then `freeze`, the commit and tag of the freeze file, `run`, `report`. The module notes are in HISTORY.md, section 23.
- The settings, the count of requests and all rounds are in `reproproof-comparison` in the user's home folder. Never open that folder. The report is in the user's output folder; the session may see only what the user shows it.
- From Day 28: read old and new reports with `read_report` (`job_report_v1.py`), and never compare their `verified` values.
- The 3 tries of the rules must never be changed because of the harder cases.
- Older handovers are in HISTORY.md, sections 13 to 24.
