# Decisions

- Day 0: Python 3.12, Typer, Hatchling, GitHub Actions three-OS CI
- Day 0 S1: Use standalone Gemini and Groq tool-call probes with user-selected free-tier models, a local package fixture, and SDK retries disabled. Record account observations in JSON. Simulate failures offline for both providers using real SDK exceptions and write the results to separate evidence files.
- CI review: Use a universal, hash-pinned requirements file generated with uv, including Hatchling and its editable-build dependency. Install those dependencies before the editable build so build isolation cannot resolve a second set of versions. Use the regeneration command in the README.
- S1 review: Match required tool argument values case-insensitively and ignore extras. Record a warning when normalizing values or dropping keys. Reject absent or non-string required arguments.
- Before v0.6, untrusted dependency repairs must run in a separate job or container with restricted network egress; the current CI job has open network access and is for lint/tests only.
- 11 Dec 2026: Use `gemini-3.5-flash-lite` as the fixed A/H evaluation model and Groq `openai/gpt-oss-120b` as the G3 failover provider. Both passed the live two-step tool-call probe with two recorded requests each. Exclude `openrouter/free` from the main comparison because it selects models randomly and allows only 50 free requests per day. Groq's free limits still need confirmation in the console. One early run failed because `GEMINI_MODEL` contained a pasted extra model name. The model setting was corrected.
- S1 OpenRouter: Keep the optional probe on free models. Capture quota fields from one key lookup and record the reported model for each of the two chat requests, since the router can choose a different model per request.
