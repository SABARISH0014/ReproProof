# Project documents, rule-file copies and templates

The repo files CLAUDE.md, AGENTS.md, .claude/settings.json and .claude/agents/reviewer.md are authoritative; the copies below are reference only. They are from 23 Dec 2026 and older than the review limits of 29 Dec 2026.

## C1. Problem statement (verbatim from the Project docx)

Project Title: A Middleware for Cross-Architecture Interoperability in Software Implementation
Student Name: the student. Guide Name: the guide

Problem Statement: Software applications often depend on specific processor architectures, operating environments, programming language runtimes and third-party dependencies, leading to installation, compilation and execution failures across different systems. Differences in native binaries, library compatibility, dependency versions and system configurations further increase the complexity of software portability across heterogeneous computing environments. Existing solutions, such as package managers, containerization platforms, virtual environments, emulators and automated dependency update tools, address these challenges individually but do not guarantee successful application execution, requiring developers to manually analyze errors, resolve incompatibilities, modify configurations and repeatedly rebuild and test applications. The proposed system aims to develop a unified, architecture-independent middleware that automatically analyzes software projects, identifies programming ecosystems and dependency configurations, determines suitable execution environments and detects compatibility issues. The middleware dynamically discovers compatible dependency alternatives from package registries to resolve identified incompatibilities. The proposed Reproducibility-Aware Dependency Repair Search (RADRS) algorithm generates and ranks potential repair configurations based on architecture compatibility, dependency constraints, version differences, modification costs and functional verification results, and applies suitable modifications. The middleware executes and validates repaired applications within isolated environments using available test cases or user-defined verification commands to ensure functional correctness beyond successful dependency installation, while preserving the original source code and project configurations. It also generates detailed reports on detected incompatibilities, dependency modifications, execution results and unresolved issues. The ultimate objective is to reduce manual dependency troubleshooting and development effort while improving software portability, reproducibility, cross-architecture interoperability and execution reliability across diverse processor architectures and programming ecosystems.

## C2. Module naming decision (15 Dec 2026), verbatim

Project title (final): "A Middleware for Cross-Architecture Interoperability for Software Implementation" — confirmed by the user on 15 Dec 2026. Use this title in the report, diary, diagrams and literature review. "ReproProof" is only a temporary working name. The implementation plan and problem statement still show an older title ("…in Software Development") and are left unchanged.

Rule: Development follows the Implementation Plan (Revision 4) modules exactly: M01–M21, same IDs, scope, versions and gates. Nothing in the plan is changed. Documentation and the project diary use the three-layer architecture finalized with the guide on 15 Dec 2026, which names blocks without module numbers.

| Layer | Blocks (documentation names) | Plan modules behind them |
|---|---|---|
| Layer 1 · Input and analysis | Job controller, Acquisition, Environment profiling, Dependency graph, Failure classifier, Security (input) | M04, M02, M03, M05, M06, M18 |
| Layer 2 · Repair search | Search engine (methods: rule-based, agentic AI, hybrid), Dependency fetching, AI gateway, Security (search) | M07, M10, M11; dependency fetching is documentation only (no plan module); M09, M18 |
| Layer 3 · Repair, validation and execution | Candidate executor, Validation engine, Evidence and artifacts, Ecosystem adapters (pluggable), Execution backends (pluggable), Security (execution) | M08, M14, M15, M12, M13, M18 |

Outside the middleware (still developed per the plan): M16 CLI → API, M17 Website, M01 Foundation, M19 Benchmark suite, M20 Evaluation, M21 Release/docs.

Guide changes recorded: rule, agentic and hybrid search are documented as one common "Search engine" (not called "RADRS search engine"), with the strategies as methods inside it. Dependency fetching appears in the documentation diagram inside Layer 2 only; it is not a plan module and is not tracked as a development module. Job controller and security are shown inside the layers, not as separate blocks.

## C3. Daily work progress report format (from the Project PDF)

