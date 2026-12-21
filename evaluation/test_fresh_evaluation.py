"""Exercise the native evaluator with a changing warehouse and the same run name."""

import json
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
from db_connectors import BaseConnector
from eva_stage1 import evaluate_stage1
from eva_stage2 import evaluate_stage2, load_sort_keys


class FreshEvaluation(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.gold = root / "gold"
        self.reference = self.gold / "trains/trains.csv"
        self.reference.parent.mkdir(parents=True)
        self.reference.write_text("train_id,direction\n1,east\n")
        self.output = Path("agent_results/example")
        self.db = Mock()
        self.db.export_mart = BaseConnector.export_mart.__get__(self.db)
        self.db._norm = str.lower
        self.db.list_tables.return_value = ["train"]
        self.db.table_size.return_value = 1
        self.db.fetch_table.return_value = pd.DataFrame({"train_id": [1], "direction": ["east"]})

    def load(self):
        evaluate_stage1("example", "db", self.db, {"trains": {"train": 1}}, ["trains"])

    def grade(self):
        return evaluate_stage2("example", self.db, gt_folder=self.gold)

    def test_sort_keys_are_independent_of_the_callers_working_directory(self):
        Path("sort_key.json").write_text('{"trains":{"trains":["direction"]}}')
        self.assertEqual(load_sort_keys()["trains"]["trains"], ["train_id"])
        self.load()
        self.assertEqual(self.grade()["trains"]["trains"]["sort_keys"], ["train_id"])
        with self.assertRaises(FileNotFoundError):
            load_sort_keys("missing.json")
        Path("bad.json").write_text("broken")
        with self.assertRaises(json.JSONDecodeError):
            load_sort_keys("bad.json")

    def test_changed_value_forces_fresh_query(self):
        self.load()
        self.assertTrue(self.grade()["trains"]["trains"]["match"])
        self.db.fetch_table.return_value.loc[0, "direction"] = "west"
        self.assertFalse(self.grade()["trains"]["trains"]["match"])
        self.assertEqual(self.db.fetch_table.call_count, 2)

    def test_failed_query_cannot_pass_from_old_csv(self):
        self.load()
        self.grade()
        self.db.fetch_table.side_effect = RuntimeError("unavailable")
        self.assertEqual(self.grade()["trains"]["trains"]["status"], "error")
        self.assertFalse((self.output / "trains/trains.csv").exists())

    def test_failed_load_clears_successes_and_never_queries_marts(self):
        self.load()
        self.grade()
        self.db.table_size.return_value = 0
        self.load()
        self.assertFalse((self.output / "stage2.json").exists())
        self.assertEqual(self.grade(), {})
        self.assertEqual(json.loads((self.output / "stage2.json").read_text()), {})
        self.db.fetch_table.assert_called_once()

    def test_interrupted_stage_one_leaves_no_partial_success(self):
        self.load()
        self.db.table_size.side_effect = RuntimeError("lost connection")
        with self.assertRaises(RuntimeError):
            self.load()
        self.assertFalse((self.output / "results.log").exists())

    def test_missing_or_overlapping_reference_cannot_supply_a_grade(self):
        self.load()
        self.grade()
        with self.assertRaises(ValueError):
            evaluate_stage2("example", self.db, gt_folder=self.output.resolve())
        self.reference.unlink()
        with self.assertRaises(FileNotFoundError):
            self.grade()
        self.assertEqual(json.loads((self.output / "stage2.json").read_text()), {})


class CloudDefaults(unittest.TestCase):
    def test_cloud_selection_and_database_overrides(self):
        from unittest.mock import patch

        import eva

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        counts = root / "table.json"
        counts.write_text('{"example": {"input": 1}}')
        credential = root / "credential.json"
        credential.write_text('{"database": "original"}')
        self.enterContext(patch.object(eva, "EVALUATION_DIR", root))
        with patch.object(eva, "get_connector") as connect, patch.object(eva, "evaluate") as grade:
            for backend, db, expected in (
                ("snowflake", None, "elt"),
                ("databricks", None, "elt"),
                ("redshift", None, "original"),
                ("redshift", "override", "override"),
                ("databricks", "other", "other"),
            ):
                with self.subTest(backend=backend, database=db):
                    cli = [
                        "--folder",
                        "fixture",
                        "--db-type",
                        backend,
                        "--credential",
                        str(credential),
                    ]
                    if db:
                        cli += ["--database", db]
                    eva.main(cli)
                    args = grade.call_args.args[0]
                    self.assertEqual(args.rule, "typed")
                    self.assertEqual(args.database, expected)
                    self.assertEqual(args.gt_folder.name, "gt_" + backend)
                    self.assertEqual(
                        connect.call_args.args[1]["database"],
                        expected if backend == "redshift" else "original",
                    )
