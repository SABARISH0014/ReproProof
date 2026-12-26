# AI provider contract (Days 19 to 21)

`src/reproproof/ai_provider.py` is the one format for every AI provider. An adapter only
translates. All the rules are in `complete()`, so an adapter cannot skip them. Adapters
must pass `check_provider` in `tests/provider_kit.py`, which also compares the whole HTTP
request with what was asked. The Gemini and Groq adapters exist since Day 20, the
OpenRouter adapter since Day 21. They are not connected to the CLI.

## What `complete()` does, in order

0. Refuses the whole request if one of the user's own loaded keys is in it. Nothing is sent.
1. Hides credentials in the texts, also when they are split over the parts of a message or
   written with JSON escapes. Removes data that belongs to another provider.
2. Refuses a model that is not on the list of free models.
3. Counts the request and reserves its estimated input plus its maximum output.
   If that does not fit, or is more than the provider accepts in one minute, nothing is sent.
4. Sends exactly one HTTP request. It never retries by itself.
5. Counts the usage that was reported, even if the reply is refused afterwards. Without
   usable numbers, the full reservation stays counted and is marked as an estimate. This
   includes failed, timed-out and interrupted requests.
6. Refuses a reply that reports a cost, and a reply from any model other than the one requested.
7. Refuses unfinished replies, unknown tools, and wrong or missing arguments. One wrong
   call refuses the whole reply. Nothing is guessed or corrected.

Tool definitions, tool names, call IDs and arguments with a credential are refused when they
are built. The values in an unchecked reply are hidden when it is printed, copied to a dict or
shown in a traceback with local values. If the user stops a request, it is recorded as
`interrupted` and the interruption goes on without its text.

Errors have a fixed message without any text from the provider, because that text can
repeat a key. `retry_once` says if one retry makes sense. The provider's suggested waiting
time is kept as it was given.

If a credential is split over the parts or tool results of one message, or found only behind
escapes, all of that text is hidden. A key split over tool arguments refuses the reply. The
search starts at every piece, and again after each of three rounds of decoding.

This finds split keys only partly. Known limits:

- a credential split over two separate messages, or with other text between its pieces;
- a split credential longer than 4,096 characters.

A complete key in one text is found as a whole word, also behind up to three rounds of JSON
escapes.

**Known limit.** Credentials are found only in the forms that the frozen patterns know. A key is found only as a
whole word: a letter, digit or underscore directly before or after it can hide it. Passwords
written in other forms, such as `api_key=` or `--password`, are missed. The Day 20 exact-value
search closes this only for the user's own configured keys.

This limit is older than this contract. It comes from the shared rules, which logs and reports
use too.

| What gets through | For which credentials | Example |
| --- | --- | --- |
| a letter, digit or underscore directly before a key | all nine key shapes | `my` + `gsk_...`, or directly after a color code |
| an underscore directly after a key | Groq, GitHub `ghp_`, AWS, Slack | `gsk_...` + `_log` |
| a letter or digit directly after a key | AWS | `AKIA...` + `suffix` |
| an accented or non-Latin letter directly after a key | all but OpenRouter | `gsk_...` + `é` |
| a password in another form | passwords and tokens | `api_key=`, `dbpassword=`, `passwords=`, `password_file=`, `--password `, `/token=` |

Tests named `test_known_limit_...` hold every row. A later improvement changes them on purpose.
A search inside words was tried and dropped, because it refused real package names.

**Rule for Days 20 to 22:** until the user has decided about the other password forms, send only
made-up text or our own approved test cases to a real AI provider.

Something harmless can still be taken for a credential. `possible_keys` in the record of each
request therefore lists the places, in this order and each once. A place has only fixed words
and numbers, never text from a request or reply. If one result holds a password, a neighbouring
result can be hidden, and listed, too.

