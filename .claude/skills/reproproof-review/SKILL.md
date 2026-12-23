---
name: reproproof-review
description: Use when independently reviewing a ReproProof branch or uncommitted change, read-only, in a session or subagent that did not write the code.
---

# Review a ReproProof change

Read-only: do not edit, create or delete repo files. Put probes and mutations in a scratch copy outside the repo. Use read-only git commands only. No Docker, no network, no secrets file, nothing from the golden folder.

## Checklist
1. Read the diffs of modified existing source files first, then the new files.
2. Probe with hostile inputs: malformed, truncated, oversized, wrong encoding, path tricks, control characters. Record the exact input for each failure.
3. Look for checkers that were loosened or can be bypassed, and for weakened invariants.
4. Look for weak tests: name each test that would still pass if the behaviour were removed. Re-run at least 5 mutations in a scratch copy and report which test catches each one.
5. Check for oracle leakage: known fixes, negative controls or oracle data reaching repair agents, candidate search, rules or fixtures; package or case names from `benchmarks/cases` in `src/` or rule text.
6. Confirm no frozen file changed: `contracts.py`, `interfaces.py`, `conformance.py`, `credential_patterns.py`, `docs/contracts/v1/*`.
7. Check for line-ending churn with `git diff --check` and `git ls-files --eol` on the modified files.
8. Time the changed parsers and matchers on hostile 6 MB inputs and report the timings.
9. Confirm that `docs/decisions.md` matches what the code does, and that `docs/context/STATE.md` is updated for this change.
10. Run `ruff check .`, `python -m mypy src tests scripts fixtures` (from the `.venv`), `python scripts/check_golden_cases.py`, `python scripts/check_g0_signoff.py`, `python scripts/check_g1_signoff.py --allow-missing` and the focused tests.

## Report
- Group findings as MUST FIX, SHOULD FIX and NOTES. Give each one a file, a line and a concrete failing input.
- Do not report style or merely-uncovered message shapes.
- Say which checks you could not run.
- If nothing needs fixing, say exactly "Ready to commit".
