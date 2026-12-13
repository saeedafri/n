> **2026-12-11:** the macro loaders and scheduler described below were removed from this repo. They run
> as a scheduled job on the Mac mini pipeline host (staging DB). This repo keeps only what the Macros page
> reads with: `macros/catalog.py`, `macros/config.py`, `macros/exports.py`, `macros/fred_credentials.py`,
> `macros/retail_calcs.py`.

# Macros pipeline, scheduling and measured performance

Evidence date: 2026-11-05. The MIP `macros` page reads the existing staging warehouse. Refreshing the page does not run ETL. Its Excel button exports the selected series, including its complete stored history unless an explicit date range is selected.

## Components and data flow

```text
Official agency release calendars
             |
macros.pipeline run: Census -> BLS -> BEA -> FRED
             |
agency due/stale checks -> source metadata signatures
             |
changed source -> download -> parse -> validate
             |
series metadata -> changed series-year chunks -> batch merge
             |
revision history + coverage counters + source freshness
             |
coresight_market_data_stg: census_*, bls_*, bea_*, fred_*
             |
read-only catalogue -> MIP macros page -> selected-series XLSX
```

| Component | Responsibility |
|---|---|
| `macros/pipeline.py` | Runs the selected agencies sequentially, records source failures, and optionally generates changed-dataset notifications. Holds the shared pipeline file lock. |
| `macros/census_etl.py` | Census economic indicators, retail, housing, trade and population; Census release calendar; FT900 archive replay/cache. |
| `macros/bls_etl.py` | BLS LABSTAT bulk downloads and its official release calendar; series-year comparisons and revision tracking. |
| `macros/bea_etl.py` | BEA NIPA tables and underlying detail, preserving native annual, quarterly and monthly frequencies. |
| `macros/fred_etl.py` | The configured 41 FRED series; daily/weekly source series are stored as monthly averages. |
| `macros/catalog.py` | Read-only coverage, bounded series browsing, stored history and streamed observation reads. |
| `macros/exports.py` | Consistent-snapshot XLSX with Scope, Coverage, Series and observation sheets; complete requested scope without implicit date cutoff. |
| `macros/bounded_observations.py` | Private disk partitions for BLS/BEA; keeps each series' complete history together without retaining every observation in RAM. |
| `macros/run_context.py` | Invocation-local dataset run IDs, skipped checks and calendar warnings; prevents another process's run from changing this invocation's status. |
| `app/data/macros_service.py` | Short-lived data caches and one asynchronous selected-series Excel worker. |
| `macros/email_report.py` | Compares before/after warehouse states and ETL evidence; separately handles failure notices. Excluded from the measured run below. |
| `scripts/sync_macros.py` | Copies the authoritative `US-census-ETL` modules with namespace/configuration adaptations; `macros/sync-manifest.json` stores source and destination hashes. |

The namespaced integration reuses the existing tables and agency advisory-lock names. It does not initialize another warehouse. `macros/config.py` fixes the database to `coresight_market_data_stg` and accepts the MIP `STG_DB_*`/`SSL_CA` settings or the existing DWH credential profile. Neither the UI nor this integration rewrites the host application's `.env`.

## Existing optimizations retained

These are implemented in the upstream loaders and copied into MIP; they are not newly invented ingestion improvements.