| Field | Checked | If it matches | Place in `possible_keys` |
| --- | --- | --- | --- |
| Request: system text | yes | hidden | `system` |
| Request: user message | yes | hidden | `message 1` |
| Request: assistant text | yes, with the other texts of the message | hidden | `message 2 text 1` |
| Request: tool result | yes, with the other results of the message | hidden | `message 3 result 1` |
| Request: tool definitions; tool names, call IDs and arguments in the history | yes, when built | cannot be built | none, because there is no request yet; `PossibleKey.place` says where |
| Request: provider and model name | no; must be on the list of free models | - | - |
| Request: limits, timeout, tool choice, error flag | no; numbers and fixed words | - | - |
| Reply: model name | yes | reply refused, shown as `[unreadable]` | `reply model name` |
| Reply: text | yes, with the other texts of the reply | hidden | `reply text 1` |
| Reply: tool name | yes | reply refused as an unknown tool | `reply call 1 name` |
| Reply: call ID | yes | reply refused | `reply call 1 ID` |
| Reply: arguments | yes | reply refused | `reply call 1 arguments` |
| Reply: arguments of all calls | yes, for a split key | reply refused | `reply arguments of all calls together` |
| Reply: end reason, token counts | no; fixed words and numbers, anything else is never shown | - | - |
| Request and reply: provider-only data (`Opaque`) | **not for key shapes, on purpose**, so that it is never altered; it goes back only to its own provider and never shows in logs | - | - |

Known limit: if one call holds a complete key and other calls hold a split one, only the first
is listed. The reply is still refused.

A request that a limit or the model list refuses is not sent and has no record. Only the first
32 parts of a reply, and the allowed length of each field, are searched for places. A longer
reply is refused anyway.

The main protection is that our tools never handle keys. The search for the exact values of
the loaded keys is described below.

Known limit: if our own code builds a tool or a message with a credential in it, a traceback
that prints local values shows it, because the caller's own frame holds the text. The CLI never
prints local values, and a test keeps it that way.

The limit of tool calls is checked after a reply, so that request is counted although its
reply is not used. Adapters must turn empty provider data into `None`.

**Adapters must decode the body of a reply with `read_json`.** Ordinary decoders, also those
in the provider libraries, silently keep the last of two equal argument names. The shared
checks test this.

The estimate counts one token for two letters and one for every other byte, because a list
of version numbers can be split at every digit and dot. The live results below compare it with
real counts.

## The user's own keys (Day 20)

The only place for a key is the header of its own provider's request.

- **Key file.** The user names the file with a command. The place is never stored, and a file
  inside a repository is refused. Only `GOOGLE_API_KEY`, `GROQ_API_KEY` and `OPENROUTER_API_KEY` are
  read. The first two are always needed, the third only when OpenRouter is used. Every one that
  is in the file is loaded and searched for, whichever provider is used. A line that looks like a
  misspelled name, or that holds a recognisable key under another name or in a comment, is refused, and so are two keys on one line. The live script shows
  the names of the loaded and missing keys, and the numbers of other lines that were not read. Spaces,
  quotes, Windows line endings and a byte order mark are handled. An empty, short or very
  simple key is refused. The Groq line accepts only a key that starts with `gsk_`, the OpenRouter line
  only `sk-or-v1-`, and the Google
  line refuses the starts of other providers' keys. Messages name the setting, never a value or the path.
- **Search before sending.** `complete()` searches every text of the request, also
  provider-only data (which is never altered), and all texts together. The adapter searches
  the finished body again. A match refuses the whole request (`OwnKeyFound`, or `own_key`).
- **Search of replies.** The body and the kept headers are searched before anything is read
  from them, also for errors. A match gives `own_key` and nothing of the reply is kept.
- **After a refusal.** The error that `complete()` raises holds no part of the reply, also not through its
  traceback. The token numbers of a reply are searched for keys too, for all providers.
- **What is found.** All loaded keys, also inside words, with other signs or line breaks between the
  letters, behind three rounds of JSON escapes, percent-encoded or in base64. Any piece with 16
  letters and digits of a key is enough.
