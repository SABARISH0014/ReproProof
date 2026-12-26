# Free-tier quotas (ReproProof, Day 0 / S1)

Recorded: 11 Dec 2026. Gemini figures are copied from the project owner's Google AI Studio rate-limit page (all counters at 0). Groq and OpenRouter figures come from the provider documentation pages listed under Sources; re-check them in each console before relying on them, because free tiers change and neither provider guarantees them.

Abbreviations: RPM requests per minute, TPM tokens per minute, RPD requests per day, TPD tokens per day.

## 1. Google Gemini API (AI Studio, free tier, no billing enabled)

Limits are per project and per model. Daily quotas reset at midnight Pacific time (about 13:30 IST in winter).

### Models relevant to the plan

| Model | RPM | TPM | RPD | Use in ReproProof |
| --- | --- | --- | --- | --- |
| Gemini 3.5 Flash Lite | 15 | 250K | 500 | Primary candidate for the fixed A/H evaluation model |
| Gemini 3.1 Flash Lite | 15 | 250K | 500 | Secondary Google option (same provider, so not independent failover) |
| Gemini 2.5 Flash Lite | 10 | 250K | 20 | Too few requests per day; smoke tests only |
| Gemma 4 26B | 30 | 16K | 14.4K | Possible development and replay-regression model; tool calling untested; 16K TPM limits context size |
| Gemma 4 31B | 30 | 16K | 14.4K | Same as above |
| Gemini 3.8 Flash, 3.6 Flash, 3 Flash | 5 | 250K | 20 | Not usable for evaluation |
| Gemini 4 Hydrogen | 5 | 250K | 20 | Not usable for evaluation |
| Gemini 3.1 Pro | 0 | 0 | 0 | Not available on free tier |

### Other rows in the console (not used by the plan)

Gemini Decision 1 (Decisions API) 200 RPM, 50K TPM, 10K RPD. Embedding 1 and 2: 100 RPM, 30K TPM, 1K RPD. Antigravity (listed under Agents): 60 RPM, 100K TPM, 100 RPD; this appears to relate to IDE agent use, not product inference, and its exact meaning is unverified. TTS, Live API, image, music, Robotics, Deep Research, Gemini 4 Neon/Carbon/Argon, Genie 4, Omni, Gemini 2 Flash and Flash Lite, and Computer Use rows show 0 or are not text-generation models.

Update, 26 December 2026: the project owner's rate-limit page shows the same limits for Gemini 3.5 Flash Lite (15 RPM, 250K TPM, 500 RPD) on the free tier. `src/reproproof/ai_settings.py` has the new date.

## 2. Groq (free plan)

Limits apply per organization. Cached tokens do not count. Response headers: `x-ratelimit-limit-requests` (per day), `x-ratelimit-limit-tokens` (per minute), `x-ratelimit-remaining-requests`, `x-ratelimit-remaining-tokens`, `x-ratelimit-reset-requests`, `x-ratelimit-reset-tokens`, and `retry-after` on 429.

| Model | RPM | RPD | TPM | TPD |
| --- | --- | --- | --- | --- |
| openai/gpt-oss-120b | 30 | 1K | 8K | 200K |
| openai/gpt-oss-20b | 30 | 1K | 8K | 200K |
| qwen/qwen3.8-27b | 30 | 1K | 8K | 200K |
| openai/gpt-oss-safeguard-20b | 3 | 1K | 2K | 200K |

Caveat: Groq's own page labels this table "base limits for the Developer plan" and does not print a separate free-plan table. A third-party summary (6 Dec 2026) reports the same figures for the free tier (30 RPM, 1,000 RPD, 200,000 TPD for gpt-oss-120b). Confirm the numbers on the Limits page of your Groq console.

Update, 26 December 2026: Groq's rate-limit page now shows 10 RPM, 100 RPD, 8K TPM and 200K TPD for `openai/gpt-oss-120b`, again for the Developer plan. Our own live replies of 11 December showed a daily limit of 1,000 requests in their headers. The Day 20 live run then showed 100 requests a day and 8,000 tokens a minute for this account in the headers. The headers do not show the limits of requests per minute and tokens per day.

