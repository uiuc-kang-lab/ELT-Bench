# Run ELT-Bench with a persistent DuckDB warehouse

**Start with the offline smoke test.** It exercises two independent destination jobs, Terraform validation, dbt and a read after shutdown. Allow about 5 minutes to read this guide. Image builds and full-suite runs take additional time.

DuckDB shares the 100 task descriptions, 835 source assignments and 202 output contracts from the Snowflake task directory. It has its own destination, database file, load receipts and reference policy. The three published cloud benchmarks retain their own configuration and defaults.

The DuckDB reference builder, dbt profile and read-only grader all use UTC. Keep this setting when upgrading an existing profile. Converting a timestamp with a time zone to a date can otherwise shift an event across midnight on a different host.

> **Operator guide.** Keep reference data, evaluation code, run history, operator credentials and reviewed SQL outside worker mounts. Use the generated task directory for the solver. Keep each Airbyte workspace and worker volume isolated from other studies.

## 1. Test the warehouse offline

Use a Unix host with Docker and Python 3.11 or newer. Run the commands from the repository root in an environment with [the standalone evaluator dependencies](../evaluation/requirements-duckdb.txt). Install the selected runner's dependencies in its own environment. That launcher also needs PyYAML and the DuckDB Python package.

```sh
umask 077
python -m pip install -r evaluation/requirements-duckdb.txt
docker build -t local/elt-bench-duckdb:0.1 setup/duckdb
docker build -t elt-swe agents/SWE-agent/docker/elt-swe
docker build --build-arg SWE_REX=1 -t elt-swe-duckdb:latest \
  -f setup/duckdb/Agent.Dockerfile setup
python setup/duckdb/smoke.py
```

The smoke test disables networking. It verifies two committed writes and an aggregate of 3 in a reopened file. It makes no model calls and does no Terraform apply. The destination Dockerfile pins the tested Linux ARM64 base. For another architecture, supply a matching image digest through `BASE_IMAGE` and rerun the smoke test. Use compatible DuckDB versions for the destination, dbt adapter and host reader.

### How the file moves

| Process | Path |
| --- | --- |
| Airbyte destination | `/local/elt-duckdb-<attempt>/warehouse.duckdb` |
| Agent and dbt | `/duckdb/warehouse.duckdb` |
| Evaluator after worker exit | `<warehouse-root>/<run>/<task>/<attempt>/warehouse.duckdb` |

One task owns a file. Airbyte and dbt must take turns writing it. The runner gives the worker its own database directory and a read-only task directory with `/workspace/elt` writable. It checks for remaining labeled containers and pending writes before publishing a snapshot. It retains the attempt ID, input hash and terminal receipt separately from the worker. The default private store is `.state/duckdb`.

## 2. Connect a dedicated Airbyte installation