- **Known limit of the key file:** a Google key that starts with `AQ.` in a comment is not noticed. It
  is never sent as a key, but it is not searched for.
- **Two Google keys on one line** are refused, because a second `AIza` or `AQ.` cannot be part of the
  first key, except by a very unlikely chance.
- **Known limits of this search:** pieces shorter than 16 letters and digits with other text
  between them; a key written in another way, such as hexadecimal, reversed or in other
  letter case. Our tools never handle keys, so none of these can arise by themselves.

The model and the address of an adapter are fixed when it is made. An adapter also refuses another
model or a request above the limit of a minute by itself, for a caller that skips `complete()`.

`ai_http.py` sends one request with Python's own HTTPS client: fixed hosts, checked
certificates, no redirect, no proxy, no retry, 4 MiB and the time limit of the request. Only
the headers for limits and waiting are kept, because others can name the account.
`ai_settings.py` is the one place for hosts, models and free limits, with the date checked.

`scripts/run_ai_live.py` is the live test, and only the user runs it. It shows what it will
send, asks two questions for each provider, sends at most two made-up requests to each and never
retries. Its record in `docs/evidence/ai-live` has numbers and yes/no answers, but no text. The
file is created before the first request, so every attempt has a record, and an earlier record
is never replaced.

## Live results of 26 December 2026

The user ran the live test three times, each time with two made-up requests to each provider that
was built then. All 14 succeeded. The records are in `docs/evidence/ai-live`, and their hashes name the code that was used:

- `live-20261226T121111Z.json` used older code, from before the fixes of the Codex checks of Day 20.
- `live-20261226T141325Z.json` used the final product code of Day 20.
- `live-20261226T182231Z.json` used the final product code of Day 21, with all three providers.

| Point | Gemini | Groq | OpenRouter |
| --- | --- | --- | --- |
| Answering model | same name as requested | same name as requested | same name as requested, without a date |
| Call ID | given | given | given |
| Provider-only data | on the call, and on the final text | reasoning with the call, none with the final text | reasoning with the call and with the final text |
| Estimated and real input tokens, request 1, every run | 238 and 87 | 238 and 158 | 238 and **306** |
| Estimated and real input tokens, request 2, first run | 521 and 138 | 527 and 254 | not built |
| Estimated and real input tokens, request 2, second run | 516 and 138 | 446 and 223 | not built |
| Estimated and real input tokens, request 2, third run | 518 and 138 | 437 and 220 | 637 and 396 |
| Limits in the headers | none | 100 requests a day, 8,000 tokens a minute | none |

For Gemini and Groq the estimate was 1.5 to 3.8 times the real count. **For OpenRouter it was too low in
request 1** (238 for 306 real tokens). The reason is not known. The reservation also holds the
largest possible output, and the real count is recorded after the reply. So a job can pass its token
limit only a little. Look at this again on Day 22. OpenRouter reported no cost. Each run
made only one call for each provider, so this does not prove that call IDs never repeat. Two hours
after the first run, Groq again showed 99 requests left after one request.

## Checked against the official docs on 26 December 2026

| Point | Gemini (`generateContent`) | Groq (chat completions) | In the contract |
| --- | --- | --- | --- |
| Call ID | optional | shown in every example, not promised | created if missing, and marked `id_created` |
| Several calls | yes | the docs say no for `gpt-oss-120b` | a list, in order |
| Results | after all calls; matched by ID, or by name and order | matched by ID | all results at once, in the order of the calls |
| Arguments | JSON object | JSON text | both, checked in the same way |
| Provider-only data | `thoughtSignature` on a call or text part; with several calls only on the first | `reasoning` text on the message | `Opaque` on a call, a text part or the message |
| Output tokens | thinking is reported apart | the library's fields put reasoning inside the output | `output` always includes reasoning |
| Suggested wait | not in the docs; users report `RetryInfo.retryDelay`, such as `37s`, in the error body | `retry-after` header, in seconds | `parse_wait` reads both |