The code uses the lower numbers of 26 December. They are in one place, `src/reproproof/ai_settings.py`, with the date. A request above the limit of tokens per minute is refused before it is sent. With 100 requests a day, Groq no longer fits the 360 calls a day in section 5. Recheck both providers on Day 31.

## 3. OpenRouter

| Item | Limit |
| --- | --- |
| Free models (`:free` variants), per minute | 20 requests, regardless of credits |
| Free models, per day, under 10 credits purchased all-time | 50 requests |
| Free models, per day, at least 10 credits purchased all-time | 1,000 requests |
| Paid models | No platform-level request cap (not used by this project) |

Notes:
- The daily tier depends on credits purchased all-time. Buying credits is a cost, so under the zero-cost rule the working assumption is **50 requests per day**.
- It is not documented whether failed requests count toward the limits.
- `GET /api/v1/key` returns `free_model_daily_requests` with used, limit and remaining. Platform 429 responses include `X-RateLimit-*` headers; successful responses do not.
- `openrouter/free` picks a random free model that supports the features requested (tool calling, structured output and so on). You cannot choose the model, availability changes often, and latency can be higher at peak times.
- A negative account balance can cause errors even for free models.
- Checked again on 26 December 2026: 20 requests a minute, and 50 a day without bought credits. No token limit is documented. The code uses one fixed model, `nvidia/nemotron-3.5-super-vl:free`, not `openrouter/free`.

## 4. Local model (Ollama or llama.cpp)

Dropped on 26 December 2026 at the project owner's request: only free online models are used. The text below is the plan of 11 December.

No quota. Speed and memory on the 16 GB laptop are unmeasured; record tokens per second and RAM use for qwen3.5:4b in S7.

## 5. What this means for the evaluation budget

Plan ceilings (Revision 4, Section 15E): 144 AI-capable jobs, 720 provider calls, 1,728,000 tokens in total; over 3 days with a 1.5 margin, 360 calls and 864,000 tokens per day.

| Provider and model | Fits 360 calls/day? | Fits 864K tokens/day? | Role |
| --- | --- | --- | --- |
| Gemini 3.5 Flash Lite | Yes (500 RPD, 72% used) | No daily token cap listed; 250K TPM is ample | Fixed A/H evaluation model |
| Groq gpt-oss-120b | Yes (1,000 RPD) | **No**: 200K TPD would need about 9 days (1,728,000 / 200,000 = 8.64) | Independent failover and failover tests only |
| OpenRouter free | **No** (50 RPD) | Not documented | Smoke test or last-resort option only |
| Local qwen3.5:4b | No quota | No quota | Dropped on 26 December 2026 |

Decisions:
1. Fixed A/H evaluation model: Gemini 3.5 Flash Lite, provided the S1 probe confirms tool calling works on it. Keep a second Google model (3.1 Flash Lite) only as an emergency substitute and log it as a protocol change.
2. Failover provider for G3: Groq gpt-oss-120b. Groq's 8K TPM means a single request plus context must stay well under 8K tokens, so keep agent context compact.
3. Do not use `openrouter/free` in the main comparison: it picks models randomly, so the "same fixed model" rule would break.
4. Run the A/H evaluation across at least 2 days, ideally 3, to stay under 500 requests per day on Gemini, and schedule batches around the midnight Pacific reset.
5. Replace the ceilings with measured values at the Day 31 pilot and recompute at Day 58.

Fixed evaluation model confirmed working in S1: gemini-3.5-flash-lite; failover provider confirmed working: Groq openai/gpt-oss-120b. Token and request ceilings remain upper bounds until the Day 31 pilot.

## 6. Open checks for S1

- [x] Confirm tool calling works on Gemini 3.5 Flash Lite with the real API key.
- [x] Confirm tool calling works on Groq gpt-oss-120b.
- [x] Record actual input and output tokens per request from the probe, and compare with the 12,000-token job budget.
- [ ] Check whether Gemma 4 26B/31B support tool calling (useful only for development regression) (not yet verified).
- [ ] Verify the Groq limits in the console (not yet verified).
- [ ] Confirm no billing is enabled on either account (not yet verified).
- [ ] Re-check all figures at Day 31 and Day 58.

## 7. Measured in the S1 live probe (11 Dec 2026)