Daily Work Progress Report. Fields: Date; Tasks Planned (1–3 numbered lines); Work Progress with a Forenoon Session (2 lines) and an Afternoon Session (3 lines); Status with two columns "Completed Task" and "Pending Task"; "Signature of Guide". The user wants the diary points GENERALIZED (not technical-specific), two points per session at most as short plain sentences. The original PDF is in the Project and was also sent with this file.

## C4. Repo rule files (current contents; keep in the repo root)

### C4.1 AGENTS.md (existing; Claude Code imports it)

```markdown
# Agent rules

- Work on one task at a time.
- Never commit secrets.
- Run tests and paste the actual output before claiming the task is done.
- Run `python scripts/check_golden_cases.py` and ensure it passes before proposing any golden case change.
- Edit only files within the task's scope.
- Log decisions in `docs/decisions.md`.
- Update `docs/g0-signoff.md` when an evidence file changes.
- Contracts are frozen at v1. Adapters and runners must pass the conformance kit. Contract changes require a `docs/decisions.md` entry and updated schemas.
- Run the full conformance kit for every new adapter against its golden baseline projects.
- Run container probes through the injected command executor. Probe tests must run without Docker.
- Use the injected executor and index client for repair. Repair tests never use Docker or the network.
- The CLI and API call the shared job service and contain no repair logic.
- Keep classifier rules generic. Keep golden case and package names out of rules and synthetic fixtures. Verbatim classifier logs named `real-*.log` may contain recorded package names.
- Check whether tools are installed before relying on them.
- Ensure paths and commands work on Windows.
- Keep known fixes and negative-control patches outside the repository and out of agents' discovery context. Only the independent verifier may read them, using its explicit directory setting and the repository's SHA-256 manifest.
- Repair agents and candidate generation receive a copy of the selected case's `project/` and its failure output. The `--case` benchmark runner reads the in-repo case metadata and its hash-checked oracle files for validation. Candidate search receives no oracle data.
```

### C4.2 CLAUDE.md (create at E:\ReproProof\CLAUDE.md)

