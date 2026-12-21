"""Summarize a paired DuckDB benchmark and optionally enforce resource budgets.

By default compare the two images in one report. With --against, compare the
candidate in each report after verifying workload and resource limits.
"""

import argparse
import json
import math
import re
import statistics
import sys
from pathlib import Path

METRICS = ("wall_s", "cpu_s", "peak_rss_kib", "database_bytes")
WORKLOAD = (
    "input_sha256",
    "rows",
    "input_bytes",
    "checkpoint_every",
    "source",
    "platform",
    "cpus",
    "memory_bytes",
    "network",
)


def medians(data):
    trials = data["trials"]
    if not isinstance(trials, list) or not trials:
        raise ValueError("Expected at least one trial")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", data["image"]):
        raise ValueError("Missing Docker image digest")
    result = {}
    for metric in METRICS:
        values = [row[metric] for row in trials]
        if any(type(v) not in (float, int) or not math.isfinite(v) or v <= 0 for v in values):
            raise ValueError(f"Invalid {metric} measurement")
        value = statistics.median(values)
        recorded = data["median"][metric]
        if type(recorded) not in (int, float) or not math.isfinite(value) or value != recorded:
            raise ValueError(f"Recorded median differs from trials for {metric}")
        result[metric] = value
    return result


def read(path):
    data = json.loads(path.read_bytes())
    workload = {key: data[key] for key in WORKLOAD}
    if workload["source"] == "CSV":
        workload["csv_sha256"] = data["csv_sha256"]
    elif workload["source"] != "generated":
        raise ValueError("Unknown workload")
    for k in ("rows", "input_bytes", "checkpoint_every", "cpus", "memory_bytes"):
        if type(workload[k]) is not int or workload[k] <= 0:
            raise ValueError(f"Invalid {k}")
    for k in ("input_sha256", "csv_sha256"):
        if k in workload and not re.fullmatch("[a-f0-9]{64}", workload[k]):
            raise ValueError(f"Invalid {k}")
    if (
        not isinstance(workload["platform"], str)
        or not workload["platform"]
        or workload["network"] != "none"
    ):
        raise ValueError("Expected a platform and disabled networking")
    if len(data["baseline"]["trials"]) != len(data["candidate"]["trials"]):
        raise ValueError("Unpaired trials")
    for label in ("baseline", "candidate"):
        data[label]["median"] = medians(data[label])
    return workload, data


def compare(current, previous=None):
    workload, run = read(current)
    before = run["baseline"]
    if previous is not None:
        original, prior = read(previous)
        if original != workload:
            differences = sorted(
                k for k in workload.keys() | original.keys() if workload.get(k) != original.get(k)
            )
            raise ValueError("Mismatched workload or limits in " + ", ".join(differences))
        before = prior["candidate"]
    after = run["candidate"]
    a, b = before["median"], after["median"]
    speed = a["wall_s"] / b["wall_s"]
    savings = {k: 100 * (a[k] - b[k]) / a[k] for k in METRICS[1:]}
    if not all(math.isfinite(v) for v in (speed, *savings.values())):
        raise ValueError("Non-finite performance ratio")
    return {
        "workload": workload,
        "comparison": "previous_candidate" if previous else "paired_baseline",
        "before": {"image": before["image"], "trials": len(before["trials"]), "median": a},
        "after": {"image": after["image"], "trials": len(after["trials"]), "median": b},
        "speedup": speed,
        "savings_pct": savings,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="JSON output of benchmark.py")
    parser.add_argument("--against", type=Path, help="Earlier JSON report from the same workload")
    parser.add_argument("--min-speedup", type=float, help="Required wall-time speedup factor")
    parser.add_argument(
        "--min-savings-pct",
        type=float,
        help="Minimum percent saved for each of CPU time, peak RSS and file bytes",
    )
    args = parser.parse_args(argv)
    speed, savings = args.min_speedup, args.min_savings_pct
    if speed is not None and (not math.isfinite(speed) or speed <= 0):
        parser.error("--min-speedup must be finite and positive")
    if savings is not None and (not math.isfinite(savings) or savings > 100):
        parser.error("--min-savings-pct must be finite and at most 100")
    try:
        result = compare(args.report, args.against)
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        parser.error(f"Invalid benchmark report ({exc})")
    missed = []
    if speed is not None and result["speedup"] < speed:
        missed.append("wall_s")
    if savings is not None:
        missed.extend(k for k, pct in result["savings_pct"].items() if pct < savings)
    result["required"] = {"min_speedup": speed, "min_savings_pct": savings}
    result["missed"] = missed
    print(json.dumps(result, indent=2, allow_nan=False))
    return int(bool(missed))


if __name__ == "__main__":
    sys.exit(main())