| Optimization | Actual effect and boundary |
|---|---|
| Release-aware execution | Normal `run` loads releases not yet reflected in source freshness and datasets not checked for six days. It does not blindly rebuild all history daily. Calendars refresh when older than 20 hours. |
| Source signatures | BLS/BEA/FRED check publication/file metadata before parsing and skip unchanged datasets. FRED compares configured series' update stamps. Census checks a content hash after fetching/parsing, so its unchanged path still pays that source cost. A changed signature can require parsing a large source. |
| Series metadata fingerprints | Unchanged descriptive metadata skips repeated series upserts. |
| Series-year fingerprints | BLS/BEA/FRED compare parsed observations against stored chunk hashes and upload changed or removed series-years. This reduces database writes; it does not eliminate parsing or all memory use. |
| Batched inserts and commits | Multi-row inserts reduce network round trips. BLS/BEA now target 100,000 rows per committed batch, retaining whole series-years and their revision fingerprints. |
| Bounded fetch concurrency | BLS uses four download workers and at most four source files on disk at once. BEA overlaps its configured registers/files; FRED uses eight workers. The four agencies themselves run sequentially. |
| Cached FT900 exhibits | Reuses already downloaded archive exhibits, replaying oldest to newest so later revisions replace earlier values. An empty cache still incurs archive downloads. |
| Lock and revision checks | Database advisory locks prevent concurrent agency merges, including collision with the original repository. Reconnect paths verify the lock again. Every changed/removed value has revision evidence. Locks ensure correctness, not faster execution. |

Source code is authoritative where the upstream README is stale: `macros.pipeline` does **not** rebuild the search catalogue. The MIP page does not warm the full historical search catalogue at startup.

## MIP serving and export work implemented

The native Streamlit route uses cached coverage metadata and 50-series keyset pages (`series_id > after`), rather than materializing every series. Coverage, browse and history results have a 60-second cache with bounded entry counts. Coverage totals are persisted ETL counters; they are not freshly counted observation totals on every page load.

The page exports one explicitly selected series through a single worker, with at most eight queued/running jobs per application process. The workbook streams MySQL results through an unbuffered cursor in 1,000-row batches and OpenPyXL write-only sheets. Each observation sheet rolls over at Excel's 1,048,576-row limit, retaining headers. Temporary files replace the final workbook only after successful completion. The exporter also computes a SHA-256 manifest and counts the rows it actually exported.

The exporter library can accept larger explicit scopes. The MIP page exposes selected-series exports. Neither scope establishes a benchmark for exporting the entire BLS warehouse. Streamlit's final download can also hold the prepared file in application memory; streaming workbook construction does not make the download transport memory-free.

Scheduled-email and summary-workbook source/dataset links open MIP's selector, labelled “Open dataset and select a series”. They do not download the entire dataset. After selecting one series, its Excel contains all stored observations unless the user explicitly sets dates.

The navigation label is **Macros**; the page heading is **Macro Data** beneath **CORESIGHT MARKET INTELLIGENCE PLATFORM**. News and Macros use one shared heading renderer with the original News typography, colors and spacing, plus the existing common header and footer. The source summary uses a compact two-column arrangement on mobile. Operational implementation details remain in this document. The historical table displays the applicable percentage or rate-difference columns and hides empty flag columns; the full workbook retains all exported fields.

Browser verification on 5 November covered the live staging-backed native page at desktop and 390px mobile widths, source coverage, FRED deep links, date controls and an actual selected-series Excel download. All four sources and 43 datasets remain in coverage. The sample workbook had Scope, Coverage, Series and Census Observations tabs, including all 417 observations from January 1992 through September 2026; ZIP integrity passed. There were no browser errors or mobile horizontal overflow. These checks used an isolated local preview with the existing local authentication bypass; they do not assert deployment to the Linux server. The refreshed preview is `outputs/macros-preview/macros.png`; browser artifacts are under `output/playwright/macros/`.

Stored values, flags, native frequency and stored percentage growth are retained. Rate/ratio differences use exact same-frequency calendar predecessors; missing predecessors remain blank. Excel documents that daily/weekly FRED inputs have already been converted to monthly averages by ingestion, and that stored counters differ from export-time counts.

## Automatic daily operation

Local activation completed on 2026-11-05. The registered launchd job `com.coresight.macros-scheduler` now runs the MIP-STG package with MIP's own Python environment. The four former local `US-census-ETL` agency jobs were unregistered and their plists archived outside LaunchAgents, preventing duplicate runs after login. The migration is reversible through its private backup under `~/.cache/mip-macros/schedule-backups/`.