The [Gemini evidence](evidence/s1_gemini.json) and [Groq evidence](evidence/s1_groq.json) record a tool call on request 1 and a final answer on request 2. Values separated by a slash are in request order. The `*_injected_*` files are offline fault-injection fixtures.

| Provider | Model ID | Result | Requests | Input tokens | Output tokens | Total tokens (recorded) | Latency per request (s) | HTTP status | Tool call name | Tool arguments |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Gemini | `gemini-3.5-flash-lite` | Success | 2 | 81 / 139 | 26 / 53 | unknown, not recorded | 1.18295 / 1.03090 | 200 / 200 | unknown, not recorded | `{"name": "numpy", "ecosystem": "pypi"}` |
| Groq | `openai/gpt-oss-120b` | Success | 2 | 145 / 201 | 61 / 159 | unknown, not recorded | 0.85450 / 0.86542 | 200 / 200 | unknown, not recorded | `{"name": "numpy", "ecosystem": "pypi"}` |

| Provider | Rate-limit header | Request 1 | Request 2 |
| --- | --- | --- | --- |
| Gemini | not exposed by the SDK | unknown, not recorded | unknown, not recorded |
| Groq | `x-ratelimit-limit-requests` | `1000` | `1000` |
| Groq | `x-ratelimit-limit-tokens` | `8000` | `8000` |
| Groq | `x-ratelimit-remaining-requests` | `997` | `996` |
| Groq | `x-ratelimit-remaining-tokens` | `7529` | `7344` |
| Groq | `x-ratelimit-reset-requests` | `4m19.2s` | `5m45.6s` |
| Groq | `x-ratelimit-reset-tokens` | `3.532s` | `4.92s` |

Adding the recorded input and output counts gives **149.5 tokens per request for Gemini** and **283 for Groq**. At the plan's ceiling of five model requests per job, those averages project to **747.5 tokens for Gemini** and **1,415 for Groq**, both below the **12,000-token job budget**. These are extrapolations from a trivial one-tool probe. Agent-run usage remains unmeasured.

### OpenRouter live result

The live probe requested `openrouter/free` and completed all three HTTP requests successfully. The two chat requests used different models. The tool call was `get_package_info` with `{"name": "numpy", "ecosystem": "pypi"}`. [Live evidence](evidence/s1_openrouter.json)

| Request | Actual model | Finish reason | Input tokens | Output tokens | Latency (s) | HTTP status |
| --- | --- | --- | --- | --- | --- | --- |
| 1. Key lookup | Not applicable | Not applicable | Not applicable | Not applicable | 0.69064 | 200 |
| 2. Tool call | `nvidia/nemotron-3.5-super-vl:free` | `tool_calls` | 314 | 79 | 0.80115 | 200 |
| 3. Final answer | `recursive/flint-v1.1:free` | `stop` | 103 | 219 | 7.67703 | 200 |

Before the two chat requests, the key endpoint reported **0 used, 50 remaining, and a daily limit of 50 free model requests**. It marked the key as free tier with a daily reset. Credit balances were not recorded. The endpoint returned `rate_limit.interval = "10s"` and `rate_limit.requests = -1`, which do not establish a numeric request allowance. No rate-limit response headers were recorded.

The two chat requests used **715 tokens** in total, calculated by adding the recorded input and output counts. The average was **357.5 tokens per model request**. Extrapolating to five model requests gives **1,787.5 tokens**, below the **12,000-token job budget**. This is an extrapolation from a one-tool probe. Agent-run usage remains unmeasured.

## Sources

- Google AI Studio rate-limit page (project owner's account), 11 Dec 2026.
- [Gemini API rate limits](https://ai.google.dev/gemini-api/docs/rate-limits)
- [Groq rate limits](https://console.groq.com/docs/rate-limits.md) (Developer-plan base table)
- [Groq rate limits, current numbers (Activepieces)](https://www.activepieces.com/blog/groq-rate-limits-current-numbers-and-how-to-fix-429) (third-party summary, 6 Dec 2026)
- [OpenRouter limits](https://openrouter.ai/docs/api/reference/limits.md)
- [OpenRouter free router](https://openrouter.ai/docs/guides/routing/routers/free-router.md)
