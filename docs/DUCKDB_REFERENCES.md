# Build independent DuckDB references

**Operator procedure.** Keep source databases, prior warehouse implementations, drafts, test results and reference files in a private location outside the checkout. Never pass them to a solver, include them in a task guide, mount them in a worker, or commit them. Use only independently reviewed transformations. An agent submission is ineligible even if it once received full credit.

Allow about 5 minutes to read this page. The runtime depends on the selected source files.

## 1. Prepare the private inputs

Install `evaluation/requirements-duckdb.txt` in a separate environment. Run the commands from the repository root with `umask 077`. Set `WORK` to an empty private directory and `ASSETS` to the benchmark distribution containing `data_db.zip`, `data_api.zip` and `flat_files/<file-id>.<format>`. Choose a small task using `TASK`. Omit `--only` for the complete 100-task roster.

```sh
python evaluation/duckdb_sources.py --assets "$ASSETS" \
  --output "$WORK/sources" --only "$TASK"
```

The loader checks source assignments and row counts against the benchmark. It retains CSV fields as strings until reviewed SQL applies the intended types. Empty fields become SQL nulls. For MongoDB only, the stage also maps the missing-value markers in the benchmark’s [pandas import](../setup/mongo.py) to nulls. The receipt records this as `mongo-pandas-v1`. The staged representation keeps a column for an absent field and preserves nonmissing CSV text. It does not reproduce pandas numeric inference or a live MongoDB sync. JSONL and Parquet use DuckDB readers. Inspect each `inputs.json` for field names, source hashes and the staged database digest. Row counts alone cannot prove content equality.

The optional `--supplement DIR` accepts these private inputs.

* `DIR/flat_files/<file-id>.<format>` supplies a **missing** flat file named by the checked-out configuration. Verify its origin separately.
* `DIR/postgres/<task>/<stream>.csv` supplies a typed export of a PostgreSQL table loaded with the benchmark DDL. Record whether you used PostgreSQL `COPY ... TO STDOUT WITH (FORMAT CSV, HEADER TRUE)` or captured the source connector's records. A single-precision value can have different decimal representations in these exports.
* `DIR/custom_api/<task>/<stream>.csv` supplies the benchmark REST API's responses in the original CSV column order. Use the lower-case stream filename. Check every page and preserve identifiers and nulls. The server can change a value's representation when it parses the distributed CSV.

For either CSV export, the loader verifies the header and row count and records both the original and export digests. Independently verify the origin, configuration and completeness of each capture before using it. An export only applies to its own source family. A staged digest describes the chosen representation. Use a separate pinned content reference from trusted end-to-end syncs to certify a live benchmark.

## 2. Use existing SQL as review material

The queries under `evaluation/sql` read completed tables for grading. The repository ships a worked example in `example/retails`. [The release omits the full solution corpus](../REPRODUCE.md). Keep any independently obtained Snowflake, Databricks or Redshift implementations under separate directories with paths `<task>/<model>.sql`. Supply the dialects you have.

```sh
python evaluation/duckdb_reference_sql.py \
  --reference-sql "snowflake=$SF_SQL" \
  --reference-sql "databricks=$DBX_SQL" \
  --reference-sql "redshift=$RS_SQL" \
  --output "$WORK/drafts" --only "$TASK"
```

The importer parses each implementation independently without executing it. It records missing files, rejected inputs, source dependencies and hashes in `drafts/inventory.json`. It supports literal `{{ source('raw', 'stream') }}` expressions. Compile custom dbt projects in a trusted environment first. Use an original source query for each model, inlining intermediate models as CTEs if necessary. The tool accepts a single read-only query over declared inputs.

### Related projects with multiple SQL files

For independent benchmark implementations that use intermediate models, supply a private JSON list. Set each root to the project's SQL directory. The label identifies the source project. Map a source only after checking its identity against the task. For example, if a project reads `raw.orders_data` and `{{ var('orders_input') }}` for the same declared stream `orders`, use the following structure with the actual task and paths.

```json
[
  {
    "task": "task_name",
    "label": "review-example",
    "root": "/private/project/models",
    "dialect": "duckdb",
    "sources": {"raw.orders_data": "orders", "var.orders_input": "orders"}
  }
]
```

```sh
python evaluation/duckdb_project_sql.py --projects "$WORK/projects.json" \
  --output "$WORK/project-drafts"
```

The resolver finds matching model filenames and inlines their dependencies as CTEs. It handles literal `ref`, `source` and mapped `var` calls, skips build folders, and never runs project code. It records input file hashes, bindings, stream names, draft hashes and review failures in `inventory.json`. Check every `missing` and `needs_review` entry. A matching filename or a successful translation provides no guarantee that two benchmarks share the same specification, filters or raw fields. Use only authorized reference projects. Keep answer exports, evaluation queries and agent submissions out of the project roots.

## 3. Review each transformation

Read the task definition and source schema. Check grain, joins, null handling, dates, decimal precision and tie-breaking. Where SQL is missing, write a new implementation from those specifications. Record the reasoning behind disagreements between dialects. Keep reviewed queries under `$WORK/reviewed/<task>/<model>.sql`. Use DuckDB syntax over `main` source tables. Keep these files separate from the generated drafts. Input model names are matched case-insensitively. The exported reference filenames always follow the case of the grading queries.

