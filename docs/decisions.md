# Decisions

- Day 0: Python 3.12, Typer, Hatchling, GitHub Actions three-OS CI
- Day 0 S1: Use standalone Gemini and Groq tool-call probes with user-selected free-tier models, a local package fixture, and SDK retries disabled. Record account observations in JSON. Simulate failures offline for both providers using real SDK exceptions and write the results to separate evidence files.
- CI review: Use a universal, hash-pinned requirements file generated with uv, including Hatchling and its editable-build dependency. Install those dependencies before the editable build so build isolation cannot resolve a second set of versions. Use the regeneration command in the README.
- S1 review: Match required tool argument values case-insensitively and ignore extras. Record a warning when normalizing values or dropping keys. Reject absent or non-string required arguments.
- Before v0.6, untrusted dependency repairs must run in a separate job or container with restricted network egress; the current CI job has open network access and is for lint/tests only.
