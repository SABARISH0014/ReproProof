# Pilot of the three searches, 1 January 2027

The rules are in [comparison-protocol.md](comparison-protocol.md), the frozen files in [comparison-freeze.json](comparison-freeze.json).

## What this pilot is

- This is the pilot, not the final evaluation. It tests the method: the script, the counting and the tables. The final evaluation, with matched repeats, is on Days 59 to 65 and gets a protocol of its own.
- It has one round and few cases, so **it shows no winner**. The answers of the AI can differ each time, and one round cannot show how much.
- The 10 harder cases no longer count as unseen. Other held-out cases are chosen before Day 58.
- How many rounds the evaluation gets is decided before Day 58.
- The jobs ran through `scripts/run_comparison.py`. It uses the same job service, searches and validation as the command `reproproof repair`, but it is not that command, whose option `--case` does not accept the harder cases. The normal command can also switch the AI provider, and the comparison cannot. Runs of the normal command are separate evidence for gate G4 and never count here.

All 39 jobs (13 cases with 3 strategies) are final. Freeze `b513029d144c827e`, tag `p70-d31-freeze`. When the report was made, nothing had changed since the freeze.

## Results

**These numbers do not cover all 39 jobs.** They leave out the cases without a known repair in the public case files. The results of those cases stay private until the final evaluation. "These jobs" below means only the jobs in this summary.

| | rule | ai | hybrid |
|---|---|---|---|
| **Harder cases:** repaired | 7 of 7 | 6 of 7 | 7 of 7 |
| repaired within 1 / 2 / 4 / 8 tries | 2 / 4 / 6 / 7 | 2 / 4 / 5 / 6 | 2 / 4 / 5 / 7 |
| all tries | 21 | 21 | 22 |
| second checks | 7 | 6 | 7 |
| time, median / all (s) | 59.7 / 604.6 | 80.4 / 618.0 | 97.1 / 709.4 |
| AI requests / tokens | 0 / 0 | 28 / 21,804 | 11 / 9,609 |
| version distance, median (places) | 2 | 2 | 2 |
| **Easy cases** (used during development): repaired | 2 of 2 | 2 of 2 | 2 of 2 |
| all tries | 2 | 2 | 2 |
| time, all (s) | 44.0 | 41.8 | 38.5 |
| AI requests / tokens | 0 / 0 | 4 / 2,888 | 0 / 0 |
| **Control** (never in the repair rate) | compatible | compatible | compatible |

- In these jobs there were no repeats and no outages, and none was "unavailable", "stopped", "interrupted" or "excluded". No repair was marked, and none came from the older single-pass method, which would count as "not repaired by search".
- In these jobs one AI run reached a limit of the job, and no run fell under the rule for pip conflicts.
- In these jobs the computer never slept, and no oracle took too long, crashed or could not run.
- In these jobs no time was lost to dead IPv6. This is a lower bound, because nothing is noted if IPv4 failed too.
- In these jobs Google returned the name `gemini-3.5-flash-lite` in every run that asked the AI, and the runs started between 13:24 and 14:03 UTC on 1 January 2027. A provider can change a model behind the same name.

## How to read them

- Groups A and B mostly show differences in tries and time, not in the repair rate. The tables for the groups A, B and C and the number of group B cases with a similar cause exist, but stay private until the final evaluation.
- The easy cases were used during development.
- The hybrid search equals the rules for its first 3 tries.
- The idea for the sentence in the prompt that prefers near versions came from a run on ormsgpack, which is one of the cases.
- How the searches behave during outages was not part of the comparison.
- Nothing is claimed about repairs that depend on conflicts between lines of a project.

## Budget for the final evaluation

For 24 cases and 3 rounds: 216 jobs, and 144 of them can ask the AI.

| | Upper limit, without repeated jobs | If it went like these jobs |
|---|---|---|
| AI requests | 1,152, so 3 days at 492 a day | about 340, so 1 day |
| Tokens | 4,320,000 | about 275,000 |
| Time of the jobs | 36 hours | about 4.6 hours |

- **The upper limit does not include repeated jobs.** Each job may be repeated up to 2 times after an outage or a stop by hand. Checks and waiting also come on top of the time.
- The right column is probably too low. It comes from 9 Python cases that have a repair. Other ecosystems and cases without a repair can take longer.
- The free limits are checked again before the protocol of the final evaluation is frozen.
