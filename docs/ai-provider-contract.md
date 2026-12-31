# AI provider contract (Days 19 to 24)

`src/reproproof/ai_provider.py` is the one format for every AI provider. An adapter only
translates. All the rules are in `complete()`, so an adapter cannot skip them. Adapters
must pass `check_provider` in `tests/provider_kit.py`, which also compares the whole HTTP
request with what was asked. The Gemini and Groq adapters exist since Day 20, the
OpenRouter adapter since Day 21. Since Day 25 `repair --strategy ai` uses them.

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
   call refuses the whole reply, and so does the marker of hidden text in its arguments. Nothing is
   guessed or corrected.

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

### The rules only for AI text (Day 23)

`src/reproproof/ai_hiding.py` adds rules for text to and from an AI provider, and only for that. The frozen
patterns and the shared rules in `output_safety.py` are unchanged, because they also decide which
projects and reports are refused: the new rules would match 7 of 57 package descriptions (all code examples).

| Found only by the new rules | Examples |
| --- | --- |
| keys and passwords with a name in front | `api_key=`, `OPENAI_API_KEY=`, `"apiKey": "…"`, `passphrase=`, `MYSQL_PWD=`, `dbpassword=`, `accessToken:` |
| options with a space or in a printed list | `--password x`, `--api-key x`, `"--token", "x"` |
| other `Authorization` forms, also with an unknown scheme | `Authorization: token …`, `Authorization: ApiKey …`, `Authorization=Basic …` |
| PGP private key blocks | also without the END line, then to the end of the text |
| more key formats | plain `sk-`, `sk-svcacct-`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `ASIA`, PyPI, npm, Hugging Face, GitLab |
| the end of a long key or value | `gsk_…` + `_log`, `AKIA…` + `suffix`, `Bearer abc%def`, `password="a\"b"` |

- **What stays visible on purpose:** a value that is a version as a whole (`7.3`, not `7.3xK9bQ`), a number of
  at most three digits, Cargo's `{ version = "7" }` (also with simple
  `features`, `optional` and `default-features`, but no other field), and after a space the words `PASSWORD`, `PASSWD`, `PASSPHRASE`, `TOKEN`,
  `SECRET`, `KEY` and `API_KEY` in capitals.
- **Tool calls are never altered.** A credential in the arguments refuses the whole reply, also something harmless such
  as `api_key=api_key`. So does the marker `[redacted]`, which stands for hidden text, also in a call ID. A suggested fix can
  therefore never be one that was changed by hiding.
- **The retry gives a reason.** After an invalid reply, the one retry to the same provider adds one fixed sentence to the
  system text: the reply held something like a password or key, held the marker, or had a wrong form.
  It is added after hiding, so that hiding cannot remove it, and left out if it does not fit
  the limits or the text then holds one of the user's own keys. The refused value is never repeated. The next provider and the next question do not get the sentence.
- **Trial:** 0 wrong matches in 13 recorded logs and 12 CI logs. Of 378 lines with risky package
  names, 6 are hidden wrongly, such as `rpassword = "*"` and `rpassword: not found`. The shared rules already hide 22. A
  version range such as `rpassword = ">=7, <8"` and a path such as `PWD=/app` are hidden too.
- **A list, an object or a call is hidden as a whole,** also with others inside and over several lines. One that never
  closes is hidden to the end of its line. If a text has several hundred
  of those, fewer if it has many brackets, everything after them can be hidden.
- **All rules search the original text,** and everything that any of them finds is hidden. A new rule can therefore
  never cut a text so that an older rule misses the rest. The shared rules run one after another, and hiding one part can
  bring another credential to light. So everything that they hide step by step is hidden as well. A text
  split over several pieces is hidden as a whole if the shared rules by themselves would do that.
- **Speed:** every rule, also the older shared and frozen ones, needs less than 0.1 seconds for the longest allowed text.
  No existing rule was slow. The whole cleaning needs about one second for a hostile text of that length.
  Twice the text takes about twice the time. **Lists that never close are slower:** below 16,000 characters the time
  grows up to 3.5 times when the text doubles. Then the limit on the work stops this (0.2 seconds for
  16,000 characters, 0.45 for 256,000).

### The tools for the AI (Day 23, part 2)

`src/reproproof/ai_tools.py` holds five tools for one failed install. The agent of Day 24 offers only
`list_dependencies`, `list_versions` and `suggest_fix` (see "The agent" below).