```markdown
@AGENTS.md

# Claude Code workflow for ReproProof

AGENTS.md holds the project rules. This file adds how to run a task end to end. Follow both.

## Hard stops
- Never read `.env` or anything under `reproproof-golden`. Never run `scripts/verify_case.py` unless the user asks (it needs live Docker and the golden folder).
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
3. Run: `ruff check .`, `python -m mypy src tests scripts fixtures` (from the `.venv`), `python scripts/check_golden_cases.py`, `python scripts/check_g0_signoff.py`, `python scripts/check_g1_signoff.py --allow-missing`, focused tests in plain and `FORCE_COLOR=1` modes, then the full pytest (laptop on AC power; if Conan/Go/Maven time out, rerun them alone, then rerun the full suite). Also `git diff --check`, `git ls-files --eol` on modified files (no wholesale line-ending rewrite), and the key-shape grep:
   `git grep -n -E "AIza[0-9A-Za-z_-]{30,}|gsk_[0-9A-Za-z]{20,}|sk-or-[0-9A-Za-z_-]{20,}|ghp_[0-9A-Za-z]{20,}"` (it must print nothing new).
4. Run at least 8 deliberate temporary mutations, show each is caught by a test, then restore.
5. Debug failures yourself. Never weaken a test to make it pass.
6. Update docs/context/STATE.md (status, new modules and what they do, new tag, anything later tasks need to know, cleanup items) and include it in the commit.
7. Review: do not review in the session that wrote the code. Use the `reviewer` subagent (read-only), or give the user a review prompt for a fresh read-only session.
8. Triage the findings: fix real defects (wrong behaviour, weak tests, loosened checks, leaks); decline style points and uncovered message shapes, and say why. Narrow re-verify after fixes. Maximum 3 rounds, then stop and ask.
9. After "Ready to commit" and a green full pytest, stop with the changes uncommitted and tell the user they are ready for the Codex check. Triage any Codex findings as in step 8 and rerun the checks. Only when the user says to commit: `git status --short`, `git add` by named paths, commit, `git push -u origin <branch>`. If the push fails on the network, report it and stop; do not loop.
10. Open the PR with `gh`, run `gh pr checks --watch`, and report all jobs: the checks and test parts on ubuntu, windows and macos, and `ci-result`. Do not merge.
11. Finish with a short summary, test counts, the PR link, and the merge/tag/cleanup commands for the user:
    `git switch main; git pull; git tag <tag>; git push origin refs/tags/<tag>; git branch -d <branch>; git push origin --delete refs/heads/<branch>` (a tag and a branch must not share a name).

## Environment notes
- Windows ARM64, PowerShell 5.1; use `cmd /c` for native stderr capture; here-string closers `'@` go at column 1.
- Run pytest with `--basetemp E:\pytest-tmp`; keep logs outside the repo (e.g. `E:\rp-logs`).
```

### C4.3 .claude/settings.json (deny rules; confirm with /permissions after saving)

```json
{
  "permissions": {
    "deny": [
      "Read(./.env)",
      "Read(./.env.*)",
      "Read(reproproof-golden/**)",
      "Edit(./src/reproproof/contracts.py)",
      "Edit(./src/reproproof/interfaces.py)",
      "Edit(./src/reproproof/conformance.py)",
      "Edit(./src/reproproof/credential_patterns.py)",
      "Edit(./docs/contracts/v1/**)",
      "Bash(git push --force:*)",
      "Bash(git push -f:*)",
      "Bash(git push origin main:*)",
      "Bash(git clean:*)",
      "Bash(git add -A:*)",
      "Bash(git add .:*)",
      "Bash(docker pull:*)",
      "Bash(docker run --privileged:*)",
      "Bash(gh pr merge:*)"
    ]
  }
}
```

### C4.4 .claude/agents/reviewer.md

```text
---
name: reviewer
description: Independent read-only reviewer for ReproProof branches. Use after implementation; never to write code.
tools: Read, Grep, Glob, Bash
---
You are an independent read-only reviewer. Do not edit, create or delete repo files (scratch copies outside the repo only, for probes). No Docker, no network, no .env, no reproproof-golden. Read-only git commands only.
Review the uncommitted or branch changes for real bugs with a concrete failing input each: weakened invariants, checkers loosened, weak tests (name tests that would still pass if the behaviour were removed; re-run mutations in a scratch copy), oracle leakage, frozen files touched, line-ending churn. Run ruff, `python -m mypy src tests scripts fixtures` (from the `.venv`), the golden/G0/G1 checkers and the focused tests. Report MUST FIX / SHOULD FIX / NOTES with file and line. Do not suggest style changes. If nothing to fix, say exactly "Ready to commit".
```

## C5. Task-spec template for the planner (what a good Day spec contains)

```text
Day <N> task (v0.2, plan: "<plan text for this day>"). Branch p<NN>-d<N>-<slug> from main (tag <previous tag>). <One-paragraph purpose.> NO <list of things that belong to later days: network, Docker, AI, scoring, search loop ...>.

