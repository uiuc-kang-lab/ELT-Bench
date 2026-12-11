"""Offline input-validation, sampling, historical-regression and CLI tests."""

import contextlib
import csv
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

import bootstrap as subject

HERE = Path(__file__).resolve().parent


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.models, self.stage1 = subject.load_inputs(
            HERE / "paper_inputs/model_outcomes.csv", HERE / "paper_inputs/task_stage1_outcomes.csv")

    def test_historical_full_precision_regression(self):
        rows, summary = subject.compute(self.models, self.stage1)
        with (HERE / "reference/bootstrap_results.csv").open() as stream:
            expected = list(csv.DictReader(stream))
        self.assertEqual(len(rows), len(expected))
        for actual, old in zip(rows, expected):
            self.assertEqual(actual["comparison"], old["comparison"])
            for key in old:
                if key == "comparison":
                    continue
                if old[key] == "":
                    self.assertIsNone(actual[key])
                else:
                    self.assertAlmostEqual(actual[key], float(old[key]), delta=1e-12)
        self.assertEqual([r["disagreeing_models"] for r in summary["raw"]], [48, 43, 43, 46])
        self.assertEqual([r["SRDT"] for r in summary["runs"]], [128, 114, 133, 117])
        self.assertEqual([r["SRDEL"] for r in summary["runs"]], [100, 99, 100, 98])
        self.assertEqual(summary["replicate_model_count"], {"min": 149, "median": 201, "max": 252})
        self.assertEqual(summary["rng"], "PCG64")

    def test_packaged_hashes(self):
        manifest = json.loads((HERE / "provenance.json").read_text())
        for name, record in manifest["files"].items():
            folder = "reference" if name == "bootstrap_results.csv" else "paper_inputs"
            self.assertEqual(hashlib.sha256((HERE / folder / name).read_bytes()).hexdigest(),
                             record["packaged_sha256"])

    def test_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            models = [dict(row) for row in self.models]
            stage1 = [dict(row) for row in self.stage1]
            mp, sp = root / "models.csv", root / "stage1.csv"
            subject.write_csv(mp, models)
            subject.write_csv(sp, stage1)
            with self.assertRaisesRegex(ValueError, "unique model"):
                subject.load_inputs(mp, sp, expected_models=203)
            models.append(dict(models[0]))
            subject.write_csv(mp, models)
            with self.assertRaises(ValueError):
                subject.load_inputs(mp, sp)
            models.pop()
            models[0]["SF1"] = "NA"
            subject.write_csv(mp, models)
            with self.assertRaisesRegex(ValueError, "no imputation"):
                subject.load_inputs(mp, sp)
            models[0]["SF1"] = "pass"
            stage1[0]["SF1"] = "fail"
            subject.write_csv(mp, models)
            subject.write_csv(sp, stage1)
            with self.assertRaisesRegex(ValueError, "Stage-1-failed"):
                subject.load_inputs(mp, sp)
            stage1.pop()
            subject.write_csv(sp, stage1)
            with self.assertRaisesRegex(ValueError, "unique tasks"):
                subject.load_inputs(mp, sp)

    def test_duplicate_headers_and_empty_cells(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.csv"
            path.write_text("task_id,SF1,SF2,DB,RS,RS\na,pass,pass,pass,pass,pass\n")
            with self.assertRaisesRegex(ValueError, "duplicate columns"):
                subject.read_csv(path, ["task_id", *subject.RUNS])
            path.write_text("task_id,SF1,SF2,DB,RS\na,pass,pass,pass,\n")
            with self.assertRaisesRegex(ValueError, "empty cells"):
                subject.read_csv(path, ["task_id", *subject.RUNS])

    def test_pairing_variable_cluster_sizes_and_repeats(self):
        # One task has 1 model; the other has 3. Raw disagreement is 25%, NOT 50%.
        models = [{"task_id": "a", "model_id": "m", "SF1": "pass", "SF2": "fail",
                   "DB": "fail", "RS": "pass"}]
        models += [{"task_id": "b", "model_id": str(i), "SF1": "pass", "SF2": "pass",
                    "DB": "pass", "RS": "fail"} for i in range(3)]
        stage1 = [{"task_id": task, **{run: "pass" for run in subject.RUNS}}
                  for task in ("a", "b")]
        rows, summary = subject.compute(models, stage1, 100, 42)
        self.assertEqual(rows[0]["model_disagreement_pct"], 25)
        self.assertEqual(rows[1]["delta_ci_low_pp"], 0)
        self.assertEqual(rows[1]["delta_ci_high_pp"], 0)
        self.assertEqual(summary["replicate_model_count"]["min"], 2)
        self.assertEqual(summary["replicate_model_count"]["max"], 6)
        # Independent explicit expansion of the same sampled tasks.
        indices = np.random.default_rng(42).integers(0, 2, size=(100, 2))
        rates = []
        for draw in indices:
            expanded = [row for index in draw for row in models if row["task_id"] == ("a", "b")[index]]
            rates.append(100 * sum(row["SF1"] != row["SF2"] for row in expanded) / len(expanded))
        lo, hi = np.percentile(rates, [2.5, 97.5], method="linear")
        self.assertAlmostEqual(rows[0]["ci_low_pct"], lo)
        self.assertAlmostEqual(rows[0]["ci_high_pct"], hi)

    def test_order_invariance_and_seed(self):
        rows, _ = subject.compute(self.models, self.stage1, 50, 19)
        repeated, _ = subject.compute(list(reversed(self.models)), list(reversed(self.stage1)), 50, 19)
        self.assertEqual(rows, repeated)

    def test_invalid_parameters(self):
        for replicates, seed in [(1, 0), (10, -1)]:
            with self.assertRaises(ValueError):
                subject.compute(self.models, self.stage1, replicates, seed)

    def test_cli_outputs_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "out"
            args = ["--output-dir", str(dest), "--replicates", "25"]
            with contextlib.redirect_stdout(io.StringIO()):
                subject.main(args)
            metadata = json.loads((dest / "summary.json").read_text())
            self.assertEqual(metadata["seed"], 20261025)
            self.assertEqual(metadata["models"], 202)
            self.assertTrue((dest / "table9.md").exists())
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                subject.main(args)


if __name__ == "__main__":
    unittest.main()
