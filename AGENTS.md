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