| HTTP status | Error type | One retry |
| --- | --- | --- |
| 400, 409, 413, 416, 422, 424, 501 | invalid request | no |
| 401, 403 | authentication | no |
| 402 | payment required | no |
| 404 | model unavailable | no |
| 408, 504, or no answer in time | timeout | yes |
| 429 | rate limited, or daily quota exhausted | yes, but not for a daily quota |
| 498 (Groq), 500, 502, 503 | unavailable | yes |

These come from the reply itself, not from a status: refused, truncated, invalid reply
(one retry) and model mismatch.

## What does not fit, or is not known

1. **Name of the answering model.** Gemini's docs do not say that `modelVersion` equals the
   requested name, and our earlier probes did not record it. If it differs, every Gemini
   reply is refused. In the live run of 26 December 2026 it was equal. Do not loosen the
   comparison without a decision.
2. **Going back to Gemini after Groq.** Calls made by Groq have no Gemini signature, and
   Gemini can refuse a history without one. Google documents a placeholder for this, as a
   last resort. Decide on Day 22. The contract never invents one.
3. **`generateContent` is now called the legacy API.** Google's current pages lead with the
   Interactions API, which puts signatures on separate thought steps. An empty text part
   with provider data can hold such a step in its place. Chosen on Day 20: `generateContent`,
   which the docs still call fully supported, without an end date.
4. **Daily quota.** Gemini uses 429 for a daily quota too, and users report a misleadingly
   short waiting time with it. The adapter must read the quota name and report
   `quota_exhausted`.
5. **Broken tool calls from Groq** come back as HTTP 400 with `failed_generation`. The
   adapter must report `invalid_reply`, not `invalid_request`.
6. **Failed tools.** Groq has no documented field for a failed tool. The adapter must say
   so in the content of the result.
7. **Unproven sums.** Groq's docs do not say that reasoning is part of the output tokens of
   chat completions. The larger sum is counted when the numbers disagree.
8. **Repeated call IDs.** A provider may not use an ID again within one job, because Groq
   matches results by ID only. Neither provider's docs promise this. If a live provider
   does repeat IDs, its reply is refused. Both gave IDs on Day 20, but with only one call each.
9. **Provider libraries decode the reply themselves**, so repeated argument names are lost
   before an adapter sees them. On Day 20, read the raw body or send plain HTTP requests.
10. **Credential patterns** are frozen and know only some key shapes. Adapters must therefore
   keep keys in `ApiKey` and never put them in a message.

## OpenRouter (Day 21)

`ai_openrouter.py` sends to one free model, `nvidia/nemotron-3.5-super-vl:free`, through one
company, NVIDIA. Checked against the docs and the public model list on 26 December 2026.

- **No cost.** Each request sets a highest price of zero, forbids other companies, names no
  second model, and switches off the plugins that an account can switch on for all requests
  (web search, shortening of the text, repair of the reply). A reply that reports any cost, or a
  cost that cannot be read as zero, also in any field of an error, gives
  `payment_required` and is not used. So does a 402 anywhere in an error. Only one of the
  user's own keys in the reply comes first (`own_key`), also without a retry. A reply without
  a cost field is accepted, because the first two rules already prevent a cost.
- **Exact name.** The public list also has the dated name `nvidia/nemotron-3.5-super-vl-20261015`.
  A reply with that name is refused. The live script then shows both names.
- **Only NVIDIA.** A reply or an error that names another company gives `model_mismatch`, without a
  retry. A reply without a company name is accepted, because the docs do not promise one.
- **Withdrawn model.** A free model can disappear at any time. The result is
  `model_unavailable`, never another model. This includes a 400 with the text "not a valid
  model", which is not in the docs. A 503 can mean that no company may answer, but also a short
  failure, so it stays `unavailable`.
- **Errors with HTTP 200** are treated like a reply with that status. An error without a readable
  status gives `invalid_reply`.
