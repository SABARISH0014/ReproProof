# Agent rules

- Work on one task at a time, in one session per task. End it with a short handover in `docs/context/STATE.md`, and start the next task in a new session.
- Keep `docs/context/STATE.md` at about 8 KB. Move finished history to `docs/context/HISTORY.md` and delete nothing.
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

## Full and lighter process

Approved by the user on 28 Dec 2026. The review limits below apply to both.

- The full process stays for anything that touches:
  - API keys, passwords or text sent to an AI provider;
  - containers, project copies, uploads, ZIP files, URLs or downloads;
  - sign-in, access rules or the public API;
  - the search, the validation, the oracle, or what counts as a verified repair;
  - evidence, benchmark results, gates or frozen contracts.
- The lighter process is for the rest, such as page layout, report wording, command help and documents: the full suite once before the commit, and green checks on all three systems. For changes to documents only, the document checkers are enough.
- A new language adapter uses the full process if it changes how containers run or what is downloaded. Otherwise it uses the lighter one, plus a real repair and a negative control for each language.
- Every plan says which process it uses and why, and lists what blocks and what is a known limit. If the work turns out to touch something of the first list, switch to the full process and tell the user.
- While fixing, run only the tests and deliberate bugs for the changed code. Run the full suite and all deliberate bugs once on the final code, after the reviews and before the commit. If the code changes after that, repeat the parts it affects and the full suite.
- Run the reviews before the long runs. Keep the laptop plugged in and awake during long runs.

## Live runs, deliberate bugs and known limits

Approved by the user on 30 Dec 2026.

- Live runs come after the last code fix. If code changes later, repeat the live runs that use it.
- Codex writes at least 5 of the deliberate bugs, without seeing Claude's first.
- Report how many deliberate bugs were caught on the first try, not only the final number.
- Review the known limits at every gate. Each one is fixed, accepted with a reason, or given a deadline.

## Review limits

Approved by the user on 29 Dec 2026.

- One independent review and one Codex review for each task. After that, recheck only the fixes. Changes to documents only need no review (see above).
- At most two Codex runs for each task: the review and one recheck of the fixes. A further run only if the user asks for it.
- Changes to `AGENTS.md`, `CLAUDE.md`, the frozen contracts or the blocking list are always shown to the user before the commit, even if only documents changed.
- A finding blocks only if it causes one of these:
  - a wrong "verified" result
  - a realistic leak of a key or password
  - unsafe container use
  - a broken main feature
  - an unfair comparison or wrong research evidence
- Everything else becomes a known limit. Record it in `docs/decisions.md`.
- If a recheck still finds a blocking problem, stop and ask the user.

## Choice of model

- Use a simpler model for documents and page layout.
- Use the strongest model for search, validation and security.