1. Prepare the [benchmark sources](../README.md#run-elt-setup) and publish [the shared API manifest](../setup/elt_snowflake.yaml) in the dedicated workspace. Verify the configured source services and the Airbyte API are reachable from the task network. The distributed configuration uses `airbyte-abctl-control-plane` for the API.
2. Mount a dedicated, writable directory at `/local` in every **destination job**. Set `ELT_AIRBYTE_LOCAL_ROOT` to its exact host path. Make the destination image and tag available to the job runtime. Cluster workers may need the image imported or pushed to a registry they can read.
3. Set `WORK` to an absolute, private operator directory outside the checkout. Keep `$WORK/operator.json` for the Airbyte administrator. Set `workspace_id` and either the application pair `client_id` and `client_secret` or the basic authentication pair `username` and `password`. Registration obtains a short-lived token for application credentials. Use a separate `$WORK/solver.json` with narrowly scoped credentials for the task workspace and the `api_definition_id` of the published source. See the [settings template](../setup/airbyte/airbyte_credential.json).
4. Set `AIRBYTE_ORIGIN` to the operator-facing origin without an API suffix. Preview the registration. Add `--apply` only when creating a new definition in the selected installation. For an existing definition, store its UUID as `definition_id` in `$WORK/destination.json`.

```sh
python setup/duckdb/register.py --server "$AIRBYTE_ORIGIN" \
  --airbyte-credential "$WORK/operator.json" --output "$WORK/destination.json"
```

The registration helper never overwrites an existing settings file. The job image must match `--image`, which defaults to `local/elt-bench-duckdb:0.1`.

### Keep PostgreSQL reads within the worker memory budget

For large tables the default connector can request millions of rows in one JDBC fetch. The optional [PostgreSQL image](../setup/duckdb/Postgres.Dockerfile) caps that setting at 65,536 rows. The benchmark still reads every row. Keep the same source image for the independent content capture and all compared attempts.

```sh
docker build -t local/elt-bench-postgres:3.8.5-bounded \
  -f setup/duckdb/Postgres.Dockerfile setup/duckdb
python setup/duckdb/register.py --kind postgres --server "$AIRBYTE_ORIGIN" \
  --airbyte-credential "$WORK/operator.json" --output "$WORK/postgres.json"
```

Make the tag available to the job runtime. After confirming the workspace, register once using `--apply`. Copy only the returned `postgres_definition_id` into `$WORK/solver.json`. Assignments without PostgreSQL are unchanged. Omitting this field preserves the published connector ID.

### Verify that a real worker can create the file

```sh
python setup/duckdb/smoke.py --probe-airbyte-mount "$ELT_AIRBYTE_LOCAL_ROOT"
```

Use the printed path and schema for a connection check with the registered destination. Wait for the remote worker to stop before continuing the probe. The probe checks that a fresh database appeared on the host **before** starting a local writer. Stop and repair the mount if this fails. The path check alone cannot establish that a scheduled sync works.

### Verify one complete scheduler run

Use a disposable workspace with a reviewed operator pipeline. Keep it separate from solver attempts. Confirm that the worker can fetch every pinned source image before timing a study. A first-time image download can outlast a gateway timeout. If discovery times out, check the worker events and wait for the outstanding request to settle. Inspect existing resources and job status before retrying. Repeating a successful append can duplicate records.

1. Start with an empty attempt directory. Run Terraform and verify that each connection belongs to this workspace. A successful apply can leave the directory empty until the first connection check or sync.
2. Submit one sync at a time. Record each scheduler job ID and wait for terminal success. After the writer exits, reopen the database read-only. Confirm that the new stream and every earlier stream are still present.
3. Give dbt the same file after the final sync. Stop the worker, finalize the snapshot, then grade twice from separate processes and separate result directories. Verify both content checks, all model verdicts, and the unchanged snapshot hash.
4. On disposable copies, change one source value without changing the row count and change one model value with the raw input intact. The first control should block the model and the second should fail comparison. Record both controls outside the agent's workspace.

Preserve failed attempts and their timing. Dispose only of resources owned by this test once its jobs have stopped. Report scheduler tests, offline connector replays and model-driven attempts separately.

## 3. Prepare the agent and check every assignment

```sh
python setup/write_config.py --destination duckdb --dest "$WORK/inputs" \
  --credential "$WORK/destination.json" --airbyte-credential "$WORK/solver.json"
python agents/run.py codex --destination duckdb --test_path "$WORK/inputs" \
  --limit 0 --dry-run
```

The second command prints one line per task and checks all supplied files against the release. It requires the runner's dependencies. It skips authentication, worker startup, warehouse creation and inference. The generated configuration contains scoped credentials. Keep it private. The runner fills in the unique connection path at launch.

| Runner | Image before adding DuckDB | Default DuckDB worker |
| --- | --- | --- |
| Codex SDK | `elt-swe` | `elt-swe-duckdb:latest` |
| Codex with `--backend cli` | `elt-swe-codex` | `elt-swe-codex-duckdb:latest` |
| Claude | `elt-swe-claude` | `elt-claude-duckdb:restricted` |
| OpenHands | `elt-swe-openhands` | `elt-openhands-duckdb:restricted` |
| SWE-agent | `elt-swe` with `SWE_REX=1` in the DuckDB build | `elt-swe-duckdb:latest` |
| JoyAgent | `elt-swe-joyagent` | `elt-swe-joyagent-duckdb:latest` |
| DeepAnalyze | `elt-swe` | `elt-swe-deepanalyze-duckdb:latest` |

Build each image from its runner's base. For example, Claude and OpenHands default to [restricted networking](../agents/README.md#restricted-networking-for-claude-and-openhands). Add the offline dependencies **after** adding the database adapter. The restricted policy needs the existing host network guard. DuckDB adds no remote warehouse endpoint.

```sh
docker build -t elt-swe-claude agents/claude_agent/elt-swe-claude
docker build --build-arg BASE_IMAGE=elt-swe-claude -t elt-claude-duckdb:latest \
  -f setup/duckdb/Agent.Dockerfile setup
docker build --build-arg BASE_IMAGE=elt-claude-duckdb:latest -t elt-claude-duckdb:restricted \
  -f agents/common/offline-deps.Dockerfile agents/common
```

Use `--duckdb-image` for a prepared image with a different tag. JoyAgent needs its [separate Genie service](../agents/joyagent/README.md) and an explicit `--model`. Its DataAgent variant requires a server database. Transformation-only clones and cloud credential or namespace overrides are unsupported for local files. The separate Spider launcher is unchanged.

## 4. Declare the reference policy and run one task

Choose the policy **before** the first attempt. See [how to build and review private references](DUCKDB_REFERENCES.md). The distribution contains grading queries and a worked example. Keep the full solution corpus private.

* For native scoring, set `GT` to the approved DuckDB reference directory and `OUTPUT_PIN` to the previously recorded SHA-256 of its `duckdb-references.json`.
* For compatibility scoring, replace `--reference-set duckdb --manifest-sha256 "$OUTPUT_PIN"` in both commands with `--reference-set snowflake` and point `GT` at the [pinned Snowflake v5 files](../evaluation/snowflake-v5.json). Label these results **DuckDB execution with Snowflake references**.
* Use `CONTENT` and `CONTENT_PIN` for a separate, verified source-content receipt. For a live study, build it from trusted, independent syncs using the same connector settings. An archive-based receipt measures the staged representation. Without the content check, the report explicitly says `counts_only`.

Set `RUN` to a new identifier and `MODEL` to the selected model. The following launch uses model credentials and may incur charges. Keep the input, output, snapshot and Airbyte directories separate.

```sh
python agents/run.py codex --destination duckdb --only trains --model "$MODEL" \
  --test_path "$WORK/inputs" --output_dir "$WORK/outputs" \
  --warehouse-root "$WORK/snapshots" --run-id "$RUN" \
  --reference-set duckdb --manifest-sha256 "$OUTPUT_PIN" --content-sha256 "$CONTENT_PIN"
```

Check that a real Terraform apply, source discovery, successful sequential syncs and dbt run occurred. Preserve the job IDs, image digests, Git revision, prompt and budget with the experiment. A dry run or a connector replay does not establish end-to-end service readiness.

* Run the same command again to verify and skip a terminal result. A changed result or file fails verification.
* For an interruption, stop earlier Airbyte jobs and workers first. Add `--resume-attempt ID` with one explicit `--only TASK` to resume that unfinished workspace. Resume preserves working files and the database. It starts a new solver session.
* Use `--overwrite` to start a fresh empty attempt. Earlier attempts stay outside the new worker mount. Use a new run ID for different settings or inputs.

## 5. Grade after shutdown

```sh
python evaluation/eva.py --db-type duckdb --only trains --folder "$RUN" \
  --warehouse-root "$WORK/snapshots" --run-id "$RUN" \
  --gt-folder "$GT" --reference-set duckdb --manifest-sha256 "$OUTPUT_PIN" \
  --content-reference "$CONTENT" --content-sha256 "$CONTENT_PIN"
```

Read `evaluation/agent_results/<RUN>/report.json` alongside `stage1_content.json`, `references.json` and `stage2.json`. Regrading runs fresh queries. A missing or interrupted snapshot, stale receipt, file change or pin mismatch blocks a valid final report. A source failure blocks transformation credit for that task.

For the full run, omit `--only trains` from both commands and use `--limit 0` on the launcher. Keep the denominators at 100 tasks and 202 models. Record any interrupted, missing or retried attempts separately. Compare agent solve rates only across equivalent inputs, prompts, budgets and reference policies.

### Regression checks

```sh
python -m pytest -q evaluation/test_*.py agents/tests/test_duckdb*.py
python -m unittest discover -s setup -p 'test_duckdb*.py'
python -m unittest discover -s setup/tests
python -m unittest discover -s tests -p 'test_network_*.py'
python -m unittest discover -s elt-docker/rest_api
```

The network tests use Linux. The REST tests use the server's Flask and pandas dependencies. Run the offline smoke test after changes to the connector, image, mount or dbt profile. The [paired benchmark](../setup/duckdb/benchmark.py) accepts `--csv`, `--rows`, `--runs` and `--checkpoint-every`. It checks payload agreement and checkpoint order on fresh files with networking disabled.

### Compare writer speed and resource use

Use the same machine and keep other workloads stable. Pick a private CSV with a header and at least one data row. If the CSV is shorter than the requested row count, the benchmark cycles through it. Omit `--csv` to use generated data. The two destination images must already exist locally for the same platform.

```sh
python setup/duckdb/benchmark.py --csv "$CSV" --rows 100000 --runs 3 \
  --checkpoint-every 10000 > "$WORK/writer.json"
python setup/duckdb/check_benchmark.py "$WORK/writer.json" \
  --min-speedup 1 --min-savings-pct 0
```

The [report checker](../setup/duckdb/check_benchmark.py) recomputes the medians from the trials. It reports baseline wall time divided by candidate wall time. Savings compare CPU time, peak resident memory and closed database bytes separately. Negative savings indicate an increase. Network traffic and agent performance are outside the measurement.

The example requires the candidate to match or beat the paired baseline on all four measures. Omit both limits for a report only. To compare against a previous candidate, add `--against "$WORK/previous-writer.json"`. The input hashes, source, row count, checkpoint interval, platform and container limits must match. Host contention can still affect timing. Choose limits before collecting results and retain every trial. Exit 0 indicates the requested limits passed, exit 1 identifies missed limits and exit 2 indicates an invalid comparison.