- **Several errors in one reply.** The statuses in all errors are read, also inside each other and in a
  text that is JSON as a whole, up to five rounds deep. A reply with more rounds, more than 1,000
  such texts or more than 262,144 letters in them is refused without a retry (`unknown`, if nothing
  more serious was found). A text that our strict reader refuses, such as one with a repeated name, stays
  unread. Fields such as `code`, `status`, `status_code`, `provider`,
  `provider_name` and any name with `cost` are known. A fact that is only written in a sentence, or
  under another name, is not found. The words of the model are never read as an error. The most
  serious one is reported: `payment_required`, `model_mismatch`, `model_unavailable`,
  `authentication`, `quota_exhausted`, `invalid_request`, `unknown`, and then those that can be tried again.
- **Tokens of a failed request** are counted if the reply reports them, also inside the error. Without
  usable numbers, the full reservation stays counted.
- **Known limit of these token numbers.** Reports at several places of one failed reply are not compared
  well. A top-level report is recorded as exact, although a nested one says more. Nested reports with
  equal numbers count as different if another field differs, such as `cost`, and then the
  reservation stays counted. We know of no documented reply with several reports.
- **Waiting.** A 429 has `X-RateLimit-Reset`, a moment in milliseconds. More than two minutes
  away means the daily quota.
- **Provider-only data** is both reasoning fields of the message, kept as JSON text and sent
  back unchanged.
- **What happens to the text.** The model's page says that NVIDIA logs the use for security and
  to improve its products and services, and asks for no confidential information or personal data.
  Use also means accepting NVIDIA's API trial terms. (Read on 26 December 2026.)
- **Privacy setting.** At openrouter.ai/settings/privacy, an account can forbid free models
  from companies that may train on the text. With that choice this model can be reported as
  missing. The user decides about this setting; the code never works around it.

## Limits for one job

The same limits apply to AI search and hybrid search: at most 8 requests, 30,000 tokens and
10 tool calls. A caller can set lower limits, but not higher ones. For 144 AI jobs that is at most **1,152 requests and 4.32 million tokens**.

- Gemini at 500 requests a day (checked again on 26 December) needs at least 3 days for that.
- Groq at 200,000 tokens a day covers 6 jobs a day at the limit, and at 100 requests a day 12
  jobs, so it is for failover only.
- A failed request without reported usage keeps its full reservation, so a few failures can
  use up a job. This is on purpose.

Check these limits against the free quotas again on Day 31.

## Before the first real call on Day 20

**Prove that each key cannot be charged.** An approved model name alone is not proof: the
same name can be billed on an account with billing enabled. The user checks each account
page and records that no billing or payment method is active, without keys or account IDs.
Without this proof, no call is made.

## Sources

- Gemini: [function calling](https://aistudio.google.com/docs/function-calling),
  [thought signatures](https://ai.google.dev/gemini-api/docs/generate-content/thought-signatures),
  [thinking](https://aistudio.google.com/docs/thinking),
  [errors](https://aistudio.google.com/docs/api-errors),
  [generateContent reference](https://aistudio.google.com/api-reference/generate-content),
  [order of results](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/thinking/thought-signatures)
- Groq: [tool use](https://console.groq.com/docs/tool-use),
  [errors](https://console.groq.com/docs/errors),
  [rate limits](https://console.groq.com/docs/rate-limits),
  [reasoning](https://console.groq.com/docs/reasoning),
  [API reference](https://console.groq.com/docs/api-reference)
- OpenRouter: [errors](https://openrouter.ai/docs/api/reference/errors-and-debugging),
  [limits](https://openrouter.ai/docs/api/reference/limits),
  [choice of company](https://openrouter.ai/docs/guides/routing/provider-selection),
  [the model](https://openrouter.ai/nvidia/nemotron-3.5-super-vl:free)
- User reports, not official: [waiting time](https://github.com/googleapis/js-genai/issues/2291),
  [daily quota](https://discuss.ai.google.dev/t/429-errors-despite-waiting-after-retrydelay/96899)
- Field names were also checked in the installed libraries: google-genai 3.9.0 and groq 1.7.0.
