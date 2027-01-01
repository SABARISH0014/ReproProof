# Protocol of the comparison: pilot on Days 30 and 31

**Status: version 1 of 1 January 2027. No comparison job had run when this text was finished.** `freeze` saves the hash of this file. After that, a change of this file means a new version and a new start.

The three searches are `rule` (RADRS-R), `ai` (RADRS-A) and `hybrid` (RADRS-H). The rules were decided in `docs/decisions.md`, "Day 30", part 1, 2a and 2b.

## 1. What this pilot is

- **It is the pilot, not the final evaluation.** It tests the method: the script, the counting and the tables. The final evaluation, with matched repeats, is on Days 59 to 65 and gets a protocol of its own.
- It has one round and few cases, so it shows no winner. The answers of the AI can differ each time, and one round cannot show how much.
- After the pilot the 10 harder cases no longer count as unseen. Other held-out cases are chosen before Day 58.
- How many rounds the evaluation gets is decided after the pilot, before Day 58.
- The jobs run through `scripts/run_comparison.py`. It uses the same job service, searches and validation as the command `reproproof repair`, but it is not that command, whose option `--case` does not accept the harder cases. The normal command can also switch the AI provider, and the comparison cannot. Runs of the normal command are separate evidence for gate G4 and never count here.

## 2. Cases and jobs

- 13 cases: the 10 harder ones, `py-psutil-arm64-repair` and `py-ormsgpack-arm64-repair` (easy, listed separately), and `py-orjson-ppc64le-compatible` as the control.
- 13 cases with 3 strategies are 39 jobs. 24 of them can ask the AI, because the control sends no request.
- **Order:** `freeze` draws the order of the cases with a saved start number. The three jobs of a case run directly after each other.
- **Order inside a case:** all six possible orders in turn. In the 10 harder cases `rule` is first 4 times, `ai` and `hybrid` 3 times each. In all 13 cases it is 5, 4 and 4. The place of each job is saved, and the report shows the times by place.
- One job has 600 seconds. One step has 120 seconds in the harder cases and in the control, and 60 in the easy ones.
- One job sends at most 8 AI requests and uses at most 30,000 tokens. It makes the same number of tries at most, whatever the strategy.
- One job runs at a time. Before each one, the connection, Docker, the power supply and the frozen files are checked, and no container of ours may be left. If something is wrong, the job does not start and nothing is counted.

## 3. The same start for every strategy

| What | How |
|---|---|
| Files of the case, oracle, limits, index data | the same files, compared with their hashes before each job |
| Downloads of pip | no cache, and a new container for each try that is removed afterwards |
| Docker images | the same two pinned images. Nothing is built or pulled. The check before each job starts both |
| Answers of the package index | kept only inside one job. All jobs read the same saved index data |
| API keys | loaded for all three, so that each search looks for them in the same way. `rule` sends no request |

**Outside our control:** what Windows, Docker and the servers of PyPI keep in memory, and whether Gemini keeps a repeated prompt for a short time. This can change times a little, not whether a repair is found.

## 4. The model

- `ai` and `hybrid` use one fixed model, without a switch. The freeze file names it. A report with another mode, provider or model is refused and stops the comparison.
- The model must pass a test first: at least 19 usable answers to 20 made-up tasks. Fixed order: Gemini 3.5 Flash Lite, Gemini 3.1 Flash Lite, Groq gpt-oss-120b. The limits must allow the pilot in at most 2 days, with at most 1 minute of waiting in a job. Groq does not pass this today.
- If a Gemini model fails, the test is repeated once, at least an hour later. If no model passes, the comparison waits. The rule is never loosened.
- If the model fails during the comparison, the batch stops. If it still fails after 3 days, the user decides.