Hard rules:
- Do not edit frozen files: contracts.py, interfaces.py, conformance.py, credential_patterns.py, docs/contracts/v1/*. If a change there seems needed, stop and report.
- Do not read .env or reproproof-golden. No Docker, no network, no image pulls. Tests use no network and no real Docker.
- No oracle leakage: no package or case names from benchmarks/cases in src/ or rule text.
- Reuse existing types and invariants (name the modules). Do not duplicate them.
- Record decisions in docs/decisions.md.

Step 1 (report before coding): table of what exists and what is missing. Then implement only what is missing.

Design: <A, B, C ... each with typed, frozen/hashable data, bounds, determinism, hostile inputs>.

Tests (new tests/test_<name>.py; no network, no Docker): <each type: valid, every rejection path, immutability, hashing, deterministic ordering for shuffled input, hostile inputs (huge, NUL, CR/CRLF, unicode look-alikes, credential-shaped strings), bounds, a fixed-seed generated round trip>. Mutation check: at least 8 deliberate temporary mutations; report each failing test; restore.

Verification to run and report: ruff check ., python -m mypy src tests scripts fixtures (from the .venv; clean), python scripts/check_golden_cases.py, python scripts/check_g0_signoff.py, python scripts/check_g1_signoff.py --allow-missing, focused tests in plain and FORCE_COLOR=1 modes, then the full pytest (AC power; if Conan/Go/Maven time out, rerun alone, then rerun the full suite). git diff --check. Key-shape grep must print nothing new. git ls-files --eol on modified files. Print git status --short.
```

## C6. Review prompt template (independent read-only reviewer)

```text
Independent read-only review of branch <branch> in E:\ReproProof. Do NOT edit, create or delete any file (scratch copies outside the repo only, for probes). No Docker, no network, no .env, no reproproof-golden. Read-only git commands only.

Scope: <files new and modified>. Intent: <one paragraph>.

Review in this order:
1. FIRST read the diff of every modified EXISTING source file. For each changed line: required? Does it weaken an earlier invariant?
2. <module-specific probes with concrete hostile inputs>
3. Weak tests: name any test that would still pass if the behaviour it guards were removed; re-run at least 5 claimed mutations in a scratch copy and name the failing test for each.
4. No package or case name from benchmarks/cases in src/ or rule text. Frozen files untouched. git ls-files --eol / git diff --stat show no wholesale line-ending rewrite.
5. docs/decisions.md matches the code.
Run: ruff check ., python -m mypy src tests scripts fixtures (from the .venv), python scripts/check_golden_cases.py, python scripts/check_g0_signoff.py, python scripts/check_g1_signoff.py --allow-missing, and the focused tests.

Report MUST FIX / SHOULD FIX / NOTES with file, line and a concrete failing input. Do not suggest style changes. Do not report merely uncovered message shapes. If nothing like that exists, say exactly "Ready to commit".
```

## C7. Fix-round and narrow re-verify templates

Fix prompt: "Fix round for branch <branch>. No new features. No frozen files. Existing tests may only be extended. No .env, no reproproof-golden, no Docker, no network. Do not commit. 1. <MUST FIX with the reviewer's failing input and the required behaviour + tests + mutation proof>. 2. <SHOULD FIX ...>. Update docs/decisions.md. Then run and report the full verification list." Narrow re-verify: same read-only reviewer rules, "Confirm ONLY these: <each fix with the failing input>; run the mutations again; frozen files untouched; no line-ending churn; report only over-matches, missed blocks, regressions, backtracking risks or inconsistencies with documented rules; if nothing like that exists say exactly 'Ready to commit'."

Triage rule: use "Review limits" in AGENTS.md. One independent review and one Codex review, then recheck only the fixes. Fix what is on the blocking list and record the rest as known limits, with a reason.

## C8. Commands the user runs after a branch is clean (PowerShell 5.1)

```powershell
git add <named paths only>
git status --short            # every line must start with M or A; nothing untracked
git commit -m "<message>"
git push -u origin <branch>   # if "Could not resolve host": network/DNS; fix and retry, nothing is lost
# open PR, wait until ALL CI jobs are green, including ci-result, merge, then:
git switch main
git pull
git tag <tag>
git push origin refs/tags/<tag>
git branch -d <branch>
git push origin --delete refs/heads/<branch>
```

If the privileged QEMU registration is needed again after a Docker/WSL restart (ppc64le "exec format error"): `docker run --privileged --rm tonistiigi/binfmt --install all` (the user runs this; agents never do).

## C10. Known limits of this handoff

- It was built from the state at 23 Dec 2026 ~20:45 IST. The planner cannot see the repo; exact function names and signatures of the Day 9–12 modules are not in this file. Before a spec names a function, have Claude Code report the real names (a "step 1" table in every spec does this).
- Tags p36-d11-complete and p37-d12-complete were checked on 23 Dec 2026: both exist.
- Chat history is not included; the status and decisions that matter are in Part A. If the user exports the claude.ai history (Settings, Privacy, Export data), treat it as an archive only.
