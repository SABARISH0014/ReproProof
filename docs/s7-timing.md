# S7 timing summary

Host architecture is `arm64`.

## Per case

| Case | Ecosystem | Platform | Execution | Baseline median (s) | Baseline max (s) | Fix median (s) | Fix max (s) | Negative (s) | Runs |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| py-orjson-ppc64le-compatible | py | linux/ppc64le | emulated | 42.666 | 43.165 | — | — | — | 2 |
| py-orjson-ppc64le-repair | py | linux/ppc64le | emulated | 39.945 | 43.662 | 46.620 | 47.379 | 41.545 | 5 |
| py-pyyaml-ppc64le-unrepairable | py | linux/ppc64le | emulated | 38.586 | 39.575 | — | — | — | 2 |
| npm-esbuild-ppc64le-compatible | npm | linux/ppc64le | emulated | 19.002 | 19.103 | — | — | — | 2 |
| npm-esbuild-ppc64le-repair | npm | linux/ppc64le | emulated | 15.916 | 16.974 | 18.728 | 18.937 | 15.900 | 5 |
| npm-lightningcss-ppc64le-unrepairable | npm | linux/ppc64le | emulated | 27.281 | 27.432 | — | — | — | 2 |
| cargo-tokio-arm64-compatible | cargo | linux/arm64 | native | 12.205 | 16.310 | — | — | — | 2 |
| cargo-tokio-arm64-repair | cargo | linux/arm64 | native | 10.201 | 10.589 | 10.514 | 11.015 | 6.246 | 5 |
| go-chi-arm64-compatible | go | linux/arm64 | native | 53.071 | 57.150 | — | — | — | 2 |
| go-chi-arm64-repair | go | linux/arm64 | native | 9.959 | 12.207 | 57.341 | 57.808 | 2.923 | 5 |
| maven-logback-arm64-compatible | maven | linux/arm64 | native | 49.174 | 51.028 | — | — | — | 2 |
| maven-logback-arm64-repair | maven | linux/arm64 | native | 23.085 | 24.138 | 54.272 | 58.523 | 18.922 | 5 |
| conan-ut-arm64-compatible | conan | linux/arm64 | native | 26.880 | 27.167 | — | — | — | 2 |
| conan-ut-arm64-repair | conan | linux/arm64 | native | 23.685 | 26.359 | 18.844 | 19.007 | 17.848 | 5 |

## Per ecosystem

| Ecosystem | Cases | Runs | Oracle median (s) | Emulation factor | Non-AI job (s) | AI job (s) | Mean job (s) | Projected jobs |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| py | 3 | 9 | 42.167 | — | 126.500 | 132.209 | 130.306 | 36.000 |
| npm | 3 | 9 | 18.901 | — | 56.702 | 62.410 | 60.507 | 36.000 |
| cargo | 2 | 7 | 10.012 | — | 30.036 | 35.745 | 33.842 | 36.000 |
| go | 2 | 7 | 48.992 | — | 146.977 | 152.686 | 150.783 | 36.000 |
| maven | 2 | 7 | 47.319 | — | 141.958 | 147.667 | 145.764 | 36.000 |
| conan | 2 | 7 | 21.010 | — | 63.030 | 68.739 | 66.836 | 36.000 |

No matched native/emulated pair in the supplied evidence.

## Evaluation projection

24 cases × 3 strategies × 3 repeats produce 216 jobs, including 144 AI jobs. Each job uses 3 oracle runs. AI jobs add 5 calls at 1.142 seconds per call. 33.33% of jobs are projected to be emulated.

| Workers | Estimated hours |
| --- | --- |
| 1 | 5.880 |
| 2 | 2.940 |
| 3 | 1.960 |
| 5 | 1.176 |

The selected 3 worker(s) give an estimate of 1.960 hours.

## Assumptions and limits

- Durations include container start and fresh tool or dependency downloads for Conan, Maven, and Go.
- Emulated timings represent the worst-case execution mode in the plan.
- No matched native/emulated pair in the supplied evidence.
- AI latency uses synthetic tool loops or the supplied fallback and excludes provider throttling.
- Timings are machine-specific. Parallel hours assume ideal scaling without contention.
- Job shares use relative ecosystem weights, with equal shares across measured ecosystems by default.
- Within each ecosystem, emulated job share follows the proportion of measured cases marked emulated.
- Repeated records for the same case and target are pooled. Multiple negative runs are summarized by their median.
