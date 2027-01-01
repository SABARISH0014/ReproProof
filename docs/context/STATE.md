# ReproProof - current state

Loaded in every session, so keep it at about 8 KB. If it disagrees with the code or git tags, they win; fix this file. Finished work and notes about each
module are in [HISTORY.md](HISTORY.md), decisions in `docs/decisions.md`, and the full plan in [PLAN.md](PLAN.md).

## 1. Project

- "A Middleware for Cross-Architecture Interoperability for Software Implementation", MCA major project. "ReproProof" is only the working name.
- Python 3.12 middleware and CLI. It finds dependency problems for a target OS, CPU and runtime, repairs supported manifests and validates the result.
  Three searches: rules (RADRS-R), AI (RADRS-A) and hybrid (RADRS-H).
- Repo: https://github.com/SABARISH0014/ReproProof, local `E:\ReproProof`. Windows ARM64, Docker Desktop, WSL2.

## 2. Status (1 January 2027)

- Latest version tag: v0.2.0. Gates G1, G2, G3 and G4 passed (G4 with limits). Days 0 to 31 are complete.
- **Built:** `repair` with the strategies `rule`, `ai` and `hybrid`, three AI providers with switching, hiding rules, key guard, report version 2, CI in parts.
- **Last full suite:** 9588 passed, 10 skipped (p70-d31-pilot). `check_g0_signoff` shows S7 as "partly", a known open item.
- **Gates ahead:** G5a Day 35, G5 Day 43, G6 Day 52, G7 Day 54, evaluation Days 59-65, v1.0 Day 70.

## 3. Next task

In this order:

1. **Day 32, part 1** (version 0.5, npm): after the merge of `p71-json-output`. The plan and the user's conditions are in `E:\rp-logs\day32-plan.md`.
2. **Leftover containers**, on its own branch, with the full process, before part 2 (decisions.md, "Check of Days 0 to 31", bug 2).
3. **Day 32, parts 2 and 3,** each in a new session that did not write part 1. Part 2 first tests the `build` step, which takes the network away from a container and gives it back, before npm uses it.

No session that built or measured the harder cases may work on the searches, and none that works on the searches may see the results of 9 to 18.
The session of p70 may not work on the searches either (HISTORY.md, section 26).

- The cases are in `benchmarks/harder-cases/`; `freeze.json` holds their hashes. **Never change a case because of a search result.** Rule and conditions: `docs/reports/harder-cases-proposal.md`
  and decisions.md ("Harder Python cases").
- One step may take 120 seconds for the new cases, 60 for the existing ones.
- **Never open `E:\rp-backup\harder-cases-2026-12-29` or the folders made by `make_fixed_versions.py` in a session that works on the searches.** They hold fixes, groups, measured results and versions.
  Nothing from them may reach the repo, a prompt or an AI request.

## 4. Open tasks with deadlines

**For every comparison** (decisions.md, "Day 30, part 1", replaces older rules): read `comparison` first, because it decides about the repeat. A verified repair counts and is marked, also after an outage in the last allowed run or a wrong, refused
or cut-off answer of the model, but never after a payment demand, a wrong model or an own key. Accept only report version 2.
Single-pass repairs stay in the total as "not repaired by search", for `rule` and `hybrid` alike.

**After the evaluation:** publish the limits files with their random lines.

**Before Day 58**
- Write the protocol of the final evaluation. Start from section 7 of the pilot protocol and the reporting rules in HISTORY.md, section 27.
- Choose separate held-out cases. The 10 harder cases no longer count as unseen.
- Decide how many rounds the evaluation gets, and about the request limit, which can end an AI search before its 8 tries (decisions.md, "Day 31").
- Results of the cases without a known repair, the group tables and the number of group B cases with a similar cause stay private until the final evaluation.

**Day 44 and G6:** decide about hosting (AWS/EC2); Windows and macOS evidence.

**Before Day 52 (engine freeze)**
- Repairs that need two packages have fewer tries since p65. Fix this or decide again (decisions.md, "Day 29, part 1").
- A project with `pytest.ini` but without pytest in `requirements.txt`, or without tests, always ends as "not repaired" (decisions.md, "Check of Days 0 to 31").
- Install the package again before the next freeze (`python scripts/bootstrap.py`): `freeze.py` reads the old number 0.1.0.
- The plan asks for the commands `run` and `compare`. Build them or decide against them.
- No version tag exists for v0.3 and v0.4, and the program still says 0.2.0. The user decides about version 0.4.0.
- Hiding gaps, limits of the search with odd files, old scripts, checkers and the S7 pair: HISTORY.md, section 22.
- **Until the hiding gaps are fixed, raw logs and reports are not committed, shared or published.**
- Shared hiding rule leaves `b@host` of `https://user:a@b@host` in our logs and reports. It also decides which projects are refused, so take care.
- Reports leave out invisible characters (`job_output.clean_text`).
- A locked file during cleanup can show a path that holds a key instead of the refusal.
- One 402 stops all providers until the program ends: a server needs a safe way to clear it. After an own key, a second job in the same run also stops.

**Before any parallel AI jobs:** check for a payment demand again directly before the first byte (gap A, decisions.md, Day 22). Until then, one job at a time.

**At every gate:** review the known limits (AGENTS.md). Done for G4 on 1 January 2027 (decisions.md, "Day 30, part 2b" and "Day 31").

**With the next change of documents:** README.md (status and "Not built yet" are old) and the last line of the checklist in `docs/gates/g3.md` (CI is green).

**Without a deadline:** three points in HISTORY.md, section 25.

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

- **p71-json-output** (decisions.md, "Check of Days 0 to 31"): `--json` prints only ASCII, so no output of Windows can stop it, and `detect --json` prints the host facts without a target. The check of Days 0 to 31 found nothing that blocks Day 32.
- **Do not change the protocol or the freeze file of the pilot.** `src/` and `scripts/` may change again, but never because of a result of the harder cases.
- The settings and all rounds are in `reproproof-comparison` in the user's home folder. Never open that folder or the user's output folder.
- From Day 28: read old and new reports with `read_report` (`job_report_v1.py`), and never compare their `verified` values.
- The 3 tries of the rules must never be changed because of the harder cases.
- Older handovers are in HISTORY.md, sections 13 to 28.
