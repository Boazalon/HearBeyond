# M6.2 — Profile evidence validation

Measured December 6, 2026 on macOS 27.0.1 (build 26A434, Darwin 27.0.0, arm64), using CPython 3.12.14, Pydantic 2.14.4 and pydantic-core 2.50.5 from the same environment. The baseline was `1f1098cc24fa929f37465bb65fe08646766a62bc`. The optimized run used that revision with the uncommitted finding-order change in `services/analysis_worker/evidence.py`. The optional CPU-brand lookup was blocked by the sandbox. The measurements ran on the same host.

## Selection and change

Before editing production code, a screening profile called six existing paths on parsed fictional data. Topic search and the brief used a dictionary of preloaded artifacts in place of S3. Times below are approximate cProfile cumulative milliseconds for the named production function. They describe different workloads and call counts.

| Path | Calls | Cumulative ms | Main work observed |
| --- | ---: | ---: | --- |
| `validate_analysis` | 160 | 118 | Candidate validation and repeated work to order finding citations |
| `Transcript.model_validate` | 160 | 28 | Pydantic schema and per-turn validation |
| `resolve_evidence` | 160 | 3 | Scan the transcript and build ten cited turn objects per call |
| `search_job_topic` | 160 | 69 | Parse and validate stored artifacts and resolve matching evidence |
| `build_next_session_brief` | 32 | 148 | Prepare and validate artifacts for five sessions per call |
| `fingerprint` | 160 | 36 | Canonical JSON encoding and SHA-256 |

In the seven-round formal baseline, the median validator round spent approximately 47 ms in the finding sort, including 32 ms in 46,000 calls to `min` and 254,000 generator calls. Each finding's citations were then deduplicated and sorted to produce the output. Carry those ordered citations into the stable finding sort and use their first turn as its key. The existing dictionaries still locate speakers and transcript order. The validator still rejects each invalid candidate independently, groups accepted findings by normalized topic, and keeps candidate order for findings tied on their first cited turn.

For `N` turns, `F` accepted findings, `R` total finding references and `u_i` unique references per finding, the ordering and citation cost remains `O(N + R + F log F + sum(u_i log u_i))`, with the existing question processing and schema work. The sort-key lookup is now constant time per finding. Preparing a separate list preserves caller input and retains the pairs and their ordered citation lists until grouping finishes. The candidate contract bounds this to 400 findings and 20 references per finding.

## Fixture and method

The [saved JSON fixture](../../../tests/fixtures/m62_analysis.json) contains 51,380 bytes, 240 fictional turns over 180 seconds, 96 finding candidates and 5 question candidates. It includes repeated and out-of-order references, tied findings, alternate topic spellings, invalid citations and excess valid questions. The workload fits the validator and transcript contracts. Hosted provider token limits can yield smaller candidate lists.

Input SHA-256 `bc303b9855a5a95786d984c3a94ed06fed0e005daae35a3b3bc31a316a384471`.

Each run loads and validates the fixture and warms up the validator with 20 calls before enabling cProfile. The measured loop makes 500 calls per round with a fresh profiler for each round. File reads, input setup and JSON output serialization occur outside the measured loop. `tottime` is time in `validate_analysis` itself. `cumtime` includes its callees. The script also reports the total profile time and call count, including the Python runner. All values below are elapsed milliseconds under the profiler. Use the same interpreter, dependency lock and `PYTHONHASHSEED=0` for both versions.

## Results

The seven baseline rounds ran before the source edit. The seven optimized rounds ran afterward. Each round had 500 calls to `validate_analysis`, all primitive. The optimized profile dropped 300,000 function calls across the measured loop, while the function's own time rose as it prepared the ordered finding list.

| Median metric per 500 validations | Baseline | Optimized | Change | Change % |
| --- | ---: | ---: | ---: | ---: |
| Validator self time | 64.585 ms | 81.721 ms | +17.136 ms | +26.53% |
| Validator cumulative time | 364.274 ms | 352.227 ms | −12.047 ms | −3.31% |
| Whole profiler time | 369.824 ms | 358.995 ms | −10.829 ms | −2.93% |
| Whole profiler call count | 1,356,502 | 1,056,502 | −300,000 | −22.12% |

The median cumulative speedup was **1.034×**. Every row is a measured round in execution order for its revision.

| Round | Before self | Before cumulative | Before total | After self | After cumulative | After total |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 64.700 | 372.828 | 378.433 | 84.848 | 369.413 | 376.688 |
| 2 | 60.979 | 352.092 | 357.384 | 82.816 | 356.767 | 363.608 |
| 3 | 64.792 | 366.053 | 371.572 | 81.815 | 352.227 | 358.995 |
| 4 | 62.429 | 352.933 | 358.279 | 81.721 | 354.071 | 360.818 |
| 5 | 62.605 | 360.633 | 366.079 | 78.712 | 338.580 | 345.103 |
| 6 | 64.667 | 366.210 | 371.800 | 76.884 | 330.813 | 337.063 |
| 7 | 64.585 | 364.274 | 369.824 | 78.403 | 334.225 | 340.718 |