| Tool | Result |
| --- | --- |
| `read_failure` | the last lines of the failed install log and its first errors, at most 3,500 characters |
| `read_target` | system, CPU and Python version from the probe |
| `list_dependencies` | the lines with a plain `==` pin that the failure names and that may be changed |
| `list_versions` | the part of the shared list for one of these packages: versions that install on the target, nearest first |
| `suggest_fix` | takes a package and a version, and collects a checked candidate |

- **No tool runs a command, opens an address, reads a file or changes the project.** Only the package index is asked, only for
  the packages that the failure names, once for each package and job (a temporary error is tried once more), and within one time limit.
- **A suggested fix is checked by the code of the rule-based search:** the same files, Python versions, withdrawn and
  pre-release versions, and requirements of other packages. The search loop still has to test it. Since Day 29 the AI
  may choose only from the shared list, which the rule-based search uses too: at most 18 versions in total, of the packages
  that the failure names.
- **First the original log is searched for the user's own keys,** with and without its color codes. The tools cannot be made without the
  loaded keys, and do not keep them. If a key is found, `OwnKeyFound` names only the place `log`, and the job must stop. The search
  before sending stays as a second check. This first search is needed because hiding and shortening can leave a piece of a key that is
  too short to find.
- **Then the log is handled in this order:** credentials are searched in the whole log, with its color codes and without them, and
  everything that either search finds is hidden. Color codes, control and invisible characters are removed. Then the log is cut to its last
  262,144 characters and shortened. A credential directly after a color code is found too.
  The tool accepts at most 524,289 bytes: two captured outputs of 262,144 bytes and the newline between them.
- **Color codes that stand in the log as text** (`\u001b[32m`, `\u{1b}[`, `\x1b[`, `\033[`, `\e[`, `^[[`, also with more backslashes) stay in the text. Three
  more searches run without them, and they can only hide more. The second one also leaves out long codes, titles of windows and links. The
  third one also knows titles and links that hold a backslash or `^`, such as a link to `C:\build`.
  A name or a key directly after a written code that has no end is found too.
- **If hiding fails,** the model gets only "The log could not be read safely." `hiding_error` holds the type of the error, not its message.
- **A printed tool result shows only its type and length.** Since Day 24 a printed
  `Request`, message, text part or tool call shows only its size too.
- **Where a log was cut, two more lines are dropped,** because the cut can fall inside a secret or its name. This happens after hiding, also
  if the start was already missing when the log reached the tool. A log that starts inside a key block is dropped up to its END line.
- **Every result passes the hiding rules,** also errors and what comes from the package index, and has at most 4,000 characters.
  `complete()` searches it again. Errors are fixed sentences. From the index only version numbers are shown.
- **A call that holds a credential or the marker of hidden text is refused again here,** although `complete()` already refuses it.
- **Size:** by our estimate the definitions need about 700 tokens, a full log extract 2,000, a full list of packages 2,700.

Known limits:

- **Text that was missing before the log reached the tool cannot help to find a secret.** The capture of a command keeps the last
  262,144 bytes of standard output and of standard error, each by itself. So the BEGIN line of a key, `api_key=[` or `password=` can be
  gone, and later values can stay visible. If the start of the second output is missing, that place is in the middle of the
  log, where no line is dropped. If the BEGIN line is in the log, everything after it is hidden, up to its END line or to the end.
- **The search joins both outputs and cuts them to 262,144 bytes before it reads them** (`_InstallLog` in `repair.py`). The tool must
  not get that shorter log. The agent of Day 24 sends no log text and only searches the log for own keys. Its caller must still pass the outputs
  from before this cut (Day 25).
- **A list that never closes** is hidden only to the end of its line, as in every other text.
- **A log that never held one of the user's own keys as a whole,** such as `gsk_abc***xyz` or a log whose start is missing: up to 15 letters and
  digits of the key can go through. From 16 on, the piece is found.
- **An own key in pieces of 12 or fewer characters, with other letters or digits between them,** such as a key that a table breaks over
  several rows. Both searches can miss it. The example and the measurements are in docs/decisions.md (Day 23, part 2).
- **Some rare invisible signs and color codes are not removed from a log,** such as U+FE0F, U+061C, `ESC # 8`, `#033[0m` or `\x9b0m`. A word such as
  `password` with one inside is not recognized, and its value stays visible.