One lightweight scheduler starts one separate ETL subprocess at a time. Its calendar comes from the existing read-only warehouse release tables. Events run two minutes after the official UTC release time, with a daily 11:00 US Eastern guard and a Monday 11:00 US Eastern sweep. Coincident events coalesce. At present, 11:00 Eastern is 21:30 IST; daylight saving changes that to 20:30 IST. Deployment/startup runs one guarded catch-up check. Failed events retry with a five-minute to one-hour backoff; completed release events persist across restarts. Singleton locking and the existing agency advisory locks prevent overlapping writers. A configurable three-hour worker timeout and process-group cleanup bound stuck workers and host shutdown.

The next local events after activation were BLS on **5 November 2026 at 19:02 IST**, FRED at **19:32 IST**, and the daily all-source guard at **21:30 IST**. These are scheduler start times, not inbox deadlines: source publication delays and processing/reporting take additional time. Current sanitized operational evidence is in `outputs/macros-performance/scheduler-activation.json`.

The initial automated catch-up completed with `4/4 ok`; its completion email was accepted by SMTP at **17:11 IST on 5 November**. Inbox delivery is not independently confirmed. No forced/full-history reload or schema initialization was performed. Census still logged HTTP 500 for its retail calendar and used the stored fallback; that upstream degradation remains separate from scheduler activation.

Activation validation passed 160 scoped source checks (one database-write integration test skipped), plus 9 MIP package checks, 14 scheduler checks, 5 migration/configuration checks and 4 native-page checks. Shell syntax and the tracked-file credential scan passed. The rollback tests cover failed job removal and failed scheduler registration.

`bash startup.sh` launches `python -m macros.scheduler` separately from Streamlit on Linux, using the same deployed MIP package. No Azure activation is required. The web process does not wait for ingestion. Keep the host service running; opening a browser is not required. Set `MACROS_SCHEDULER_ENABLED=0` to disable that startup hook. The scheduler exits when its host exits; ETL memory is released when each child finishes. Both scheduler and ETL child output append to `logs/macros/scheduler.log`, or `$ETL_LOG_DIR/scheduler.log` if overridden. New log files are private to the service account. If the log cannot be opened, output falls back to the host service logs. No remote Linux service was restarted or verified in this session. A code push does not upload Git-ignored credentials.

From the Linux MIP checkout, watch the log with:

```bash
tail -F logs/macros/scheduler.log
```

Timestamps in the log use the host timezone. Delhi watch times on **5 November 2026** are **7:02 PM BLS**, **7:32 PM FRED**, and **9:30 PM all sources**. These were rechecked against the warehouse calendar at **5:45 PM Delhi time**. Release checks follow publication by two minutes and may start up to 30 seconds later. Completion email follows processing; these times are not email deadlines. Daily checks remain at **9:30 PM Delhi during US standard time**, switching to **8:30 PM during US daylight saving**. Monday's weekly check shares the daily slot. Calendar changes can add or move release checks.

The existing FRED key used by the original pipeline is present in both private, ignored `.env` files and authenticates against the official API. On 6 November the operator explicitly requested a temporary code fallback until IT configures the Linux environment. The supplied key is now bundled in `macros/fred_credentials.py`; a nonblank `FRED_API_KEY` from the environment takes precedence. Missing/blank environment values use the bundled fallback. The module uses only the standard library, preserving the scheduler's lightweight startup. `BLS_CONTACT_EMAIL` is `dataautomation@coresight.com`; it identifies the downloader in its User-Agent. FRED keys remain redacted from logs, failure URLs, tracebacks and email diagnostics.

