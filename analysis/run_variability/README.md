# Run-to-run and cross-warehouse variability (Table 9)

Requires Python 3.10+. Run from the repository root:

```bash
python -m pip install -r analysis/run_variability/requirements.txt
python analysis/run_variability/bootstrap.py
```

The default command uses the bundled inputs in `paper_inputs/`, with
10,000 bootstrap resamples and seed `20261025`. Output is written to
`analysis/run_variability/reports/table9/`. If that directory already exists,
choose a new one with `--output-dir`.

## Use your own inputs

Prepare two CSV files with these columns:

- Model outcomes: `task_id,model_id,SF1,SF2,DB,RS`.
- Stage 1 outcomes: `task_id,SF1,SF2,DB,RS`.

SF1/SF2 are two Snowflake runs; DB and RS are Databricks and Redshift.
Use `pass` or `fail` for every outcome. Every model of a task that failed
Stage 1 must be marked `fail`.

```bash
python analysis/run_variability/bootstrap.py \
  --models /path/to/model_outcomes.csv \
  --stage1 /path/to/task_stage1_outcomes.csv \
  --replicates 10000 --seed 20261025 \
  --output-dir /path/to/new-report
```

The default cohort is 100 tasks and 202 models. For another cohort, set
`--expected-tasks` and `--expected-models` accordingly.
