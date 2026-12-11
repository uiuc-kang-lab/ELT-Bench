# Error-recovery analysis (Table 10)

## Requirements and inputs

- Linux, Python 3.10+, and an authenticated Codex CLI with access to
  `gpt-6-astra`. No additional Python packages are required.
- The 500 raw trajectory files listed in [cohort.json](cohort.json), arranged
  at its relative source paths. These files are not included in the repository.

The cohort has 100 tasks per group: Claude Opus 4.7 on Snowflake, Databricks
and Redshift, plus OpenHands Kimi K3 and GLM-5.3 on Snowflake.

Run all commands below from `analysis/error_recovery/`.

## 1. Prepare trajectories

Prepare the selected files sequentially into one manifest:

```bash
python3 - <<'PY'
import json
import subprocess
import sys
from pathlib import Path

cohort = json.loads(Path("cohort.json").read_text())
for item in cohort["trajectories"]:
    subprocess.run(
        [
            sys.executable, "prepare_input.py",
            "--source", item["source"],
            "--group", item["group"],
            "--task", item["task"],
            "--expected-source-sha256", item["source_sha256"],
            "--output-dir", "prepared/cohort",
            "--compact",
        ],
        check=True,
    )
PY
```

For your own files, call `prepare_input.py` with the corresponding source,
group and task, using the same output directory sequentially. Each source must
contain the original `trajectory` array. The group names are
`opus_snowflake`, `opus_databricks`, `opus_redshift`,
`kimi_snowflake` and `glm_snowflake`.

## 2. Check and run

The first command checks prepared inputs without model calls; the second
runs the annotation. Keep `--effort high` explicit.

```bash
python3 run.py \
  --manifest prepared/cohort/manifest.json \
  --output-dir runs/cohort \
  --concurrency 16 --dry-run

python3 run.py \
  --manifest prepared/cohort/manifest.json \
  --output-dir runs/cohort \
  --model gpt-6-astra --effort high \
  --concurrency 16 --max-attempts 2 --timeout 1800
```

Repeat the run command to resume; accepted annotations are reused.
Do not run two processes against the same output directory. Use a new
directory after changing the inputs, prompt, model, runner or CLI.

## 3. Aggregate and export

```bash
python3 aggregate.py \
  --manifest prepared/cohort/manifest.json \
  --results runs/cohort/fresh_results \
  --provenance runs/cohort/fresh_provenance \
  --output-dir runs/cohort/aggregated

python3 export_table.py \
  --table runs/cohort/aggregated/table.json
```

Outputs are in `runs/cohort/aggregated/`, including `table_wide.csv`
and `table.tex`. The exporter requires 500 validated trajectories,
100 per group, and refuses to overwrite existing exports.

For a smaller cohort, add `--allow-partial` to the aggregation command.
Partial outputs cannot be passed to the full-table exporter.