- **A link to a Windows path from a program that writes the color code as text but leaves the backslashes of the path single.** `repr` and
  JSON double them. No real program that does this is known.
- **A link to a path or address that holds `^[` or `^G`,** such as a folder named `^[0m`, written as text. A key or a password that such
  links split can stay visible.
- **A key directly after a letter that is cut inside the escape of its first letters,** such as `ok\u00` and then `67sk_...`. Without a letter
  before it, it is found. The user's own keys are found in every case.
- **What the rules do not know in either form of the log stays visible,** for example in a broken web address, or after a name that
  follows another letter. Two made-up logs of this kind are tests.
- **Two credentials with only a color code between them:** a value with a space after an unquoted value, or a list directly after a quoted
  value, stays visible, as in every other text.
- **Time:** hiding a log stops after 10 seconds of processor time (`MAX_HIDING`). Then the model gets only the sentence for a failed hiding and nothing
  of the log, and `hiding_error` is `HidingTooSlow`. The step that is running ends first, so the slowest log found so far needed 12.9 seconds
  on the laptop, with other programs running. Ordinary pip logs of the full size needed 1.3 to 5.3 seconds. On a computer of half the speed
  such a log can be refused. Hiding happens at most once for each failed install, and the time limit is checked only before and after that. It is checked again after the last hiding
  of every result. If the time is over then, no tool returns any text, and an error report
  with local values holds nothing of the log.

The log is text from other programs and can hold instructions for the AI. The tool's description says
that it is only data, but that does not stop every model. Such text can at most lead to a wrong suggestion,
which is still checked and tested. The agent below never sends this text.

### The agent (Day 24)

`src/reproproof/ai_agent.py` asks the AI after each failed install. Since Day 25 a question also lists the failed attempts, with checked values only (decisions.md, Day 25). A provider gets:

| Part | Contents |
| --- | --- |
| System text | our fixed instructions |
| First message | the facts from `ai_facts.py`: kind and rule of the failure, how sure we are, whether the log was cut, wheels only or not, at most 8 packages with their pins, and system, CPU, Python, ABI and C library of the target. Since Day 29 also the shared list, with the same details as `list_versions` |
| Tool results | pins of the project, and version numbers that the package index lists and our own check accepts |

- **No text of the install log, no descriptions from the package index and no free text of our own.** A value that does not fit its format is left out, and
  the name of its field is recorded. A value that was not probed is "unknown".
- **Nothing is sent** if the failure names no package that may be changed, if every version of the shared list was tested, or if one of the user's own keys is in the log.
  The log of every failed install is searched, also of tested candidates.
- **A suggestion must name a version that an earlier message showed.** The conversation ends after a message with an accepted suggestion, or after 5 questions.
- **If the package index fails for one package,** suggestions for others are still tested. Without a repair the search then says that the index was not available, also if a limit was reached.
- **The record has no text of the conversation.** For each suggestion it holds the order, package, version, kind of file, whether the failure named the package, and
  whether the rule-based search could have tried it. Refused suggestions have the order and a fixed reason. A name that is no line of the project, or a
  version in a wrong form, is recorded as empty.
- **At most 2 suggestions of one answer are used** (Day 29). The prompt says so. More are ignored: they are searched for credentials, but do not count as tool calls. The record counts them in `ignored_suggestions`.
- **`--strategy ai` tests in the order of the AI,** the newest answer first (Day 29). The hybrid search sorts the suggestions by its own cost. A suggestion in a reply that was refused or came too
  late keeps its place in the order, without package and version. `RequestRecord.called` holds the names of our own tools that a reply called.

### Known limits

A credential is found only in a form that the rules know.

