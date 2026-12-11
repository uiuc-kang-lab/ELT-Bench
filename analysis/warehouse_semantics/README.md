# Warehouse-specific semantics analysis (Table 6)

## Requirements and inputs

- Linux, Python 3.10+, and an authenticated Codex CLI with access to
  `gpt-6-astra`. No additional Python packages are required.
- Claude trajectories and final SQL for 100 tasks on each warehouse,
  the ELT-Bench task inputs, and an audit replay archive containing
  `scoring_inventory.json`. These inputs are not included in the repository.

Run all commands below from `analysis/warehouse_semantics/`.

## 1. Prepare inputs

Replace the three input paths with your local directories:

```bash
python prepare_input.py --all \
  --audit-root /path/to/audit-replays \
  --trajectory-root /path/to/claude-trajectories-and-sql \
  --inputs-root /path/to/ELT-Bench \
  --output-dir prepared/cohort \
  --max-payload-characters 2097152
```

## 2. Run the analysis

Use the numbered format for 98 tasks and the packed format for Mailchimp and
Marketo to fit the request-size limit. Create the manifests and protocol copies
once, before starting a new run:

```bash
python - <<'PY'
import copy
import json
import shutil
from pathlib import Path

source = Path("prepared/cohort/manifest.json").resolve()
original = json.loads(source.read_text())
groups = {
    "numbered_98": (lambda task: task not in {"mailchimp", "marketo"}, "protocols/numbered", 98),
    "packed_2": (lambda task: task in {"mailchimp", "marketo"}, "protocols/packed", 2),
}
Path("prepared/manifests").mkdir(parents=True, exist_ok=False)
for name, (wanted, protocol, count) in groups.items():
    manifest = copy.deepcopy(original)
    manifest["targets"] = [t for t in manifest["targets"] if wanted(t["task_id"])]
    assert len(manifest["targets"]) == count
    for target in manifest["targets"]:
        path = Path(target["payload_path"])
        target["payload_path"] = str(path if path.is_absolute() else (source.parent / path).resolve())
    Path(f"prepared/manifests/{name}.json").write_text(json.dumps(manifest, indent=2) + "\n")
    shutil.copytree(protocol, f"runs/{name}/protocol_snapshot")
PY
```

Run the groups sequentially. Add `--dry-run` to either command to check inputs
without model calls. Keep `--effort high` explicit; the runner defaults to
`ultra`.

```bash
python runs/numbered_98/protocol_snapshot/run.py \
  --manifest prepared/manifests/numbered_98.json --output-dir runs/numbered_98 \
  --model gpt-6-astra --effort high --concurrency 16 \
  --max-input-characters 1048576 --max-attempts 2

python runs/packed_2/protocol_snapshot/run.py \
  --manifest prepared/manifests/packed_2.json --output-dir runs/packed_2 \
  --model gpt-6-astra --effort high --concurrency 2 \
  --max-input-characters 1048576 --max-attempts 2
```

To resume, repeat only the run commands; accepted tasks are reused. Do not run
two processes against the same output directory. If inputs or protocol files
change, use new directories throughout.

## 3. Aggregate and export

```bash
python -B aggregate_run_set.py \
  --manifest prepared/cohort/manifest.json \
  --run-dir runs/numbered_98 --run-dir runs/packed_2 \
  --output-dir reports/verified

python -B export_table7.py \
  --report-dir reports/verified --output-dir reports/table6
```

Export requires all 100 tasks and 606 model–warehouse records; do not use
`--allow-partial` for the paper table. Use a new or empty export directory.
The table files are `reports/table6/table7.{md,csv,tex}`;
`table7` in the script and filenames is the numbering from an earlier draft.
