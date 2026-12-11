#!/usr/bin/env python3
"""Table 9 reproduction, adapted from the recovered 2026-10-25 script.

Preserves NumPy RNG, task ordering, paired sampling and percentile method.
Only reads pass/fail CSVs; never calls models or warehouses.
"""

import argparse
import csv
import hashlib
import json
import platform
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
RUNS = ("SF1", "SF2", "DB", "RS")
PAIRS = (("SF1", "SF2"), ("SF1", "DB"), ("SF1", "RS"), ("DB", "RS"))
SEED, REPLICATES = 20261025, 10000


def read_csv(path, fields):
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames is None or set(reader.fieldnames) != set(fields):
            raise ValueError(f"{path.name}: expected columns {fields}")
        if len(reader.fieldnames) != len(fields):
            raise ValueError(f"{path.name}: duplicate columns")
        rows = list(reader)
    for row in rows:
        if None in row or any(not isinstance(v, str) or not v.strip() for v in row.values()):
            raise ValueError(f"{path.name}: empty cells or malformed row")
        if any(row[run] not in ("pass", "fail") for run in RUNS):
            raise ValueError(f"{path.name}: outcomes must be pass or fail; no imputation")
    return rows


def load_inputs(models_path, stage1_path, expected_tasks=100, expected_models=202):
    models = read_csv(models_path, ["task_id", "model_id", *RUNS])
    stage1 = read_csv(stage1_path, ["task_id", *RUNS])
    keys = [(row["task_id"], row["model_id"]) for row in models]
    if len(models) != expected_models or len(set(keys)) != len(keys):
        raise ValueError(f"Expected {expected_models} unique model rows")
    tasks = [row["task_id"] for row in stage1]
    if (len(tasks) != expected_tasks or len(set(tasks)) != len(tasks)
            or set(tasks) != {row["task_id"] for row in models}):
        raise ValueError(f"Expected the same {expected_tasks} unique tasks in both inputs")
    lookup = {row["task_id"]: row for row in stage1}
    for row in models:
        for run in RUNS:
            if lookup[row["task_id"]][run] == "fail" and row[run] != "fail":
                raise ValueError(f"{run}: passing model in Stage-1-failed task {row['task_id']}")
    return models, stage1


def compute(models, stage1, replicates=REPLICATES, seed=SEED):
    if replicates < 2 or seed < 0:
        raise ValueError("Need at least two replicates and a nonnegative seed")
    tasks = sorted(row["task_id"] for row in stage1)
    if not models or not tasks:
        raise ValueError("Inputs must not be empty")
    tid = np.array([row["task_id"] for row in models])
    passed = {run: np.array([row[run] == "pass" for row in models]) for run in RUNS}
    n_t = np.array([(tid == task).sum() for task in tasks])
    if (n_t == 0).any():
        raise ValueError("Every sampled task must contain models")
    d_t = {pair: np.array([(passed[pair[0]] != passed[pair[1]])[tid == task].sum()
                          for task in tasks]) for pair in PAIRS}

    # Same RNG sequence and array shape as the historical script.
    # Repeated tasks keep their multiplicity, shared across all comparisons.
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(tasks), size=(replicates, len(tasks)))
    n_star = n_t[idx].sum(axis=1)
    draws = {pair: d_t[pair][idx].sum(axis=1) / n_star for pair in PAIRS}
    point = {pair: d_t[pair].sum() / n_t.sum() for pair in PAIRS}
    rows = []
    for pair in PAIRS:
        lo, hi = np.percentile(100 * draws[pair], [2.5, 97.5], method="linear")
        row = {
            "comparison": "–".join(pair),
            "model_disagreement_pct": float(100 * point[pair]),
            "ci_low_pct": float(lo), "ci_high_pct": float(hi),
            "boot_mean_pct": float(100 * draws[pair].mean()),
            "boot_sd_pct": float(100 * draws[pair].std(ddof=1)),
            "delta_vs_same_pp": None, "delta_ci_low_pp": None,
            "delta_ci_high_pp": None, "delta_boot_mean_pp": None,
            "delta_boot_sd_pp": None,
        }
        if pair != PAIRS[0]:
            delta = 100 * (draws[pair] - draws[PAIRS[0]])
            dlo, dhi = np.percentile(delta, [2.5, 97.5], method="linear")
            row.update(delta_vs_same_pp=float(100 * (point[pair] - point[PAIRS[0]])),
                       delta_ci_low_pp=float(dlo), delta_ci_high_pp=float(dhi),
                       delta_boot_mean_pp=float(delta.mean()),
                       delta_boot_sd_pp=float(delta.std(ddof=1)))
        rows.append(row)
    stats = [{"comparison": "–".join(pair), "disagreeing_models": int(d_t[pair].sum()),
              "models": len(models), "tasks_with_any_disagreement": int((d_t[pair] > 0).sum())}
             for pair in PAIRS]
    runs = [{"run": run, "SRDEL": sum(row[run] == "pass" for row in stage1),
             "SRDT": int(passed[run].sum())} for run in RUNS]
    summary = {"seed": seed, "replicates": replicates, "tasks": len(tasks),
               "models": len(models), "rng": type(rng.bit_generator).__name__,
               "percentile_method": "numpy.percentile, linear",
               "replicate_model_count": {"min": int(n_star.min()),
                                         "median": float(np.median(n_star)),
                                         "max": int(n_star.max())},
               "runs": runs, "raw": stats, "bootstrap": rows}
    return rows, summary