| What still gets through to an AI provider | Example |
| --- | --- |
| a letter, digit or underscore directly before one of the nine older key shapes | `my` + `gsk_...`, or directly after a color code (not in the log extract, see above) |
| a letter or digit directly before one of the newer key shapes | `my` + `gho_...` |
| other password forms | `password_file=`, `jwttoken=`, `/token=`, `-p x`, "password is x", `Cookie: session=` |
| a password with `/` in a web address | `https://user:a/b@host` |
| in a web address, the part of a password after an `@` if a backslash, or two signs such as `,;` or `,!`, follow later | `https://user:a@b,,c@host` leaves `b,,c@host` |
| a value that could be a version, or has at most three digits | `api_key=1.2.3`, `dbpassword=123` |
| a real password that is one of the seven words above | `--password SECRET` |
| the part of an unquoted value after a space, `,`, `;` or `}` | `api_key=ab,cd` leaves `,cd` |
| a short word without a digit after an unknown `Authorization` scheme | `Authorization: Custom hunt` leaves `hunt` |
| a value on another line than the first one, unless it is a closed list or object | `api_key = """a`, or `api_key=[` that never closes, and the rest on the next lines. A list also counts as not closed if a bracket inside it never closes: `api_key=[ x (` |
| a value that starts with `-` after an option, a name with something after it, or `==` | `--password -x`, `password2=`, `API_KEY_1=`, `config["password"] =`, `api.key=`, `api_key==x` |
| a list of more than 20,000 letters, a list after `Authorization`, or one directly after a quoted value | `"Authorization": ["token x"]`, `api_key="x"["a", "b"]` |
| an allowed word or version with one quote too many | `--password SECRET"`, `api_key=7.3"` |
| a Cargo object that names a field twice; only versions, `true`, `false` and simple feature names can show | `api_key={version="7",optional=true,optional=false}` |
| a list with a closing bracket in a comment | `api_key=[ # note ]` and the value on the next line |
| a list in TOML or YAML where a text ends with a backslash before a single quote, and a later text holds a bracket | `api_key=['C:\', 'a]b', 'x']` |
| SSH2 and PuTTY private key files | `---- BEGIN SSH2 ...`, `PuTTY-User-Key-File-3` |
| the rest of a key block whose BEGIN line is in another message | two separate messages |
| a password that is split over several tool arguments; only keys are searched for there | `api_key=` in one, the value in the next |

**Too much is hidden here.** Parsers write `SyntaxError: Unexpected token: (`. To the rules this looks like the start of a
list. If a closing bracket of the same kind follows later, all lines up to it are hidden, also a line such as
`ERROR: build failed`. An exception for these words was built and removed again, because it showed values and was
slow. The 13 recorded logs and 12 CI logs keep all their error lines.

**Too much is hidden after a password in a web address too.** A password can hold an `@`, so everything up to the last `@` goes. These rare
forms lose their host: `https://u:x@host?mail=me@mail.org`, `https://u:x@host#me@v1`, `ssh://git@host:repo.git@v1.0`,
`docker://user@reg:5000@sha256:ab`, and also `https://u:x@host,me@mail.org` without a space after the comma, or with another sign such as `)` or `;` there. An address
without a login stays as it is if no `@` comes before its first `/`, such as `git+https://host/project.git@v1.0`. Otherwise the shared rule already hides
it up to the first `@`, and the rule for AI text up to the last one in a query, a fragment or a list with commas:
`https://host?to=a@one&cc=b@two` leaves only `two`. No password is shown. A long name that starts with `sk-admin-` or `sk-svcacct-` and holds a capital letter
and a digit is taken for an OpenAI key.

**The same gap is open in our own logs and reports.** They use the shared rule, which leaves `b@host` of `https://user:a@b@host`. A task
before Day 53 closes it (STATE.md).

**Known gap in our own logs, reports and projects.** They use only the shared rules and the frozen patterns. So
`api_key=...` and every other form in the first table above can appear in a report or a log,
and does not stop a project from being accepted. The user decided on 27 December 2026 to leave this as it is.

Tests named `test_known_limit_...` hold most rows. A later improvement changes them on purpose.
A search inside words was tried and dropped, because it refused real package names.

**Rule, also after Day 23:** until the user decides otherwise, send only made-up text or our own approved
test cases to a real AI provider.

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

The main protection is that our tools never keep or show keys. `AiTools` receives the loaded keys only to search the log. The search for the exact values of
the loaded keys is described below.

Known limit: if our own code builds a tool or a message with a credential in it, a traceback
that prints local values shows it, because the caller's own frame holds the text. The CLI never
prints local values, and a test keeps it that way.

A tool can say how many of its calls are used in one reply (`Tool.per_reply`). The others are left out before the calls and the parts are counted.
The limit of tool calls is checked after a reply, so that request is counted although its
reply is not used. Adapters must turn empty provider data into `None`.

**Adapters must decode the body of a reply with `read_json`.** Ordinary decoders, also those
in the provider libraries, silently keep the last of two equal argument names. The shared
checks test this.

The estimate counts one token for two letters and one for every other byte, because a list
of version numbers can be split at every digit and dot. The live results below compare it with
real counts.

