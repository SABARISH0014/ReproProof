@AGENTS.md
@docs/context/STATE.md

# Claude Code workflow for ReproProof

AGENTS.md holds the project rules. This file adds how to run a task end to end. Follow both.

## Context files
STATE.md is imported above. HISTORY.md (docs/context/HISTORY.md) is NOT imported: it holds finished history and the notes about each module, so read the entry of a module before changing it. PLAN.md (docs/context/PLAN.md) is NOT imported: before coding a task, read the plan sections for that day and its gate. TEMPLATES.md (docs/context/TEMPLATES.md) holds the problem statement, templates and rule-file copies; read it only when needed.

## Hard stops
- Never read `.env` or anything under `E:\reproproof-golden`. Never run `scripts/verify_case.py` unless the user asks (it needs live Docker and the golden folder).
- Never edit frozen files: `contracts.py`, `interfaces.py`, `conformance.py`, `credential_patterns.py`, `docs/contracts/v1/*`. If a change seems needed, stop and report.
- Never push to `main`, never force-push, never merge a PR, never use `git add .` or `git add -A` (named paths only), never run bare `git clean`.
- Never commit `fixtures/toolchains/cpp/requirements-tools.txt` (if only its line endings changed, `git restore` it).
- No Docker pulls, no `--privileged`, no binfmt step (the user runs that). Tests use no network and no real Docker.
- Zero cost: no paid API or service.
- No package or case names from `benchmarks/cases` in `src/` or rule text.
- After generating or changing evidence files, re-run the full pytest before committing.

## Task steps
1. `git switch main`, `git pull`, create the branch named in the task.
2. Implement code and tests; record decisions in `docs/decisions.md`.
3. Run: `ruff check .`, `python -m mypy src tests scripts fixtures` (from the `.venv`), `python scripts/check_golden_cases.py`, `python scripts/check_g0_signoff.py`, `python scripts/check_g1_signoff.py --allow-missing`, and only the affected tests, in plain and `FORCE_COLOR=1` modes. The full pytest comes in step 9. Also `git diff --check`, `git ls-files --eol` on modified files (no wholesale line-ending rewrite), and the key-shape grep:
   `git grep -n -E "AIza[0-9A-Za-z_-]{30,}|gsk_[0-9A-Za-z]{20,}|sk-or-[0-9A-Za-z_-]{20,}|ghp_[0-9A-Za-z]{20,}"` (it must print nothing new).
4. Prepare at least 8 deliberate temporary mutations and show that a test catches each one, then restore. While fixing, run only those for the changed code.
5. Debug failures yourself. Never weaken a test to make it pass.
6. Update docs/context/STATE.md: status, new tag, open tasks, next task and a short handover for the next session. Keep it at about 8 KB. Notes about new modules and finished work go to docs/context/HISTORY.md. Include both in the commit.
7. One independent review, not in the session that wrote the code. Use the `reviewer` subagent (read-only), or give the user a review prompt for a fresh read-only session.
8. Sort the findings by the blocking list in AGENTS.md, "Review limits". Fix what blocks, record the rest as known limits, and say why. Then recheck only the fixes.
9. When nothing blocks, stop with the changes uncommitted and give the user the prompt for the one Codex review. It also asks Codex for at least 5 deliberate bugs of its own, and does not show ours. Handle its findings as in step 8. Then run the full pytest (`python scripts/run_tests.py`) and all deliberate mutations (`python scripts/run_deliberate_bugs.py <list>`, with the list outside the repo) once on the final code, and only then the live runs, if the task has any (laptop on AC power; if Conan/Go/Maven time out, rerun them alone, then rerun the full suite). Only when these are green and the user says to commit: `git status --short`, `git add` by named paths, commit, `git push -u origin <branch>`. If the push fails on the network, report it and stop; do not loop.
10. Open the PR with `gh`, run `gh pr checks --watch`, and report all jobs: the checks and test parts on ubuntu, windows and macos, and `ci-result`. Do not merge.
11. Finish with a short summary, test counts, the PR link, and the merge/tag/cleanup commands for the user:
    `git switch main; git pull; git tag <tag>; git push origin refs/tags/<tag>; git branch -d <branch>; git push origin --delete refs/heads/<branch>` (a tag and a branch must not share a name).

## Environment notes
- Windows ARM64, PowerShell 5.1; use `cmd /c` for native stderr capture; here-string closers `'@` go at column 1.
- Run pytest with `--basetemp E:\pytest-tmp`; keep logs outside the repo (e.g. `E:\rp-logs`).