MIP's scheduled runtime bootstrap supplies the existing portal URL `https://marketdata-stg.coresight.com` and the authorized recipient `mohdsaeedafri@coresight.com`. Notifications now distinguish `NO DATA DUE`, `SUCCESS · CHECKED SOURCE UNCHANGED`, `SUCCESS · DATA UPDATED`, `DEGRADED` and `FAILED`; template previews remain separate. A no-work or lock-skipped attempt cannot claim checked success. Messages and workbooks give selected sources, checked dataset counts, skipped reasons, calendar warnings and unresolved failures. Coverage inventories all stored datasets and is not a claim that every dataset was freshly checked. Email links open `/macros` for an authenticated selected-series download.

The 5 November failure investigation found an all-blank BLS footnote batch being converted to float before string slicing, failed checks being skipped by later age-based sweeps, cross-process run-ID attribution, and missing FRED credentials in the container process. The parser now keeps string operations before missing-value conversion. Failed/abandoned datasets are retried immediately and matching content signatures cannot clear an unsuccessful load. Failed release loads yield to scheduler backoff rather than repeatedly failing inside a publication-wait loop. Reporting queries explicit run IDs recorded by the current invocation, not every run above a global watermark.

Committed changes are checkpointed before workbook construction and SMTP. Failure/degraded reports include partial changes, and those changes remain pending until a healthy report is accepted by SMTP. Recovery messages explicitly separate current run IDs from prior committed changes awaiting notification. Replayed evidence is deduplicated by source/run ID; pending metadata is bounded. Repeated identical failure/degraded notices are suppressed. Checkpoint state must remain on persistent storage; use a shared persistent `MACRO_EMAIL_STATE_DIR` if leadership can move between hosts.

The scheduler now also holds the MySQL advisory lock `coresight:macros:scheduler:v1` while active. Updated secondary schedulers remain on standby; leadership is checked before launching and during long workers. No new database table or schema migration is required. Already-running older scheduler processes do not acquire this lock: restart or retire those instances when deploying the fixed code. Local recovery uses the existing MIP launchd job; it does not deploy to a Linux server.

The failed container's runtime lacked its FRED key. The temporary bundled fallback now travels with the code, so an absent Linux `.env` no longer blocks FRED authentication after deploying this change. Live authentication was verified with `FRED_API_KEY` removed from the test process. IT can supply an overriding runtime key and remove `DEFAULT_FRED_API_KEY` afterward. SMTP/warehouse credentials and persistent state directories continue to come from the private runtime configuration. This change was synchronized into MIP-STG; it does not by itself assert deployment of the new code to Linux.

Regression validation for these fixes: 103 checks against the synchronized MIP loaders, pipeline and reporting, plus 9 package, 23 scheduler, 5 activation, 4 native-page and 6 standalone recovery checks. The MIP-only recovery regression command is `.venv/bin/python scripts/verify_macros_recovery.py`; it blocks network/database/SMTP access and does not depend on the upstream checkout. The upstream full suite reached 226 passed and 10 skipped before hanging in unrelated legacy PyArrow search processing; it was interrupted after 125 seconds and is not claimed as a full-suite pass. Tests that mutate a database remained disabled.

Live recovery started from the existing local MIP scheduler at **11:20 PM Delhi on 5 November**. BLS `ci` run171 successfully processed **207,646 observations**, with zero inserted/revised/deleted values; the previous parser failure cleared only after the actual reload. One dataset was checked; other selected agencies had no due work. The command completed in **68 seconds**. The resulting `SUCCESS · DATA UPDATED` report included explicitly labelled prior committed changes from BLS run169 (15,202 inserted, 4,102 revised) and FRED run105 (five revised). SMTP accepted the message to `mohdsaeedafri@coresight.com` at **11:21:16 PM Delhi**; inbox delivery is not independently confirmed. Afterward, all stored dataset statuses were free of failed/abandoned states, and the pending report checkpoint was clear. Evidence is in `outputs/macros-performance/reporting-recovery-20261105.json`. This was a local MIP run using the staging warehouse, not a Linux deployment or a full reload of every source.