## The user's own keys (Day 20)

The only place for a key is the header of its own provider's request. A key that equals a part of any
other line before the body, such as the address or the length, is refused before sending. The error names
only the place: `request headers` or `request body`.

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
  letter case. Our tools never write a key, so none of these can arise by themselves.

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
limit only a little. Since Day 22, OpenRouter's estimate has an addition (see below). OpenRouter reported no cost. Each run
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
| 200, but fewer bytes than the announced length (since Day 30) | unavailable | yes |

These come from the reply itself, not from a status: refused, truncated, invalid reply
(one retry) and model mismatch.

## What does not fit, or is not known

1. **Name of the answering model.** Gemini's docs do not say that `modelVersion` equals the
   requested name, and our earlier probes did not record it. If it differs, every Gemini
   reply is refused. In the live run of 26 December 2026 it was equal. Do not loosen the
   comparison without a decision.
2. **Going back to Gemini after Groq.** Calls made by Groq have no Gemini signature, and
   Gemini can refuse a history without one. Google documents a placeholder for this, as a
   last resort. Decided on Day 22: a job never goes back to a provider that it has left, so
   no placeholder is needed.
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

## Waiting, one retry and switching (Day 22)

`ai_failover.py` asks the providers in a fixed order: Gemini, Groq, OpenRouter. Only providers with a
key, and that the caller allows, are used. `AiJob.ask()` returns a checked reply or an `Ending`. An
ending is final for the job.

| Problem | What happens |
| --- | --- |
| rate limited, unavailable, timeout | wait, one retry, then the next provider |
| invalid reply | one retry without a wait, with a short reason (Day 23), then the next provider |
| daily quota exhausted, authentication, model unavailable | the next provider at once |
| request too large for one minute at this provider | the next provider; nothing was sent |
| payment required | the job stops, and no job of this run sends another request to any provider |
| own key | the job stops, and no later job of this run asks this provider |
| model mismatch, invalid request, refused, truncated, unknown | the job stops |
| requests, tokens, tool calls or time of the job used up | the job ends (`budget_used_up`) |
| no provider left | `ai_unavailable`, with the reason for each provider |

- **Two modes.** `switching` is for normal use. `fixed_model` is for the research comparison: it takes
  one provider only, so a switch is impossible. It gives `ai_unavailable` if its retry fails too.
- **Wrong answer or outage** (Day 30): `wrong_answer` tells them apart by the reason of the ending. `invalid_reply`, `refused` and
  `truncated` are the work of the model, everything else is not. `comparison` does not show this. `truncated` means that the model
  itself stopped at its output limit, never that the connection cut the reply.
- **IPv6 and IPv4 take turns** (Day 30) while the connection is opened, at most 5 seconds for each address. Nothing is sent before
  TLS is ready, and a request that was sent is not sent again here. Only the one retry above sends a new one.
- **Waiting.** The provider's suggested time, or 2 seconds. A wait above 60 seconds, or one that leaves
  the job less than 1 second, is not waited for. The timeout of each request is at most the time that
  the job has left. This and the circuit breaker are checked once more directly before the HTTP request. A
  request that is held back there is neither sent nor counted.
- **Late or too large.** A reply that arrives after the job's time, or whose reported tokens bring the job above
  its limit, is not used. Its usage stays counted, and the job ends with `budget_used_up`.
- **The job's own limits are no outage.** The job ends with `budget_used_up`, and is counted in the comparison, in
  these cases: a request without any answer uses up the job's time; the tokens reported with a failure
  bring the job above its limit; or only the job's time, requests or tokens prevent the one retry, and no
  provider follows. A suggested wait above 60 seconds is an outage, however little time is left.
- **A payment demand comes first.** It counts as soon as the status 402 arrives. The rest of the reply is not read,
  so it can be missing, cut off or unreadable, and the full reservation stays counted. From then on no job of
  this run sends a request to any provider, except for the known limits below. In the switching mode, each job ends with `payment_required`,
  whichever job received the demand, and no other failure or limit replaces that reason. A good reply that was already on its way
  is still used, and the next question stops. In the fixed-model mode, a demand to another job that is known
  before sending gives `ai_unavailable` with that reason.
