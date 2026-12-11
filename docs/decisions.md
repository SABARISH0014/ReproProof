# Decisions

- Day 0: Python 3.12, Typer, Hatchling, GitHub Actions three-OS CI
- Day 0 S1: Use standalone Gemini and Groq tool-call probes with user-selected free-tier models, a local package fixture, and SDK retries disabled. Record account observations in JSON and write simulated Gemini failures to separate evidence files.
- CI review: Use a universal, hash-pinned requirements file generated with uv, including Hatchling and its editable-build dependency. Install those dependencies before the editable build so build isolation cannot resolve a second set of versions. Regenerate with `uv pip compile pyproject.toml - --extra dev --universal --python-version 3.12 --generate-hashes --no-header --no-annotate -o requirements-ci.txt`, supplying `hatchling` and `editables` on separate stdin lines.
- S1 review: Match required tool argument values case-insensitively and ignore extras. Record a warning when normalizing values or dropping keys. Reject absent or non-string required arguments. Exercise real SDK exceptions offline for both providers.