The UI keeps its existing reader credentials. ETL-only `MACROS_ETL_DB_*` settings privately reuse the existing warehouse writer, with the fixed `coresight_market_data_stg` schema guard. Local state is under `.cache/macros`; Azure runtime defaults use `/home/data/macros` and `/home/LogFiles/macros`. The environment file remains private and excluded from Git.

Operational commands from the MIP repository:

```bash
.venv/bin/python -m macros.scheduler --env-file .env --check
.venv/bin/python -m macros.pipeline --env-file .env run
```

The first command validates the calendar connection without starting ETL or mail. The second executes once. The registered scheduler provides recurrence. Use `--skip-email` before `run` for performance-only checks; that excludes report snapshots, workbooks and SMTP time.

## Measured performance

### Memory optimization after the baseline run

BLS and BEA now read observation files in 50,000-row batches and spool compact categorical blocks into 64 private disk partitions. The process environment setting `MACRO_OBSERVATION_PARTITIONS` can tune that count; the default prioritizes lower RAM. Each complete series stays in one partition, preserving exact calendar growth, native frequencies, published-file precedence, withheld-value flags and duplicate handling. Comparisons with stored fingerprints are scoped to that partition, including previously stored series absent from the new source. Empty or unrecognized source data is rejected before destructive merges. Numeric dtype promotion matches the complete source to preserve existing fingerprints. Temporary files close on success or failure.

BLS metadata construction no longer materializes every decoded record dictionary or every insert tuple at once. Census growth uses indexed predecessor lookups rather than two large DataFrame merges. All four loaders retain their HTTP retry count but no longer sleep after the final failed attempt: five ordinary failures now wait 75 seconds in total instead of 155 seconds, excluding request time. This removes 80 seconds of unnecessary delay on that exhausted-retry path; it does not fix the Census endpoint's HTTP 500 response.

| Identical input replay | Before peak client RSS | After peak client RSS | Processing before / after |
|---|---:|---:|---:|
| Published BLS LA: 16,082,998 source rows, 15,665,539 canonical rows, 33,985 series | 3,623.11 MiB | 312.63 MiB | 20.07 / 31.81 s |
| Synthetic BLS: 4,000,000 observations | 1,288.73 MiB | 214.89 MiB | 2.78 / 8.06 s |
| Synthetic BEA: 1,000,000 observations | 381.28 MiB | 145.55 MiB | 0.62 / 2.41 s |
| Census growth: 600,000 observations | 321.30 MiB | 281.94 MiB | 0.21 / 0.16 s |

The actual LA comparison reuses the exact same cached published bytes, including the real series register and dimension metadata. The selected 64-partition replay matches complete-series row, growth, metadata and statistics SHA-256 digests exactly. The 32-partition variants also matched every series-year chunk digest. Scoped fingerprint/deletion behavior passed regression tests and read-only STG SQL checks (102 BLS and 196 BEA existing series-year entries across two series per source). It excludes download, SQL queries/merges, email and checksum-verification time. Processing time includes partition disk I/O. The bounded path trades some local disk work for substantially lower memory; no universal speedup is claimed. These replay measurements are separate from the earlier whole-command peak below.

The synchronized MIP command also completed a normal `--skip-email run` after these changes: **116.027 seconds**, **115.859 MiB sampled process-tree peak**, exit zero, four sources checked. No dataset was due or stale, so this is a scheduler/no-data check, not a repeat of the earlier heavy ingest workload. It preceded the final 64-partition default selection and did not process any partitions. Census again used its stored-calendar fallback after HTTP 500; FRED refreshed its calendar. Do not compare this run's memory or duration with the baseline as proof of a whole-pipeline ingestion improvement.

