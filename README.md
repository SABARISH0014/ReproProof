# ReproProof

ReproProof is a Python CLI for checking an environment. It requires Python 3.12 or newer.

## Install

Run from the repository root.

```sh
python scripts/bootstrap.py
```

Activate the environment on Linux or macOS with `source .venv/bin/activate`, or on Windows PowerShell with `& .\.venv\Scripts\Activate.ps1`.

If a virtual environment is already active, install directly with `python -m pip install -e ".[dev]"`.

## Test

```sh
python -m ruff check .
python -m mypy src tests scripts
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