**Budget** (free limits of Gemini 3.5 Flash Lite that the user read on the provider's page on 1 January 2027. They are the same as on 26 December 2026, the date in the code. The limits of Gemini 3.1 Flash Lite are the same numbers, read on 11 December 2026. The freeze file names the date in the code for the chosen model.)

| | One job | Pilot, 24 AI jobs | With all repeats (72 runs) | Free limit |
|---|---|---|---|---|
| Requests, at most | 8 | 192 | 576 | 500 a day, 15 a minute |
| Tokens, at most | 30,000 | 720,000 | 2,160,000 | 250,000 a minute, no daily limit shown |
| Days needed for the requests | - | 1 | 2 | 492 requests can be used before a job must wait |

The model test needs 20 requests, or 40 if it is repeated, and the trial at most 32. The 39 jobs of one round take at most 6.5 hours together (39 times 10 minutes). The checks between the jobs, cleaning up, waiting for free requests, and jobs that start again come on top.

**Counting requests:** every request is saved before it is sent. The last 24 hours count. At the start of a session the user types the number of the provider's page, and the higher number is used. An AI job starts only if 8 requests are left for the day and at most 7 were sent in the last 60 seconds. Before the first AI job of a case there must be enough for all its AI jobs.

## 5. What each ending means

These rules are the same for `rule`, `ai` and `hybrid`. **Only a recorded outage, a stop by hand or a serious stop is a reason for a repeat, never the result.**

| Ending | What happens |
|---|---|
| **429, too many requests in a minute** | The job waits as long as the provider says and asks once more. The second request counts, and the waiting is part of the job's time. Works then: nothing special. Fails again, or a wait of more than 60 seconds: **outage** |
| **429, the limit of the day is empty** | **No outage and no repeat.** The run stays saved. The script waits until enough requests are free, and the job starts again from the beginning |
| **5xx, server error** | One more try after 2 seconds, or as long as the provider says. Fails again, or a wait of more than 60 seconds: **outage**. Exception: a 501 ("not implemented") counts as a 400, because a second try cannot help |
| **Timeout of the provider** (60 seconds, 408 or 504) | One more try after 2 seconds, or as long as the provider says. Fails again, or a wait of more than 60 seconds: **outage**. If the job's own time ran out, it is a real result |
| The connection cut off a reply | like a server error, never a cut-off answer of the model |
| The job had no time, requests or tokens left for the second try | a real result, because the limit of the job ended it |
| Docker failed, the package index was lost, or pip waited too long for the network, also in only one try | outage |
| The oracle reported "infrastructure error" | outage |
| A step or the oracle took too long, crashed, was killed or ran out of memory | The connection and Docker are checked directly after the job. Check passed: a failed try. Check failed: outage |
| **The computer slept during the job** | outage, also if a repair was found |
| **The job has no saved end** (crash, power failure) | outage. After an `ai` or `hybrid` job the user must first look at the page of the provider, because an answer may be lost. Without a yes nothing starts |
| **Stopped by hand** | saved, uses up a repeat, and needs a written reason |
| The job's own time, tries, requests or tokens were used up | a real result |
| Wrong form twice, refused, or stopped at the model's output limit | a real result, the work of the model. In `hybrid` the rules go on |
| Saved index data is missing | a real result, listed separately |
| Payment demand, wrong model or one of the user's own keys | The whole comparison stops. The job is final and never counts as repaired. An own key in the project stops all three strategies. For an own key in the output of an install see the end of this section |
| Refused login, unknown error, 404 or 400 | The whole comparison stops, and the user decides. See section 6 |

- A payment demand, a wrong model, an own key and the other serious answers are saved in three places: at once, in the report and at the end of the job. If the places disagree, the most serious answer counts, and an unreadable file never hides what another one says. If saving fails while the program still runs, it shows the answer and stops the whole batch. Only if none of the three was saved, for example after a crash directly after the answer, the job counts as one without a saved end.
- **At most 2 repeats for each job, for all reasons together.** A repeat comes after all other jobs of the batch and after a new check. Two outages directly after each other end the batch.
- **The last run counts, not the best one.** All runs stay saved and are reported.
- If several things happened in one run, this order decides: payment demand, wrong model or own key; other serious stops; no saved end; stopped by hand; empty daily limit; outage.
- **The last allowed run had an outage:** without a repair the job is not repaired and listed separately. With a verified repair it counts as repaired, is marked, and is left out of the comparison of tries and time.
- **A wrong answer of the model and still a verified repair:** repaired and marked. Its tries and time count. For `hybrid` the report says who suggested the version.
- **Sleep:** the script asks Windows not to sleep while it runs, and a job starts only with the power supply connected. A closed lid can still put the computer to sleep. The script then notices it by two clocks of the system and by a thread that wakes up every second.

**An own key in the output of an install.** `ai` and `hybrid` search the output of every install for the user's own keys. If one is found, the job is a final stop, also if `logs.txt` could not be written or if the user pressed Ctrl-C after the key was noted. `rule` sends nothing and does not search for them.

**Known limit:** if no report was saved, or if Ctrl-C came in the short moment before the key was noted, nobody knows about the key, and the job can run again. The key is not sent, because the job ends before the next request.

**The check of the user:** if `logs.txt` is missing or incomplete, or if Ctrl-C was pressed during an `ai` or `hybrid` job, the user checks for an own key before writing a reason to run the job again.

1. Run this command. It prints only the names of files, never a line of them, and the program has already hidden every key in these files:
   `gci "$HOME\reproproof-comparison" -r -inc report.json,logs.txt | sls "own API keys was found|held an API key" -List | select -exp Path`
2. **The files of this run are named:** do not write a reason. The job must not run again before the source of the key is known.
3. **They are not named, or the run has no such files:** this is no proof, because the output may never have been saved. Look at the provider's page for a warning about the key. If there is none, the reason may be written, and it says that this check was made. The next run searches every output again before it sends anything.

The report names these runs, with two rare exceptions: Ctrl-C during another serious stop, such as a refused login, and a `logs.txt` that was cut exactly at the end of a line. So the user makes this check also if the report names no run.

## 6. When something changes after the first job

| What changed | What starts again |
|---|---|
| code, prompt, script, limits, cases, protocol, images, or the versions of Docker or Python | **all 39 jobs** |
| only the model | **all `ai` and `hybrid` jobs.** The `rule` jobs stay, because they ask no model. The order stays |
| nothing | after a refused login, an unknown error, a 404 or a 400, **only this job**. It uses up a repeat |

- Before each job the script compares all frozen files. If one differs, nothing starts. Between the freeze and the jobs only the freeze file and other texts in `docs/` may change.
- Every restart needs a written reason, and the private file shows all of them. The open report says what had changed. **The old results stay saved, are named in the report and count for nothing.**
- While nothing has changed, a new freeze is refused. The model can be given up only while jobs are missing, and with a written reason. Whoever does it may already have seen the reports of single jobs. So this is allowed only if the model does not work any more, never because of a result.

## 7. What is reported

- **Repair rate** as "5 of 7": verified by the oracle in both clean runs. Also without the marked repairs. Until the final evaluation, a private file holds the rates with and without the cases that only a version of the places 9 to 18 repairs, the tables for the groups A, B and C, how many cases of group B share a similar cause, and everything about the cases without a repair in the public case files. The open report says that it leaves out some cases and that the private file has the full numbers. It does not say which cases, or how many. One repair of such a case would tell what the measuring found.
- Repairs within 1, 2, 4 and 8 tries, all tries, and second checks separately.
- Median and total time, with waiting and AI requests separately, and the times by the place of a job in its case.
- Requests and tokens, also of failed requests, for the last runs and again for all runs. Estimated tokens are marked.
- **Version distance** as places in the list of installable versions (the nearest is 1) and as major, minor or patch. With several packages each distance is listed, and the largest counts.
- Tries, time and distance for all jobs, and again only for the cases that all three strategies repaired.
- **Every failure caused by a provider, the network, Docker or the computer,** in a table of its own with its cause: repeated runs, runs that were final because no repeat was left, and serious stops. Also the rounds before a restart, with every job and its ending, read with the cases as they were frozen then.
- **Slow cases** of the measuring by name and how their jobs ended, in the private file. A verified repair that neither the case files nor the measuring knew is named there as well.
- For each strategy: crashes, steps without enough memory, timeouts of steps and of the oracle, runs under the rule for pip conflicts, and how often and how long dead IPv6 cost time.
- **Saved facts about the runs, for each strategy:** in how many runs the computer slept, and in how many an oracle took too long, crashed or could not run, also if the run was cancelled, paused or stopped. Also the names of the model that Google returned, and when the first and the last run started (UTC). These numbers count runs, not jobs, because one job can have more than one run. A 0 is shown only if the runs saved it. Otherwise the table says "unknown" and in how many runs.
- Repairs of the older single-pass method count as "not repaired by search". The control never counts in the repair rate, but a false repair of it is reported.
- **What the user writes** (decisions, reasons) can hold anything, so only the private file shows it.
- **Nothing is reported before all jobs are final,** so that no early result can influence anything.

**The report and the summary in the repository together must say:** the text of section 1; groups A and B mostly show tries and time; the easy cases were used during development; the hybrid search equals the rules for its first 3 tries; the idea for the sentence in the prompt came from a run on ormsgpack, which is one of the cases; the behaviour during outages was not compared; the name of the model that Google returned and the dates of the runs, because the provider can change a model behind the same name; no claim about conflicts between lines of a project. `report.md` holds only a part of section 1, so the summary in the repository says all of this. It also says that the tables for the groups A, B and C and the number of group B cases with a similar cause exist, but stay private until the final evaluation.

## 8. Known limits

**That could affect only `ai` and `hybrid`,** because only they ask the model:

- Requests from elsewhere count only if the user types them in.
- If the clock is set forward, old requests are forgotten too early.
- Only the first address of each kind of the provider is checked.
- The model test has no longer conversations with tool results.
- The provider can change a model behind the same name.

**That can hit a strategy with more tries or longer jobs more often,** although the rules are the same for all three:

- A short network failure that is over before the check after the job counts as a failed try. So does a short failure of Docker that looks like a crash.
- If the oracle is stopped, or takes too long, the whole search ends.
- An oracle that lost the package index reports an "infrastructure error" and is an outage, also if something else was the cause.
- A closed lid or an empty battery.
- The caches outside our control.

The report shows how often each of these could have applied, if the program can recognise it.

**The trial:** a job that is stopped by the empty daily limit still counts with its requests. If the 32 requests are used up like this, the trial cannot be finished.

**That is the same for all three:** a container without enough memory is listed as "crashed", unless its output says more. Package files are not saved, so a file that is removed from the package index can change a result.

## 9. Before the freeze

1. The user repeats the measuring of the harder cases. It must be the same as before.
2. The user makes the list of the cases that only a version of the places 9 to 18 repairs.
3. The user reads the free limits again.
4. `check`, `first-error` and `model-test` must pass. `first-error` must have tested exactly the files that are frozen.
5. **The trial** (`run --trial`) with the two easy cases and the control: 9 jobs. A job does not start if it could go past 32 requests. It repeats nothing and is never counted. Its results change neither the prompt nor the ranking nor a limit. Only real errors of the script are fixed.
6. `freeze`, then the commit and the tag of this protocol and the freeze file.

The freeze saves the hashes of the code, the prompt, this protocol, the cases, the limits and the index data, and also the settings of the model, the order of the jobs, the pinned images, and the versions of Docker, Python and the main packages. The limits files are published only after the final evaluation.