```sh
python evaluation/duckdb_gold.py --sources "$WORK/sources" \
  --sql-root "$WORK/reviewed" --output "$WORK/trusted" --only "$TASK"
```

This command checks the staged inputs, disables external access, creates the required output tables, and retains source rows as JSON. It writes a separate database and build receipt per task. It has no answer-file argument. Treat SQL and databases as trusted operator inputs. Parser checks and database settings do not provide process isolation for hostile code.

## 4. Verify and pin

Export into a **new** private directory with a unique version and the reviewed SQL revision. Keep partial runs clearly labeled as previews. The release roster comprises 100 tasks, 835 source streams and 202 outputs.

```sh
python evaluation/freeze_duckdb.py --trusted-dir "$WORK/trusted" \
  --output "$WORK/preview" --version "$VERSION" \
  --source-revision "$SQL_REVISION" --only "$TASK"
```

Compare outputs with the pinned warehouse releases and independently verify input content. Review every difference, including those between the published warehouses. Check deliberate errors as well as correct originals. A preview digest identifies a set of files. Approval requires the review evidence. Pin the approved manifest **before** any scored run. Keep earlier releases and their review records intact.

## 5. Check source values before awarding model credit

Build a separate content file and record its printed SHA-256 in the run settings. Use `--sources "$WORK/sources"` to check the archived source distribution offline. Use `--trusted-dir "$INDEPENDENT_LOADS"` instead for an independently validated Airbyte load with each source's live casts and key names. The report records which one you chose. A run against archived extracts cannot establish live sync fidelity.

```sh
python evaluation/eva_stage1_duckdb.py --sources "$WORK/sources" \
  --version "$VERSION" --output "$WORK/source-content.json" --only "$TASK"

python evaluation/eva.py --db-type duckdb --folder "$RUN" --only "$TASK" \
  --reference-set duckdb --gt-folder "$WORK/approved" \
  --manifest-sha256 "$OUTPUT_PIN" \
  --content-reference "$WORK/source-content.json" --content-sha256 "$CONTENT_PIN"
```

The default historical check only counts rows. Reports distinguish `counts_only` from `content`. A content pin in the launch record requires the matching manifest. A failed source check blocks every model for that task. Stage 2 reopens the retained snapshot, reruns each grading query, and checks that the snapshot and references stayed unchanged. The typed comparison aligns columns before sorting, matches declared keys exactly with equivalent decimal spellings, preserves padded IDs, and treats only empty CSV fields as missing. The historical `--rule rtol` uses the earlier numeric tolerances.

The `duckdb-flat-v1` content rule uses case-insensitive field names and sorts them. It ignores ingestion fields prefixed with `_airbyte_` and `_ab_`, plus MongoDB's `_id`. Only the payload is inspected. Numbers keep their original JSON token text, booleans use lowercase text, and JSON null stays distinct from a string. Nested objects and arrays are unsupported and fail closed. Each row is encoded as a compact UTF-8 JSON array, then hashed with SHA-256. The fingerprint covers the rule, columns, row count and sum of the full row hashes. Addition makes row order irrelevant and preserves duplicate counts.

The standard layout requires the same fields on every record. A trusted Airbyte load can also contain flat objects with varying fields. Some file connectors omit keys for missing values. In that case the publisher pins `duckdb-sparse-v1` and a separate probe on the affected stream. Each row encodes sorted pairs of field names and values. An omitted field, an explicit null and an empty string give distinct hashes. The union of field names is checked too. A graded run always uses the pinned layout. Staged releases require the standard layout.

After connector metadata is removed, a blank source row may have no remaining fields. In a trusted sparse stream this still contributes one row and one empty sequence of pairs. The stream must contain a named data field somewhere. An absent payload, a nested value and a wholly empty field inventory are rejected.

Keep these fingerprints private. They identify content for reproducibility and cannot attest to the origin of an input.

For a small source update, use `--reuse "$PREVIOUS" --reuse-sha256 "$PREVIOUS_PIN"` with a new version and output path. The previous release must cover the selected tasks using the same origin, configuration, rule, probe, counts and DuckDB version. Only unchanged database bytes can reuse their stream fingerprints. A changed database is read in full. A changed configuration or rule requires a fresh build.

### Diagnose an archive and connector mismatch

Compare data at the source boundary before running the transformation. Capture the connector image, declared source types, stream names, sync mode and input digests. Qualify captured files by both task and stream. Distinct streams can have names that differ only in capitalization on a case-insensitive filesystem.

* Verify that omitted columns really are empty in the source. Compare nulls, counts and duplicate multiplicities.
* Check date separators, timestamp precision, time zones, boolean encodings and the declared precision of numeric columns. Check the actual column order when an import assigns a header by position.
* If the trusted transformation needs a type projection, verify it against the source contract and record it separately. Keep the original payload and its unmodified source fingerprint. Never select a conversion by the model score.
* Keep the source and output pins independent. A passing output comparison alone cannot validate a load. A replay with synthetic checkpoints cannot establish that a scheduler can deliver those records.
