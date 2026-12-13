# AI throughput probe

Run manually from the repository root using credentials for the providers' free tiers:

```powershell
python scripts/probe_throughput.py --provider gemini
python scripts/probe_throughput.py --provider groq --loops 4
```

The probe uses the fixed evaluation models and a synthetic repair task. It paces request starts, counts retries against the call cap, and writes partial results when it stops early. The two-consecutive-failure rule takes precedence over minute-quota retries.

Reports omit prompt and response text, credentials, and headers. Missing usage fields are null. Token percentiles use calls with reported totals. Per-loop averages use completed loops, and token projections are null if any completed-loop total is missing. Daily projections spread 144 jobs across three days. Gemini TPM uses prompt tokens. The wall-clock estimate assumes consecutive calls paced by the configured RPM and measured latency, without other job overhead.