A separate five-pair check alternated which source ran first. The validator was faster cumulatively in all five pairs. The medians were 354.181 ms before and 338.654 ms after (−4.38%, **1.046×**). The median of the within-pair savings was 16.262 ms.

| Pair | First | Before self | Before cumulative | Before total | After self | After cumulative | After total |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | Baseline | 61.244 | 346.815 | 352.154 | 77.160 | 330.553 | 337.260 |
| 2 | Optimized | 62.395 | 354.181 | 359.536 | 77.284 | 334.323 | 340.827 |
| 3 | Baseline | 63.295 | 358.175 | 363.663 | 80.017 | 344.684 | 351.448 |
| 4 | Optimized | 62.493 | 353.837 | 359.099 | 78.920 | 340.799 | 347.614 |
| 5 | Baseline | 63.307 | 357.829 | 363.382 | 78.489 | 338.654 | 345.319 |

The ranges of the first two sets overlap. The measurements describe this local workload under cProfile, whose overhead depends on the number of function calls. The experiment did not measure unprofiled latency, peak memory or end-to-end job time.

## Reproduce for the video

Run from a full checkout of M6.2 with `1f1098c` available in Git. The archive provides the original production source without changing the current checkout. The same profiler script, saved fixture and locked environment drive both versions.

```sh
set -e
uv sync --locked
repo_dir="$PWD"
profile_dir="$(mktemp -d)"
mkdir "$profile_dir/baseline"
git archive --output="$profile_dir/baseline.tar" 1f1098cc24fa929f37465bb65fe08646766a62bc services
tar -xf "$profile_dir/baseline.tar" -C "$profile_dir/baseline"

run_profile() (
  name="$1"
  code_dir="$2"
  rounds="$3"
  cd "$code_dir" || exit
  PYTHONHASHSEED=0 PYTHONPATH="$code_dir" "$repo_dir/.venv/bin/python" \
    "$repo_dir/tests/fixtures/profile_m62.py" --iterations 500 --rounds "$rounds" \
    --output "$profile_dir/$name.json" > "$profile_dir/$name.log"
)

run_profile baseline "$profile_dir/baseline" 7
run_profile optimized "$repo_dir" 7
cmp "$profile_dir/baseline.json" "$profile_dir/optimized.json"
printf 'Serialized outputs are identical.\n'
cat "$profile_dir/baseline.log" "$profile_dir/optimized.log"
```

Show the `validate_analysis` row in both middle-round cProfile tables and the identical output SHA-256. The expected output starts with the byte-comparison message, then prints this structure for each revision. Paths and timings come from the demonstration machine.

```text
Serialized outputs are identical.
Python <version> on <system> <architecture>
Target <source path>:64 (validate_analysis)
51380 input bytes, 240 turns, 96 finding candidates, 5 question candidates
Input SHA256  bc303b9855a5a95786d984c3a94ed06fed0e005daae35a3b3bc31a316a384471
Output SHA256 0888b994ddd945d834435ae33e1803c1a32b0ae1c402e523429c38c4e4eb3cfb
round,calls,primitive_calls,internal_ms,cumulative_ms,profile_calls,profile_total_ms
1,500,500,<self ms>,<cumulative ms>,<all calls>,<total ms>
...
cProfile table for the middle round by validator cumulative time
ncalls  tottime  percall  cumtime  percall filename:lineno(function)
...
```

The CSV timing columns use milliseconds and the cProfile table uses seconds. Use `internal_ms`, `cumulative_ms` and `profile_calls` to compare the measured self time, cumulative time and total call count. To repeat the alternating check in the same shell, run the following.

```sh
for round in 1 2 3 4 5; do
  case "$round" in
    2|4) set -- optimized baseline ;;
    *) set -- baseline optimized ;;
  esac
  for variant in "$@"; do
    case "$variant" in
      baseline) code_dir="$profile_dir/baseline" ;;
      optimized) code_dir="$repo_dir" ;;
    esac
    run_profile "$variant-$round" "$code_dir" 1
    cmp "$profile_dir/baseline.json" "$profile_dir/$variant-$round.json"
  done
done
```

## Equivalence and checks

All 12 saved results matched byte-for-byte. The baseline and optimized JSON each contained 10,476 bytes, seven topics, 92 accepted observations, three follow-up questions and six rejections. Output SHA-256 `0888b994ddd945d834435ae33e1803c1a32b0ae1c402e523429c38c4e4eb3cfb`. The digest regression test checks the whole serialized result, including ordering and rejection indices. A focused test checks candidate-order ties, deduplication and topic label selection. Both new tests also pass on the archived baseline.

