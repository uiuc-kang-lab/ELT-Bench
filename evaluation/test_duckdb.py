"""Run Stage 1 and Stage 2 against real local files in a disposable checkout."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb
import eva

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents"))
from common.duckdb_store import (
    DATABASE,
    SNOWFLAKE_MANIFEST,
    declare_run,
    digest,
    read_run,
    warehouse_attempt,
)
from db_connectors import get_connector
from duckdb_connector import map_query
from freeze_duckdb import MANIFEST, contract, freeze

HERE = Path(__file__).resolve().parent


def populate(path, *, direction="east", view=False):
    with duckdb.connect(str(path)) as db:
        kind = "VIEW" if view else "TABLE"
        db.execute(f"CREATE {kind} main._airbyte_raw_train AS SELECT 1 i UNION ALL SELECT 2")
        db.execute("CREATE SCHEMA elt_models")
        db.execute("CREATE TABLE elt_models.trains(train_id BIGINT, direction VARCHAR)")
        db.execute("INSERT INTO elt_models.trains VALUES (1, ?), (2, 'west')", [direction])


class DuckEvaluation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.ev = self.root / "evaluation"
        self.ev.mkdir()
        for p in HERE.glob("*.py"):
            if not p.name.startswith("test"):
                shutil.copyfile(p, self.ev / p.name)
        (self.root / "agents").symlink_to(HERE.parent / "agents", target_is_directory=True)
        shutil.copytree(HERE / "sql/trains", self.ev / "sql/trains")
        shutil.copyfile(HERE / "sort_key.json", self.ev / "sort_key.json")
        model = self.root / "elt-bench/snowflake/trains/data_model.yaml"
        model.parent.mkdir(parents=True)
        model.write_text("models: [{name: trains, columns: [{name: train_id}, {name: direction}]}]")
        self.counts = self.ev / "table.json"
        self.counts.write_text('{"trains": {"train": 2}}')
        self.gt = self.root / "gt_snowflake"
        (self.gt / "trains").mkdir(parents=True)
        (self.gt / "trains/trains.csv").write_text("train_id,direction\n2,west\n1,east\n")
        (self.ev / SNOWFLAKE_MANIFEST).write_text(
            json.dumps(
                {
                    "dataset": "synthetic",
                    "revision": "fixture",
                    "files": {"trains/trains.csv": digest(self.gt / "trains/trains.csv")},
                }
            )
        )
        self.local = self.root / "airbyte"
        self.local.mkdir()
        self.store = self.root / "store"
        self.out = self.ev / "agent_results/run"
        self.db = self.root / DATABASE
        self.args = ["--db-type", "duckdb", "--folder", "run", "--gt-folder", str(self.gt)]
        self.file_args = ["--only", "trains", "--duckdb-file", str(self.db)]
        self.enterContext(patch.object(eva, "EVALUATION_DIR", self.ev))

    def run_file(self, *args):
        return eva.main([*self.args, *self.file_args, *args])

    def run_store(self, *args):
        return eva.main([*self.args, "--warehouse-root", str(self.store), *args])

    def test_separate_processes_and_compatibility_flags(self):
        populate(self.db)
        before = digest(self.db)
        for stage in ("1", "2"):
            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    self.ev / f"eva_stage{stage}.py",
                    "--db_type",
                    "duckdb",
                    "--folder",
                    "run",
                    "--gt_folder",
                    self.gt,
                    *self.file_args,
                ],
                check=True,
                cwd=self.root,
                stdout=subprocess.DEVNULL,
            )
        self.assertEqual(digest(self.db), before)
        result = json.loads((self.out / "stage2.json").read_text())
        self.assertTrue(result["trains"]["trains"]["match"])
        self.assertEqual(result["trains"]["trains"]["sort_keys"], ["train_id"])
        report = json.loads((self.out / "report.json").read_bytes())
        self.assertEqual(report["transformation_passed"], 1)
        self.assertFalse(report["reference_pinned_at_launch"])
        for name, expected in report["evidence_sha256"].items():
            self.assertEqual(digest(self.out / name), expected)
        self.assertEqual(
            json.loads((self.out / "references.json").read_text())["source"], "gt_snowflake"
        )

    def test_reopen_latest_or_select_old_attempt_and_reject_stale_stage1(self):
        with warehouse_attempt(self.store, "run", "trains", self.local, "a") as first:
            populate(first.work / DATABASE)
        self.assertTrue(self.run_store()["trains"]["trains"]["match"])
        with warehouse_attempt(self.store, "run", "trains", self.local, "b") as second:
            populate(second.work / DATABASE, direction="west")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.run_store("--stage", "2")
        self.assertFalse((self.out / "stage2.json").exists())
        self.assertFalse(self.run_store()["trains"]["trains"]["match"])
        report = json.loads((self.out / "report.json").read_bytes())
        self.assertEqual(report["tasks"]["trains"]["transformation"], "failed")
        self.assertTrue(
            self.run_store("--only", "trains", "--attempt-id", first.id)["trains"]["trains"][
                "match"
            ]
        )
        with warehouse_attempt(self.store, "run", "trains", self.local, "c"):
            pass
        self.assertEqual(self.run_store(), {})
        report = json.loads((self.out / "report.json").read_bytes())
        self.assertEqual(report["selected"], 1)
        self.assertEqual(report["load_passed"], 0)
        self.assertEqual(report["tasks"]["trains"]["transformation"], "blocked")
        self.assertIn("Error: trains", (self.out / "results.log").read_text())
        self.assertNotEqual(first.id, second.id)

    def test_mismatched_log_or_modified_file_needs_fresh_load_check(self):
        populate(self.db)
        self.run_file("--stage", "1")
        with (self.out / "results.log").open("a") as f:
            f.write("Success: fake\n")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.run_file("--stage", "2")
        self.run_file("--stage", "1")
        with duckdb.connect(str(self.db)) as d:
            d.execute("DELETE FROM main._airbyte_raw_train WHERE i=2")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.run_file("--stage", "2")
        self.assertEqual(self.run_file(), {})

    def test_missing_file_is_never_created_and_no_raw_views(self):
        with self.assertRaises(FileNotFoundError):
            self.run_file()
        self.assertFalse(self.db.exists())
        populate(self.db, view=True)
        self.assertEqual(self.run_file(), {})
        with self.assertRaisesRegex(ValueError, "Unknown task"):
            self.run_store("--only", "typo")

    def test_unreadable_view_cannot_read_external_files(self):
        populate(self.db)
        with duckdb.connect(str(self.db)) as db:
            db.execute("DROP TABLE elt_models.trains")
            db.execute(
                f"CREATE VIEW elt_models.trains AS SELECT * FROM read_csv('{self.gt}/trains/trains.csv')"
            )
        record = self.run_file()["trains"]["trains"]
        self.assertEqual(record["status"], "error")
        report = json.loads((self.out / "report.json").read_bytes())
        self.assertEqual(report["transformation_errors"], 1)
        self.assertEqual(report["tasks"]["trains"]["transformation"], "error")
        self.assertFalse((self.out / "trains/trains.csv").exists())

    def test_missing_and_extraneous_reference_tables_are_fatal(self):
        populate(self.db)
        extra = self.gt / "trains/pretend.csv"
        extra.write_text("a\n1\n")
        with self.assertRaisesRegex(ValueError, "reference set"):
            self.run_file()
        extra.unlink()
        (self.gt / "trains/trains.csv").unlink()
        with self.assertRaisesRegex(ValueError, "reference set"):
            self.run_file()

    def test_native_freeze_requires_correct_sources_and_preserves_provenance(self):
        trusted = self.root / "verified"
        trusted.mkdir()
        source = trusted / "trains.duckdb"
        populate(source)
        output = self.root / "gt_duckdb"
        counts = json.loads(self.counts.read_bytes())
        args = (trusted, output, ["trains"], counts, "v1", "fixture-revision", self.ev)
        with self.assertRaisesRegex(ValueError, "Wrong source count"):
            freeze(trusted, output, ["trains"], {"trains": {"train": 3}}, "v1", "fixture", self.ev)
        self.assertFalse(output.exists())
        pin = freeze(*args)
        self.assertEqual(pin, digest(output / MANIFEST))
        with self.assertRaises(FileExistsError):
            freeze(*args)
        populate(self.db)
        result = self.run_file("--gt-folder", str(output), "--manifest-sha256", pin)
        self.assertTrue(result["trains"]["trains"]["match"])
        meta = json.loads((self.out / "references.json").read_bytes())
        self.assertEqual(meta["manifest_sha256"], pin)
        self.assertEqual(meta["policy"], "duckdb")
        self.assertEqual(meta["source_revision"], "fixture-revision")
        with self.assertRaisesRegex(ValueError, "requested SHA-256"):
            self.run_file("--gt-folder", str(output), "--manifest-sha256", "0" * 64)
        self.assertFalse((self.out / "stage2.json").exists())
        csv = output / "trains/trains.csv"
        csv.chmod(0o600)
        csv.write_text(csv.read_text().replace("east", "bad"))
        with self.assertRaisesRegex(ValueError, "Frozen DuckDB reference differs"):
            self.run_file("--gt-folder", str(output))

    def test_no_policy_switch_or_incomplete_reference_columns(self):
        populate(self.db)
        self.run_file("--stage", "1")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.run_file("--stage", "2", "--reference-set", "duckdb")
        with self.assertRaisesRegex(ValueError, "frozen"):
            self.run_file("--reference-set", "duckdb")
        ref = self.gt / "trains/trains.csv"
        ref.write_text("train_id\n1\n2\n")
        with self.assertRaisesRegex(ValueError, "columns"):
            self.run_file()
        self.assertFalse((self.out / "stage2.json").exists())

    def test_bad_selection_invalidates_last_grade(self):
        populate(self.db)
        self.run_file()
        with self.assertRaisesRegex(ValueError, "Unknown task"):
            self.run_file("--only", "missing")
        for name in ("report.json", "stage2.json", "stage1.json", "results.log", "references.json"):
            self.assertFalse((self.out / name).exists())

    def test_snowflake_compatibility_checks_file_contents_and_the_manifest_pin(self):
        key = self.ev / SNOWFLAKE_MANIFEST
        settings = {"reference_set": "snowflake", "manifest_sha256": digest(key)}
        declare_run(self.store, "run", settings, {"trains": "a"})
        with warehouse_attempt(self.store, "run", "trains", self.local, "a") as attempt:
            populate(attempt.work / DATABASE)
        self.run_store()
        meta = json.loads((self.out / "references.json").read_bytes())
        self.assertEqual(meta["manifest_sha256"], settings["manifest_sha256"])
        self.assertEqual(meta["source_revision"], "fixture")
        self.assertTrue(
            json.loads((self.out / "report.json").read_bytes())["reference_pinned_at_launch"]
        )
        ref = self.gt / "trains/trains.csv"
        prior = ref.read_text()
        ref.write_text(prior.replace("west", "east"))
        with self.assertRaisesRegex(ValueError, "Snowflake v5 reference differs"):
            self.run_store()
        self.assertFalse((self.out / "report.json").exists())
        ref.write_text(prior)
        key.write_text(key.read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "requested SHA-256"):
            self.run_store()
        self.assertFalse((self.out / "stage2.json").exists())

    def test_declared_tasks_cannot_disappear_or_change_reference_policy(self):
        settings = {"reference_set": "snowflake", "agent": "swe", "model": "fixture"}
        declare_run(self.store, "run", settings, {"trains": "a"})
        with warehouse_attempt(self.store, "run", "trains", self.local, "a") as attempt:
            populate(attempt.work / DATABASE)
        self.assertTrue(self.run_store()["trains"]["trains"]["match"])
        with self.assertRaisesRegex(ValueError, "Reference policy"):
            self.run_store("--reference-set", "duckdb")
        with self.assertRaisesRegex(ValueError, "inputs changed"):
            declare_run(self.store, "run", settings, {"trains": "changed"})
        declare_run(self.store, "run", settings, {"books": "b"})
        self.assertEqual(set(read_run(self.store, "run")["tasks"]), {"trains", "books"})
        self.counts.write_text('{"books": {"authors": 1}, "trains": {"train": 2}}')
        with self.assertRaises(FileNotFoundError):
            self.run_store()
        self.assertFalse((self.out / "stage2.json").exists())
        self.run_store("--only", "trains")
        receipt = json.loads((self.out / "stage1.json").read_bytes())
        self.assertEqual(sorted(receipt["declared_run"]["tasks"]), ["books", "trains"])
        self.assertEqual(list(receipt["snapshots"]), ["trains"])
        report = json.loads((self.out / "report.json").read_bytes())
        self.assertEqual((report["declared"], report["selected"]), (2, 1))
        (self.store / "run/run.json").unlink()
        with self.assertRaisesRegex(ValueError, "Missing DuckDB run record"):
            self.run_store()

    def test_streamed_decimal_and_long_integer_are_preserved(self):
        populate(self.db)
        with duckdb.connect(str(self.db)) as db:
            db.execute(
                "CREATE TABLE elt_models.ids AS SELECT 9007199254740993::BIGINT AS key, "
                "1234567890123456.12345::DECIMAL(26,5) AS amount"
            )
        con = get_connector("duckdb", {"file": self.db, "tasks": ["trains"]})
        self.addCleanup(con.close)
        out = self.root / "export.csv"
        con.export_mart(None, "trains", "ids", "SELECT * FROM trains.ids", out)
        self.assertEqual(out.read_text().splitlines()[1], "9007199254740993,1234567890123456.12345")

    def test_map_every_published_query_and_reject_unrelated_relations(self):
        for task in json.loads((HERE / "table.json").read_bytes()):
            with self.subTest(task=task):
                columns, queries, _ = contract(HERE, task)
                self.assertEqual(set(columns), set(queries))
        queries = list((HERE / "sql").glob("*/*.sql"))
        self.assertEqual(len(queries), 202)
        published = json.loads((HERE / SNOWFLAKE_MANIFEST).read_bytes())
        self.assertEqual(published["dataset"], "tttjjj/elt_bench")
        self.assertEqual(
            set(published["files"]),
            {f"{q.parent.name}/{q.stem}.csv" for q in queries},
        )
        for value in published["files"].values():
            self.assertRegex(value, "^[a-f0-9]{64}$")
        for p in queries:
            with self.subTest(query=p.name):
                task, sql = map_query(p.read_text(), p.parent.name, p.stem)
                self.assertEqual(task.casefold(), p.parent.name.casefold())
                self.assertIn("elt_models.", sql)
        for query in (
            "SELECT * FROM a.t",
            "DELETE FROM trains.trains",
            "SELECT * FROM db.trains.trains",
            "SELECT * FROM trains.trains; SELECT 1",
        ):
            with self.assertRaises(ValueError):
                map_query(query, "trains", "trains")

    def test_source_edit_blocks_the_right_mart_and_invalidates_separate_stage_two(self):
        from eva_stage1_duckdb import build

        trusted = self.root / "trusted"
        trusted.mkdir()
        path = trusted / "trains.duckdb"
        populate(path)
        with duckdb.connect(str(path)) as db:
            db.execute("""create or replace table main._airbyte_raw_train as
                 select json_object('id',i,'amt',cast('12345678901234567890.123' as decimal(30,3))) as _airbyte_data
                 from (values (1),(2)) as r(i)""")
        shutil.copyfile(path, self.db)
        ref = build(trusted, ["trains"], {"trains": {"train": 2}}, staged=False, version="fixture")
        manifest = self.root / "content.json"
        manifest.write_text(json.dumps(ref))
        args = ["--content-reference", str(manifest), "--content-sha256", digest(manifest)]
        self.assertTrue(self.run_file(*args)["trains"]["trains"]["match"])
        report = json.loads((self.out / "report.json").read_text())
        self.assertEqual(report["load_check"], "content")
        self.assertEqual(report["models_passed"], 1)
        self.assertTrue(self.run_file(*args, "--stage", "2")["trains"]["trains"]["match"])
        with self.assertRaisesRegex(ValueError, "stale"):
            self.run_file("--stage", "2")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.run_file(*args[:-1], "0" * 64)
        self.assertFalse((self.out / "report.json").exists())
        with duckdb.connect(str(self.db)) as db:
            db.execute("""update main._airbyte_raw_train set _airbyte_data=
                replace(_airbyte_data::varchar,'890.123','890.124')::json
                where _airbyte_data->>'id'='1' """)
        self.assertEqual(self.run_file(*args), {})
        report = json.loads((self.out / "report.json").read_text())
        self.assertEqual(report["tasks"]["trains"]["transformation"], "blocked")
        self.assertEqual((report["models_passed"], report["models_total"]), (0, 1))
        details = json.loads((self.out / "stage1_content.json").read_text())
        self.assertEqual(details["tasks"]["trains"]["streams"]["train"]["status"], "changed")
        self.assertTrue(self.run_file()["trains"]["trains"]["match"])
        self.assertEqual(
            json.loads((self.out / "report.json").read_text())["load_check"], "counts_only"
        )
        self.assertFalse((self.out / "stage1_content.json").exists())

    def test_immutable_file_throughout_evaluation(self):
        populate(self.db)
        db = get_connector("duckdb", {"tasks": ["trains"], "file": self.db})
        db.verify_unchanged()
        with duckdb.connect(str(self.db)) as other:
            other.execute("UPDATE elt_models.trains SET direction='edited'")
        with self.assertRaisesRegex(ValueError, "changed during grading"):
            db.verify_unchanged()
