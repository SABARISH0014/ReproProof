# ReproProof

ReproProof is a Python CLI for checking an environment. It requires Python 3.12 or newer.

## Install

Run from the repository root.

```sh
python scripts/bootstrap.py
```

Activate the environment on Linux or macOS with `source .venv/bin/activate`, or on Windows PowerShell with `& .\.venv\Scripts\Activate.ps1`.

Use `python scripts/bootstrap.py --locked` to install the CI dependency lock
with hash verification and install the editable project without dependency
resolution or build isolation.

If a virtual environment is already active, install directly with `python -m pip install -e ".[dev]"`.

### Regenerate the CI dependency lock

From the repository root, run this in Bash with Python 3.12 and uv 0.13.14. The command uses any existing lock as the starting point for version selection.

```bash
export UV_CUSTOM_COMPILE_COMMAND=$(cat <<'COMMAND'
printf '%s\n' hatchling editables | uv pip compile pyproject.toml - --extra dev --universal --python-version 3.12 --generate-hashes --no-annotate --quiet -o "${LOCK_OUTPUT:-requirements-ci.txt}"
COMMAND
)
bash -e -o pipefail -c "$UV_CUSTOM_COMPILE_COMMAND"
```

## Test

```sh
python -m ruff check .
python -m mypy src tests scripts fixtures
python -m pytest
```

## Run

```sh
reproproof --version
reproproof doctor
reproproof detect --output env.json
```

## Day 0 AI probe

Install the dev extras and set the variables in [.env.example](.env.example) through your environment or an ignored `.env` in the repository root. Replace the model placeholders with tool-capable IDs available on your free Gemini project and free Groq organization. Use credentials from those free accounts.

```sh
python scripts/probe_ai.py
python scripts/probe_ai.py --inject-failure
```

The live probe writes one JSON report per provider to `docs/evidence/` and exits with status 1 unless both loops succeed. The offline command writes separate simulated 429 and timeout reports for Gemini.

Gemini quotas apply to a project and vary by model. Record the active requests per minute, input tokens per minute, and requests per day for your selected model from [Gemini rate limits](https://aistudio.google.com/docs/rate-limits).

Groq quotas apply to an organization. Check the exact model limits in the Groq account console. The probe records rate-limit headers when available. Groq's request-limit header reports requests per day, and its token-limit header reports tokens per minute. [Groq rate limits](https://console.groq.com/docs/rate-limits)