| Command | Actual result |
| --- | --- |
| `PYTHONPATH="$PWD" "$repo_dir/.venv/bin/python" -m pytest -q --tb=short tests/test_evidence_validation.py` in the archive with the current test file and fixture copied under `tests/` | Exit 0, 8 passed in 0.09 s. |
| `.venv/bin/python -m pytest -q --tb=short tests/test_evidence_validation.py` | Exit 0, 8 passed in 0.07 s. |
| `.venv/bin/pytest -q -ra --tb=short` | Exit 0, 199 passed, 16 opt-in Compose cases skipped, 2 dependency deprecation warnings, 8.49 s. |
| `.venv/bin/ruff check .` and `.venv/bin/ruff format --check .` | Exit 0, lint and formatting checks passed. |
| `git diff --check` | Exit 0, no whitespace errors. A separate check covered new files and verified the saved input digest. |

The experiment used no real inference, media downloads or external telemetry. The video recording and external New Relic verification are pending.

## Release review

On December 6, 2026, compared the archived baseline source byte for byte with `git show 1f1098c:services/analysis_worker/evidence.py`. The baseline is the production validator from that revision. Recomputed the seven-round and five-pair summaries directly from their saved cProfile rows and checked the tables, speedup ratios, and absolute and percentage differences. All 12 original serialized outputs matched by byte comparison and SHA-256. The review also verified the saved fixture digest, the fictional dialogue, and the absence of credential, signed URL and private artifact markers in the ten changed or new paths.

The release run built the six-service base stack in dedicated Compose projects with their own named volumes and loopback ports. Provider workers ran with mocks. Trace export was off in the combined regression and set to `console` for the dedicated telemetry case. The suite used the fixture-specific project prefixes and namespaces described in the [M6.1 regressions](../m6.1/checks.md#compose-regressions).

```sh
docker compose up --build -d --wait --wait-timeout 90
RUN_COMPOSE_SMOKE=1 RUN_M26_RUNTIME=1 RUN_M31_RUNTIME=1 RUN_M32_RUNTIME=1 \
  PLAYBACK_BROWSER="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  .venv/bin/pytest -q -ra --tb=short
```

The combined suite exited 0 with `209 passed, 6 skipped, 2 warnings in 103.97s`. All six opt-in cases passed when run in their own projects. The combined and isolated runs covered 215 distinct tests. The projects were stopped and their volumes retained.

| Isolated case | Actual result |
| --- | --- |
| M2.4 intake and worker events | Exit 0, 1 passed in 2.86 s. |
| M2.5 transcript paths and replay | Exit 0, 1 passed in 2.48 s. |
| M4.3 topics and evidence | Exit 0, 1 passed in 17.50 s. |
| M5.1 caching and persistence | Exit 0, 1 passed in 39.43 s. |
| M5.2 Next Session Brief | Exit 0, 1 passed in 7.71 s. |
| M6.1 local distributed traces | Exit 0, 1 passed in 13.31 s. |

`Ruff` lint and formatting and Git whitespace checks passed. The release runs used no real inference, external telemetry, or therapy media downloads.

### Clean-checkout rehearsal

Cloned the local repository into an isolated directory at `1f1098c`, applied the ten release-candidate paths and installed the locked dependencies into a fresh environment. Ran the exact [video command block](#reproduce-for-the-video) there after the Compose tests had stopped. Both source trees used CPython 3.12.14 and the same locked environment. The command exited 0, loaded the intended revision for each profile, printed the expected output structure, and produced matching JSON by `cmp` and the same input and output SHA-256 values recorded above.

| Round | Before self | Before cumulative | Before total | After self | After cumulative | After total |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 63.255 | 361.127 | 366.677 | 81.020 | 355.138 | 362.015 |
| 2 | 66.190 | 373.679 | 379.470 | 81.328 | 349.863 | 356.620 |
| 3 | 65.450 | 368.227 | 373.984 | 79.360 | 340.681 | 347.397 |
| 4 | 63.228 | 362.126 | 367.804 | 80.358 | 348.259 | 355.067 |
| 5 | 64.432 | 363.870 | 369.387 | 85.068 | 377.708 | 384.825 |
| 6 | 64.829 | 366.094 | 371.856 | 88.236 | 376.116 | 383.339 |
| 7 | 79.146 | 446.046 | 454.696 | 80.830 | 347.057 | 353.888 |

Times are in milliseconds per 500 validations. The rehearsal median cumulative time was 366.094 ms before and 349.863 ms after (−16.231 ms, −4.43%, **1.046×**). Self time rose from 64.829 ms to 81.020 ms (+16.191 ms, +24.98%). Median whole-profile time fell from 371.856 ms to 356.620 ms (−15.235 ms, −4.10%). Call counts again fell from 1,356,502 to 1,056,502 in every round. All rounds are retained above, including the slower baseline seventh round.
