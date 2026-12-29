# Harder Python cases: selection rule and candidates

**Status: approved by the user on 29 December 2026, with conditions (`docs/decisions.md`, "Harder Python cases").** The groups of the single cases, the
measured results, the fixes and the reasons for each choice are in a private folder outside the repository, because the searches must never see them.

No search (rules, AI or hybrid) was run on any case.

## 1. Selection rule

### Which failures can be used

A candidate must meet all of these:

1. **Real failure.** A public report shows that this exact pin, or this package on this target, does not install. The link is recorded.
2. **Same target for all:** Python 3.12.16, `linux/arm64`, the image that is already pinned, and wheels only. It runs natively here.
3. **The first install fails and names a pinned line of `requirements.txt`.** Otherwise no search can start.
4. **Only `requirements.txt` may be changed.**
5. **It fits the limits** of 512 MB for the installed files and 600 seconds for a job, by the two rules below. This is measured before the freeze.

### Groups and numbers

"Nearest version" means the nearest one with a usable wheel: first by major number, then minor, then patch.

| Group | Meaning | New cases | Already there | Total |
| --- | --- | --- | --- | --- |
| A | The nearest version works | 2 | 3 | 5 |
| B | The nearest version installs but the program fails; one of the next 7 works | 5 | 0 | 5 |
| C | No version works | 3 | 1 | 4 |

- **Group B:** at least 2 cases where the 2nd or 3rd version is the first that works, and at least 2 where it is the 4th to 8th.
- **Group B:** at most 4 of the 5 may have the same cause.
- **Group C:** at least 1 case where versions install but none works, and at least 1 where no wheel exists at all.

### Order of choice

1. Candidates with public reports for both parts come first: the pin fails, and the nearest version fails.
2. After that, by package name in alphabetical order.
3. Gaps are filled from the reserves of the group, in an order that was fixed before measuring.
4. A case is dropped only **before** the freeze, and only by the two rules below. Each one is recorded with its reason.

### When a case is dropped (fixed before measuring)

- **Too slow:** the first install, one try of a working version and its second check together take more than 600 seconds. Without a working
  version, the first install and one try count.
  *Reason:* such a case has no chance, whatever a search does. If a search tries too many versions and runs out of time on a case that is kept,
  that is a real result.
- **Too big:** a version that runs out of memory counts as a failed version. The case is dropped only if the original pin cannot be measured because
  of memory, or if no version works and at least one failed only because of memory.
  *Reason:* the searches have the same memory limit, so for them such a version fails too. But "no repair exists" must not be a result of our
  memory limit.

How the script applies this: "memory" is the 512 MB for files and the 2 GB of the container. Each version runs twice, and these two runs are the try
and the second check. If several versions work, the fastest one counts. For the first install, and for a case without a working version, the faster
run counts. Only runs with the decided outcome count. One step may take 120 seconds for the new cases, as in the later comparison. A step that takes longer is a failed try. The existing
cases keep 60 seconds.

### Runs that say nothing about a version

If pip says that a version does not exist, but the saved index data lists a wheel that fits, or if the package index did not answer reliably, the run
is "not measured". It is repeated later, up to three times. If that does not help, the script stops, and the user decides. The case gets no group.

### Results outside the groups

- If none of the 8 nearest versions works, the case is in group C, labelled "none of the 8 nearest".
- If the nearest version does not install, but a later one works, no group fits: group B needs a nearest version that installs. The case is kept
  outside the groups, and a reserve takes its place.
- If the original pin works, the case stays as a control outside the groups. If the pin installs but the program fails, no search can start, so it
  is also kept outside the groups.

### Measuring, then freezing

1. Build each small project with one visible test and a separate hidden oracle. The test is finished before measuring, checks normal use, and does
   not hint at a working version.
2. Install the pin and its 8 nearest versions in fresh containers with a plain script. It uses no search code and tries every version, in a
   fixed order. The full list of installed packages and versions is saved for every run.
3. The measured result decides the group, not the prediction made before. A case with another result moves to its measured group and stays in.
   All results are recorded outside the repository.
4. Freeze the cases with their hashes, the date, the versions of all installed packages, and the saved package index data.
5. Only then may a search run on them. **After the freeze no case is dropped, replaced or moved because of a search result.**
6. Directly before the comparison, repeat step 2. If the package index has changed a result, report it. The case stays in.

### Labels and secrecy

- Every project is small and written by us, so `synthetic` is `true`. The notes say "real failure, made-up project" and link the report.
- Fixes, negative controls and the results of step 2 stay outside the repository. No search gets them, this file, or the links.

## 2. The cases

In alphabetical order. The report shows that the pin, or the package on this target, does not install.

| Pin | Public report |
| --- | --- |
| `faiss-cpu==1.7.4` | https://github.com/FoundationAgents/MetaGPT/issues/2232 |
| `mysqlclient==2.1.1` | https://github.com/PyMySQL/mysqlclient/issues/445 |
| `numexpr==2.8.4` | https://github.com/hertz-ai/HARTOS/issues/92 |
| `onnxruntime==1.16.3` | https://github.com/cumulo-autumn/StreamDiffusion/issues/185 |
| `pandas==2.0.1` | https://github.com/RedVoxInc/redvox-python-sdk/issues/20 |
| `pillow==9.5.0` | https://github.com/rcfgroup/easul/issues/1 |
| `psycopg2-binary==2.9.6` | https://github.com/apache/superset/issues/37126 |
| `pywin32==306` | https://github.com/Unstructured-IO/unstructured-inference/issues/283 |
| `PyYAML==6.0` | https://github.com/hertz-ai/HARTOS/issues/92 |
| `statsmodels==0.13.2` | https://github.com/pwoznicki/AutoRadiomics/issues/38 |

## 3. What this selection cannot show

- **The candidates were not drawn at random.** I looked for packages that were likely to fit the groups, about 70 in total. The results are valid
  for these cases, not for all Python projects.
- **Several group B cases may share a cause** (at most 4 of 5 by the rule above). Report the results also by cause.
- **The AI may know these reports from its training.** That cannot be excluded.
- **A better result of the AI is not guaranteed.** With the shared list of 8 versions and 8 tries, the rule search can also reach every group B
  repair if the time is enough. The difference may then be only in tries and time.

## 4. What the comparison reports

- Repaired within 1, 2, 4 and 8 tries, the total number of tries, and the time.
- Groups A, B and C separately.
- How many group B cases share a similar cause. The number is in the private folder until the comparison is done.

## 5. Decisions of the user (29 December 2026)

1. The rule, the numbers and the candidates are approved.
2. Every new project gets a visible test. Without one, a version that installs but fails only in the hidden oracle ends the whole search. The
   existing Python cases have no such test and stay as they are.
3. Group C cases may change `requirements.txt`. Today `scripts/verify_case.py` demands an empty list of allowed edits for cases without a repair, so the
   search stops before its first try. The script change uses the full process.