- **Other errors without the rest** are not treated in this way. The status of a 401, 403 or 404 is used only if
  the reply can be read to its end. This is the same for all three providers:

  | What is missing after 401, 403 or 404 | Counts as | Then |
  | --- | --- | --- |
  | the rest never comes | `timeout` | one retry, then the next provider |
  | the connection breaks | `unavailable` | one retry, then the next provider |
  | the connection is closed in the middle of a body that was not sent in chunks | `authentication` (401, 403) or `model_unavailable` (404) | the next provider at once |
  | the connection is closed in the middle of a body that was sent in chunks | `unavailable` | one retry, then the next provider |

- **A guard of the caller** (`Request.guard`) still counts. If it raises an error, or returns anything but a number
  above zero, nothing is sent or counted, and the job ends with `held_back_by_caller`. Only a payment demand
  comes before that. The guard is not asked again, and the circuit breaker does not change.
- **One retry for each provider and question,** and only if the job would then still have the requests and tokens for one
  request to the next usable provider. Without a next provider, only the job's own budget counts. A
  timeout keeps its full reservation.
- **Before each provider is asked,** the whole conversation is searched for the user's own keys, and
  the request is compared with the provider's tokens per minute. Data that belongs to another
  provider is not sent.
- **Circuit breaker.** One `Breaker` in memory is shared by all jobs of one run of the program. After
  a spent daily quota, a rejected key or a withdrawn model, the provider is skipped for the rest of the
  run. After `rate_limited` or `unavailable` it is skipped until its waiting time has passed. In the
  fixed-model mode a skip gives `ai_unavailable`, also a short one. Every skip is recorded.
- **Record.** `AiJob.record()` has the mode, the providers that were tried, each step with its reason,
  the model of the final answer and the usage. `comparison` is `counted`, `unavailable`, `stopped`,
  `interrupted` or, for every job in the switching mode, `excluded`. Day 31 must report all of them.
  It holds no text, call ID or key.
- **OpenRouter's estimate** has 200 tokens or one tenth added, whichever is more. `above_estimate`
  says for every provider when the real input was still larger.
- **Switching sends the whole conversation to another company.** So only made-up text or approved test
  cases may be used until the user has decided how to warn about Google and NVIDIA.

Known limits:

- The breaker forgets everything when the program ends, and daily requests are not counted between runs. A
  spent daily quota is noticed only from the provider's reply.
- A job does not wait for a busy provider that another job has just used. It skips it, and does not come
  back to it later.
- With parallel jobs, a busy notice from another job during a wait does not hold back this job's one
  retry. A spent quota, a rejected key, a withdrawn model or a payment demand does.
- A request that is already on its way cannot be called back when another job learns of a payment demand.
- A payment demand that arrives only after our own timeout is not seen.
- **With parallel jobs, a payment demand during another job's connection is noticed too late.** The last check is
  before the connection is made. If the demand arrives after it, that job still sends its request. This normally
  takes less than a second, but can take up to the timeout of the request. A second check after the
  connection would leave only the moment before the first byte. Until it is built, AI jobs must run one at a time.
- **A 402 whose first line is itself cut off is not seen,** for example `HTTP/1.1 402 Payment` and then a timeout or a
  broken connection. The job then retries and switches.
- A request that the provider received before a timeout can be answered twice, once for the retry. Both
  are counted. No tool runs twice, because only an accepted reply is returned.

`scripts/run_ai_failover_live.py` tests this with at most four real requests in two rounds. The failures
between the two providers of a round are simulated on this computer, and marked so in the record. A request that the script holds back after
a real failure is marked `not_sent`.

The live run of 26 December 2026 (UTC) passed. The user ran it, and the record is
`docs/evidence/ai-live/failover-20261226T202552Z.json`. It holds the hashes of the final product code of Day 22.

| Point | Round 1 | Round 2 |
| --- | --- | --- |
| Providers | Gemini, then Groq | Groq, then OpenRouter |
| Simulated failure of the first one | rate limit, twice | timeout, twice |
| Real requests | 1 and 1 | 1 and 1 |
| Tool calls counted | 1 | 1 |
| Model of the final answer | `openai/gpt-oss-120b` | `nvidia/nemotron-3.5-super-vl:free` |
| Estimated and real input tokens, first provider | 238 and 87 | 238 and 158 |
| Estimated and real input tokens, second provider | 373 and 201 | 591 and 364 |

So each provider went on with a tool call that another company's model had made. No input was above its estimate.
Not proven by this run: how the providers' own rate limits, timeouts and payment demands look.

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