def write_csv(path, rows):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def table_markdown(rows):
    lines = ["# Table 9: model-level disagreement", "",
             "| Comparison | Disagreement (%) | 95% interval | Delta (pp) | 95% interval |",
             "|---|---:|---|---:|---|"]
    for row in rows:
        delta = (f"{row['delta_vs_same_pp']:+.1f} | "
                 f"[{row['delta_ci_low_pp']:+.1f}, {row['delta_ci_high_pp']:+.1f}]"
                 if row["delta_vs_same_pp"] is not None else "— | —")
        lines.append(f"| {row['comparison']} | {row['model_disagreement_pct']:.1f} | "
                     f"[{row['ci_low_pct']:.1f}, {row['ci_high_pct']:.1f}] | {delta} |")
    lines += ["", "Delta is relative to SF1–SF2 using paired task samples.",
              "Intervals are conditional on the observed runs, not evidence of equivalence.",
              "For historical inputs: RS Stage 1 for 26 revised tasks was not independently",
              "verifiable locally; the 74 unchanged tasks in SF1/SF2 span machines and times.", ""]
    return "\n".join(lines)


def file_record(path):
    # Do not export local user/machine directory names.
    return {"filename": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, default=HERE / "paper_inputs/model_outcomes.csv")
    parser.add_argument("--stage1", type=Path, default=HERE / "paper_inputs/task_stage1_outcomes.csv")
    parser.add_argument("--output-dir", type=Path, default=HERE / "reports/table9")
    parser.add_argument("--replicates", type=int, default=REPLICATES)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--expected-tasks", type=int, default=100)
    parser.add_argument("--expected-models", type=int, default=202)
    args = parser.parse_args(argv)
    if args.output_dir.exists():
        parser.error("Output directory already exists; choose a new one")
    try:
        models, stage1 = load_inputs(args.models, args.stage1,
                                    args.expected_tasks, args.expected_models)
        rows, summary = compute(models, stage1, args.replicates, args.seed)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    summary["provenance"] = {"models": file_record(args.models),
                             "stage1": file_record(args.stage1),
                             "script": file_record(Path(__file__)),
                             "numpy_version": np.__version__,
                             "python_version": platform.python_version()}
    args.output_dir.mkdir(parents=True, exist_ok=False)
    write_csv(args.output_dir / "bootstrap_results.csv", rows)
    write_csv(args.output_dir / "raw_stats.csv", summary["raw"])
    write_csv(args.output_dir / "run_success_rates.csv", summary["runs"])
    (args.output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    (args.output_dir / "table9.md").write_text(table_markdown(rows))
    print(table_markdown(rows))
    print(f"Wrote {args.output_dir}")


if __name__ == "__main__":
    main()
