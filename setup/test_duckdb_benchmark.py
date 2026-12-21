"""Exercise the benchmark gate without Docker, model access or a timing dependency."""

import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

path = Path(__file__).parent / "duckdb/check_benchmark.py"
spec = importlib.util.spec_from_file_location("check_benchmark", path)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def sample(cost):
    def trial(v):
        return {"wall_s": v, "cpu_s": v / 2, "peak_rss_kib": v * 20, "database_bytes": v * 300}

    return {
        "image": "sha256:" + str(cost)[0] * 64,
        "median": trial(cost),
        "trials": [trial(cost + 1), trial(cost - 1), trial(cost)],
    }


def report():
    return {
        "source": "CSV",
        "input_sha256": "d" * 64,
        "csv_sha256": "e" * 64,
        "rows": 1000,
        "input_bytes": 54000,
        "checkpoint_every": 500,
        "platform": "linux/arm64",
        "memory_bytes": 2**31,
        "cpus": 1,
        "network": "none",
        "baseline": sample(8),
        "candidate": sample(4),
    }


class CheckBenchmark(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "current.json"
        self.previous = self.root / "previous.json"
        self.path.write_text(json.dumps(report()))

    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = check.main([str(self.path), *args])
        return code, json.loads(output.getvalue())

    def test_limits_are_inclusive_and_all_failures_are_reported(self):
        code, result = self.invoke("--min-speedup", "2", "--min-savings-pct", "50")
        self.assertEqual((code, result["missed"]), (0, []))
        self.assertEqual(result["speedup"], 2)
        self.assertEqual(result["savings_pct"]["peak_rss_kib"], 50)
        code, result = self.invoke("--min-speedup", "100", "--min-savings-pct", "99.9")
        self.assertEqual(code, 1)
        self.assertEqual(result["missed"], list(check.METRICS))

    def test_one_resource_regresses_while_wall_time_improves(self):
        data = report()
        for t in [*data["candidate"]["trials"], data["candidate"]["median"]]:
            t["database_bytes"] *= 3
        self.path.write_text(json.dumps(data))
        code, result = self.invoke("--min-speedup", "1", "--min-savings-pct", "0")
        self.assertEqual((code, result["missed"]), (1, ["database_bytes"]))
        self.assertEqual(result["savings_pct"]["database_bytes"], -50)
        self.assertEqual(self.invoke()[0], 0)

    def test_previous_candidate_is_the_comparison_point(self):
        data = report()
        data["candidate"] = sample(3)
        self.previous.write_text(json.dumps(data))
        code, result = self.invoke("--against", str(self.previous), "--min-speedup", "1")
        self.assertEqual((code, result["speedup"], result["missed"]), (1, 0.75, ["wall_s"]))
        self.assertEqual(result["comparison"], "previous_candidate")

    def test_different_fixtures_or_runtime_settings_cannot_be_compared(self):
        for field, value in [
            ("platform", "linux/amd64"),
            ("cpus", 2),
            ("checkpoint_every", 100),
            ("memory_bytes", 2**32),
            ("rows", 1010),
            ("input_sha256", "a" * 64),
            ("csv_sha256", "a" * 64),
            ("input_bytes", 54001),
            ("source", "generated"),
        ]:
            with self.subTest(field=field):
                data = report()
                data[field] = value
                self.previous.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, field):
                    check.compare(self.path, self.previous)

    def test_generated_input_needs_no_csv(self):
        data = report()
        data["source"] = "generated"
        del data["csv_sha256"]
        self.path.write_text(json.dumps(data))
        self.assertEqual(self.invoke()[0], 0)

    def test_median_changes_and_invalid_trials_are_rejected(self):
        data = report()
        data["candidate"]["median"]["cpu_s"] = 1
        self.path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "median"):
            check.compare(self.path)
        for value in (None, True, 0, -1, float("nan"), float("inf"), "10"):
            with self.subTest(value=value):
                data = report()
                data["candidate"]["trials"][0]["wall_s"] = value
                self.path.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, "wall_s"):
                    check.compare(self.path)
        data = report()
        data["baseline"]["trials"].pop()
        self.path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "Unpaired"):
            check.compare(self.path)

    def test_cli_exits_two_on_invalid_inputs(self):
        for option, value in [
            ("--min-speedup", "0"),
            ("--min-speedup", "nan"),
            ("--min-savings-pct", "101"),
            ("--min-savings-pct", "inf"),
            ("--against", str(self.previous)),
        ]:
            with self.subTest(option=option, value=value), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    self.invoke(option, value)
                self.assertEqual(raised.exception.code, 2)