The scoped source ETL/export/page/report suite passed **153 tests**, with one database-mutating test deliberately skipped. The copied MIP loaders passed **108 equivalent checks**, with that same integration test skipped; package verification and native-page checks also passed. The broad legacy search suite was interrupted during unrelated catalogue processing and is not claimed as a full-suite pass. No live data was deleted or forced-reloaded for these replay tests, and no schedule was installed.

Cold pipeline imports alone measured approximately 100 MiB. A few megabytes for the entire Python/pandas process is not achieved. Agency source responses are still parsed into their existing canonical representation; temporary replay partitions are not an immutable raw-data archive.

### Baseline normal due run before memory optimization

The normal due/stale run **completed successfully: 618.851 seconds (10 minutes 18.9 seconds), with 2,879.109 MiB sampled process-tree peak RSS (2.812 GiB)**. The independent direct-child OS high-water mark was **2,896.625 MiB (2.829 GiB)**. Sampling had no errors across 2,182 samples. This was Python 3.12 on a macOS host with 16 GiB physical RAM, against the existing remote STG warehouse.

The command was the namespaced `macros.pipeline --skip-email run`, using the existing DWH profile, from 09:31:24 to 09:41:42 UTC on 2026-11-05. It exited zero and reported `4/4 ok`. It performed the following actual work:

| Source | Measured run work |
|---|---|
| Census | No due/stale programs. Calendar refresh hit HTTP 500 on the retail release schedule after the loader's five retries; execution used the stored calendar. The roughly 161-second interval before this failure is included in overall wall time. |
| BLS | Due JOLTS `jt`: 628,661 observations, 8,863 uploaded rows, **989 new and 690 revised values**, 23 seconds. Eight stale sweeps (`cu`, `cw`, `su`, `ap`, `ce`, `pc`, `cx`, `la`) parsed/checksummed existing sources with zero changed chunks; their phases took 26, 29, 11, 15, 56, 28, 122 and 78 seconds. `la` parsed 16,082,998 observations and retained 15,665,539 stored rows; 22 series triggered an existing begin-year warning. |
| BEA | NIPA stale sweep: 3,550,901 observations, 6,008 uploaded rows, **6,007 new values**, 88 added/changed series metadata records, 50 seconds. |
| FRED | No due/stale datasets. |

Across changed datasets, logs report **6,996 new values, 690 revised values and zero removed values**. This was real ingestion work, not a no-op. The observed peak is the full command's client process memory, including larger BLS sweeps; per-source RAM was not measured separately. Phase times are loader-reported elapsed seconds and omit cross-source orchestration; use the profiler's overall wall time for the complete command.

**Caveat:** exit zero does not resolve the Census calendar-fetch degradation. The stored-calendar fallback kept the job running, and freshness of the missing calendar fetch was not established. Email/report snapshots, report generation and SMTP were deliberately excluded, so their cost must be added to a reporting-enabled daily run. No scheduler installation, forced/full load or schema initialization occurred. Due work changes by release date and stale age, so this result is not a fixed daily SLA or a full BLS rebuild benchmark.

The durable result and sanitized log are `outputs/macros-performance/20261105T093124.032472Z-normal-due-no-email.json` and the adjacent `.stdout.log`. `normal-due-run-analysis.json` records dataset phases and caveats, and `normal-due-run-context.json` records machine/module hashes and exclusions. Only an artifact with `status: succeeded` and `completed: true` represents a successful measured command; failed/interrupted attempts must be reported separately.

### Historical loader evidence

Exact source log excerpts, original line numbers, log SHA-256 hashes and source revision are preserved in `outputs/macros-performance/historical-phase-evidence.json`. These rows come from different dates. They must not be summed into a claimed measured full-pipeline runtime. Peak RAM was not captured for those historical runs.

