# P1 skeleton review: re-check

- Date: 2026-12-11
- Reviewed commit: `624eaf0` (Day 0: project skeleton, CI, S1 probe)
- Reviewer: Claude Code (independent, read-only)
- Method: read the files, `git log -p`, `git ls-remote` and the installed package metadata. pytest, ruff and mypy were not run. Per-platform wheel coverage in B is inferred from hash counts; PyPI was not queried.

## Earlier findings

| # | Item | Status | Evidence |
|---|---|---|---|
| 1 | No `permissions:` block; checkout kept credentials | fixed | `permissions: contents: read` at [ci.yml:8-9](../../.github/workflows/ci.yml#L8-L9); `persist-credentials: false` at [ci.yml:24-25](../../.github/workflows/ci.yml#L24-L25) |
| 2 | Actions pinned to movable tags | fixed | Full commit SHAs at [ci.yml:23](../../.github/workflows/ci.yml#L23), [ci.yml:26](../../.github/workflows/ci.yml#L26), [ci.yml:37](../../.github/workflows/ci.yml#L37) (checked against upstream in A) |
| 3 | Fault injection used fake exceptions and skipped the real loops | fixed | [probe_ai.py:271-310](../../scripts/probe_ai.py#L271-L310) raises the real SDK errors (`errors.ClientError`, `httpx2.ReadTimeout`, Groq's `RateLimitError` and `APITimeoutError`) inside the real `gemini_loop`/`groq_loop`. The installed Gemini SDK does use `httpx2`, so these are the right types (`google/genai/_api_client.py:105`, `:852`) |
| 4 | Argument check too strict | fixed | Case-insensitive match, extra keys ignored, and a warning recorded: [probe_ai.py:53-64](../../scripts/probe_ai.py#L53-L64). Missing or non-string values are still rejected; tests at [test_probe_ai.py:22-45](../../tests/test_probe_ai.py#L22-L45) |
| 5 | Fault-injection test couldn't fail | fixed | [test_probe_ai.py:182-226](../../tests/test_probe_ai.py#L182-L226) checks loop call counts, one client call per run, error type, status, the count and the headers for all four evidence files |
| 6 | `request_count` 0 while `requests` had one entry | fixed | [probe_ai.py:133](../../scripts/probe_ai.py#L133) now uses `len(self.requests)`. All four committed `*_injected_*.json` files show count=1 with one request |
| 7 | Gemini successes didn't record `http_status` | fixed | A response hook records the status: [probe_ai.py:325-331](../../scripts/probe_ai.py#L325-L331). The test expects `[200, 200]` at [test_probe_ai.py:111](../../tests/test_probe_ai.py#L111) |
| 8 | `.gitignore` only covered the exact name `.env` | fixed | `.env*` plus `!.env.example` at [.gitignore:1-2](../../.gitignore#L1-L2) |
| 9 | Bare `pytest` failed to import `scripts` | fixed | `pythonpath = ["."]` at [pyproject.toml:24](../../pyproject.toml#L24) |
| 10 | `bootstrap.py` failed on Windows when run from its own `.venv` | fixed | It reuses the running interpreter and skips `venv.create` when already inside `.venv`: [bootstrap.py:18-21](../../scripts/bootstrap.py#L18-L21). Both cases are tested in [test_bootstrap.py](../../tests/test_bootstrap.py) |
| 11 | No timeout or concurrency group; duplicate runs | fixed | `push` limited to `main` at [ci.yml:3-6](../../.github/workflows/ci.yml#L3-L6); concurrency group at [ci.yml:11-13](../../.github/workflows/ci.yml#L11-L13); `timeout-minutes: 15` at [ci.yml:18](../../.github/workflows/ci.yml#L18) |
| — | Network not blocked in tests | fixed | `pytest-socket` is in the dev extras ([pyproject.toml:12](../../pyproject.toml#L12)) and `--disable-socket` is in `addopts` ([pyproject.toml:25](../../pyproject.toml#L25)). If the plugin were missing, pytest would stop with an unknown-option error instead of skipping the check. The Gemini test uses `httpx2.MockTransport` and the bootstrap test mocks `subprocess.run`, so neither needs a socket |

## New checks

| Item | Status | Evidence |
|---|---|---|
| A. Action SHAs match their tags | no issues found | `git ls-remote` returned `11bd7190…` for checkout v4.2.2, `a26af69b…` for setup-python v5.6.0 and `ea165f8d…` for upload-artifact v4.6.2. All three are lightweight tags (no `^{}` line) and match [ci.yml](../../.github/workflows/ci.yml) exactly |
| B. `requirements-ci.txt` covers all platforms, includes Hatchling and every dev tool | fixed | **Platforms:** it uses environment markers (`colorama ; sys_platform == 'win32'`, the emscripten and PyPy markers). Packages with compiled parts carry many hashes (pydantic-core 140, websockets 154, ruff 18, mypy 52, cryptography 62), which fits a universal resolution. [decisions.md:5](../decisions.md#L5) records the command used: `uv pip compile … --universal --python-version 3.12 --generate-hashes`. **Hatchling:** `hatchling` and `editables` are there, along with what Hatchling needs (packaging, pathspec, pluggy, trove-classifiers). **Dev tools:** all eight are there. Every installed package's dependency list was compared against the file; the only missing entries are `tomli` and `exceptiongroup`, which are needed only on Python below 3.11 |
| C. pytest-socket enabled for every test run | fixed | `addopts = "--disable-socket"` at [pyproject.toml:25](../../pyproject.toml#L25) |
| D. Secrets in tracked files or history | no issues found | History is one commit (`624eaf0`). Searching `git log --all -p` for `AIza…`, `gsk_…`, `ghp_`, `github_pat_`, `sk-…` and private-key headers found nothing. In tracked files, `git grep` matched only `api_key=key` variable passing ([probe_ai.py:334](../../scripts/probe_ai.py#L334), [probe_ai.py:338](../../scripts/probe_ai.py#L338)) and `api_key="mock-key"` in a test. No `.env` exists in the working tree |
| E. Workflow safety for untrusted code later | no issues found now | No `pull_request_target`; fork pull requests get a read-only token and no secrets; no setup-python dependency cache that could be poisoned; the uploaded artifact is only `env.json` |