| Source and date | Observed work | Loader-reported time | Historical peak RAM |
|---|---|---:|---|
| Census, 2026-11-02 | Seven changed datasets among the checked programs; FT900 unchanged. From first calendar log at 19:32:12.978 to schedule log at 19:36:59.154 is a 286.176-second log window, excluding unlogged startup. | Changed dataset phases 8.1–15.3 s each | Not recorded |
| BLS, 2026-11-02 | `sm`: 9,943,746 rows; `ln`: 9,331,916; `jt`: 627,672; `wp`: 1,807,964; `ei`: 226,691; `pr`: 77,126. All reported zero changed series-years and no value changes. Parsing and refreshing statistics still occurred. | 94 / 136 / 40 / 34 / 49 / 69 s respectively | Not recorded |
| BEA NIPA, 2026-10-29 | Parsed 3,544,894 observations; 6,392 changed series-years; 38,597 uploaded rows; 8,421 new and 3,278 revised values. | 100 s total dataset phase; 30 s to parse | Not recorded |
| FRED, 2026-11-04 | 41 series, 22,674 observations; 6 changed series-years; 49 uploaded rows; 2 new and 3 revised values. | 38 s total dataset phase; 28 s to parse | Not recorded |

An earlier **export-only** check in `US-census-ETL/outputs/macro-preview-20261105` covered all 41 stored FRED series and 22,674 observations, spanning 1919-01-01 through 2026-11-01. Its verified-download manifest records about 9.983 seconds from export-worker start to finish. This measures XLSX generation for FRED, not ETL. A separate reported export process measurement of 10.285 seconds / 42.4 MiB must not be substituted for pipeline performance or generalized to BLS; the manifest alone does not establish that RAM measurement.

### Reproduce a measurement

`scripts/profile_macros_pipeline.py` accepts an explicit command, writes a sanitized stdout log and JSON result, samples the command's process tree, and records wall time and exit status. It neither installs schedules nor mutates host environment files. `--env-file` privately loads environment values into the child. `--launchd-env-file` privately inherits only the existing BLS contact email; it does not copy or print the plist's other variables.

```bash
MACRO_DB_PROFILE=DWH \
MACRO_EMAIL_STATE_DIR=/path/to/existing/shared/email-state \
ETL_LOG_DIR=/path/to/profile/etl-logs \
.venv/bin/python scripts/profile_macros_pipeline.py \
  --output-dir outputs/macros-performance \
  --label normal-due-no-email \
  --env-file /path/to/shared.env \
  -- .venv/bin/python -m macros.pipeline \
     --env-file /path/to/shared.env --skip-email run
```

Sampling uses `psutil` when already installed, otherwise portable macOS/Linux `ps`, without adding a dependency. RSS is summed over the target and its live descendants every 250 ms. Shared pages can be counted once per process, short spikes may fall between samples, and the database server, profiler, unrelated processes and filesystem cache are excluded. `wait4` supplies a separate direct-child `ru_maxrss`, converted from bytes on macOS and KiB on Linux. The wrapper's `RUSAGE_CHILDREN` value is also recorded separately; it includes helper subprocesses and is not a summed process-tree peak. Profiler verification covered child-process allocations, units, secret redaction, separate artifacts and propagation of a nonzero exit code.

## Remaining unmeasured or proposed work

The initial requirement for untouched raw data plus a separate transformed layer is not fully implemented by this integration. The loaders retain parsed published values, flags and revision history, but do not archive every original response byte-for-byte. In particular, daily/weekly FRED inputs are converted to monthly averages. A complete immutable source archive and retention of those native inputs remain additional work; preserving stored values in an Excel export does not satisfy that raw-ingestion requirement.

No full BLS rebuild or complete-warehouse XLSX benchmark was run for this integration. No before/after ingestion benchmark establishes an additional ETL speedup from namespacing the package. The measured result applies to its recorded due/stale work, machine, network and time. Budgeting for a new release should include download/parse/merge work, possible 90-minute publication waits, report/export work and concurrent application load. Future optimization decisions should follow those measured phases rather than reuse the small FRED export timing as a warehouse capacity estimate.
