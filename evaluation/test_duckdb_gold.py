"""SQL draft and private reference builder tests. No cloud or answer files."""

import hashlib
import json
import tempfile
import unittest
import zipfile
from contextlib import ExitStack
from pathlib import Path

import duckdb
import yaml
from duckdb_gold import build_task
from duckdb_project_sql import prepare
from duckdb_reference_sql import draft, parse_root, translate
from duckdb_sources import MONGO_NULLS, Assets, selected, sources, stage_task
from freeze_duckdb import contract, freeze, verify


class References(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.e = self.root / "evaluation"
        self.queries = self.e / "sql" / "tiny"
        self.config = self.root / "elt-bench/snowflake/tiny/config.yaml"
        self.src, self.sql, self.out = (self.root / s for s in ("inputs", "sql", "trusted"))
        self.table = self.sql / "tiny" / "final.sql"
        for path in (self.queries, self.config.parent, self.table.parent):
            path.mkdir(parents=True)
        self.config.write_text("custom_api: {config: {tables: [source]}}\n")
        self.config.with_name("data_model.yaml").write_text(
            "models: [{name: final, columns: [{name: identifier}, {name: cost}]}]\n"
        )
        (self.queries / "final.sql").write_text("select * from tiny.final order by identifier")
        (self.e / "sort_key.json").write_text('{"tiny": {"final": ["identifier"]}}')
        self.table.write_text(
            "select identifier, cast(cost as decimal(20,3)) AS cost from main.source"
        )
        with zipfile.ZipFile(self.root / "data_api.zip", "w") as f:
            f.writestr("data/tiny/source.csv", "identifier,cost\n0007,9007199254740993.123\nNA,0\n")
        with zipfile.ZipFile(self.root / "data_db.zip", "w"):
            pass
        self.counts = {"source": 2}

    def stage(self):
        with ExitStack() as stack:
            return stage_task(
                Assets(self.root, stack), self.src, "tiny", self.counts, config_file=self.config
            )

    def build(self):
        return build_task(self.src, self.sql, self.out, "tiny", self.counts, evaluation=self.e)

    def test_project_drafts_inline_declared_dependencies(self):
        project = self.root / "project"
        for directory in ("models", "target", ".history", "staging"):
            (project / directory).mkdir(parents=True)
        (project / "models/final.sql").write_text(
            "SELECT f.identifier, s.cost FROM {{ ref('family') }} f "
            "JOIN staging.stg_original s USING(identifier)"
        )
        (project / "target/final.sql").write_text("SELECT * FROM invalid")
        (project / ".history/final.sql").write_text("SELECT * FROM invalid")
        (project / "models/family.sql").write_text(
            "WITH ids AS (SELECT identifier FROM {{ var('original') }}) SELECT * FROM ids"
        )
        (project / "staging/stg_original.sql").write_text(
            "SELECT legacy.* FROM {{source('raw', 'legacy')}}"
        )
        spec = {
            "task": "tiny",
            "label": "related",
            "dialect": "duckdb",
            "root": str(project),
            "sources": {"var.original": "source", "raw.legacy": "source"},
        }
        out = self.root / "drafts"
        (item,) = prepare([spec], out, {"tiny": self.counts}, evaluation=self.e)
        self.assertEqual(item["status"], "draft")
        self.assertEqual(item["streams"], ["source"])
        self.assertEqual(len(item["files"]), 3)
        self.assertEqual(json.loads((out / "inventory.json").read_text()), [item])
        draft = out / "related/tiny/final.sql"
        self.assertEqual(hashlib.sha256(draft.read_bytes()).hexdigest(), item["duckdb_sha256"])
        self.stage()
        with duckdb.connect(str(self.src / "tiny/sources.duckdb"), read_only=True) as db:
            self.assertCountEqual(
                db.execute(draft.read_text()).fetchall(),
                [("0007", "9007199254740993.123"), ("NA", "0")],
            )
        with self.assertRaises(ValueError):
            build_task(self.src, out / "related", self.out, "tiny", self.counts, evaluation=self.e)
        with self.assertRaises(FileExistsError):
            prepare([spec], out, {"tiny": self.counts}, evaluation=self.e)

    def test_project_drafts_fail_closed(self):
        spec = {"task": "tiny", "label": "related", "dialect": "duckdb", "root": str(self.sql)}
        for i, query in enumerate(
            (
                "select * from {{ ref('final') }}",
                "select * from staging.unknown",
                "select {{ run_query('BAD') }} from raw.source",
                "select * from answer.final",
                "select * from main.source; drop table source",
                "select * from read_csv('file')",
                "select 1",
                "select * from foo.bar.source",
            )
        ):
            with self.subTest(query=query):
                self.table.write_text(query)
                out = self.root / f"bad-{i}"
                (item,) = prepare([spec], out, {"tiny": self.counts}, evaluation=self.e)
                self.assertEqual(item["status"], "needs_review")
                self.assertFalse(list(out.rglob("*.sql")))
        for override in ({"label": ".."}, {"sources": {"raw.x": "answers"}}):
            with self.assertRaises(ValueError):
                prepare(
                    [dict(spec, **override)], self.out, {"tiny": self.counts}, evaluation=self.e
                )
        (self.sql / "final.sql").write_text("SELECT * FROM raw.source")
        (item,) = prepare([spec], self.out, {"tiny": self.counts}, evaluation=self.e)
        self.assertIn("ambiguous", item["reason"])
        self.assertFalse(list(self.out.rglob("*.sql")))

    def test_preserve_mixed_case_grading_files(self):
        query = self.queries / "final.sql"
        query.rename(self.queries / "Final.sql")
        (record,) = draft(
            [("duckdb", self.sql)],
            self.root / "drafts",
            ["tiny"],
            {"tiny": self.counts},
            evaluation=self.e,
        )
        self.assertEqual(record["source_file"], "final.sql")
        self.assertEqual(record["model"], "Final")
        self.assertEqual([p.name for p in (self.root / "drafts").rglob("*.sql")], ["Final.sql"])
        self.stage()
        self.assertEqual(self.build()["models"]["Final"]["rows"], 2)
        release = self.root / "release"
        freeze(self.out, release, ["tiny"], {"tiny": self.counts}, "v1", "reviewed", self.e)
        self.assertEqual([f.name for f in release.rglob("*.csv")], ["Final.csv"])

    def test_existing_roster(self):
        base = Path(__file__).resolve().parent
        counts = json.loads((base / "table.json").read_bytes())
        self.assertEqual((len(counts), sum(map(len, counts.values()))), (100, 835))
        total = 0
        for task, streams in counts.items():
            conf = base.parent / "elt-bench/snowflake" / task / "config.yaml"
            self.assertEqual(
                len(sources(yaml.safe_load(conf.read_bytes()), task, streams)), len(streams)
            )
            total += len(contract(base, task)[0])
        self.assertEqual(total, 202)

    def test_drafts_rewrite_qualified_sources_but_preserve_ctes_and_literals(self):
        for engine in ("snowflake", "databricks", "redshift", "duckdb"):
            with self.subTest(dialect=engine):
                result, deps = translate(
                    "WITH part AS (SELECT * FROM tiny.airbyte_schema.source) "
                    "SELECT *, 'tiny.airbyte_schema.source' AS label FROM part",
                    engine,
                    "tiny",
                    self.counts,
                )
                self.assertIn("main.source", result)
                self.assertIn("'tiny.airbyte_schema.source'", result)
                self.assertEqual(deps, ["source"])
        result, _ = translate(
            "select * from {{ source('raw', 'source') }}", "snowflake", "tiny", self.counts
        )
        self.assertIn('main."source"', result)

    def test_reject_query_only_templates_and_side_effects(self):
        for sql in (
            "select * from tiny.final",
            "select * from other.airbyte_schema.source",
            "select 1",
            "select * from source;drop table source",
            "select * from read_csv('/tmp/gold.csv')",
            "select * from {{ref('gold')}}",
            "select * from main.source join elt_models.final using(identifier)",
        ):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                translate(sql, "snowflake", "tiny", self.counts)

    def test_draft_inventory_and_immutability(self):
        roots = [
            parse_root("snowflake=" + str(self.sql)),
            parse_root("redshift=" + str(self.e / "sql")),
            parse_root("databricks=" + str(self.config.parent)),
        ]
        records = draft(roots, self.out, ["tiny"], {"tiny": self.counts}, evaluation=self.e)
        self.assertEqual([r["status"] for r in records], ["draft", "needs_review", "missing"])
        self.assertFalse((self.out / "redshift/tiny/final.sql").exists())
        with self.assertRaises(FileExistsError):
            draft(roots, self.out, ["tiny"], {"tiny": self.counts}, evaluation=self.e)

    def test_decline_unreviewed_drafts(self):
        self.stage()
        draft([("duckdb", self.sql)], self.out, ["tiny"], {"tiny": self.counts}, evaluation=self.e)
        self.sql = self.out / "duckdb"
        self.out = self.root / "other"
        with self.assertRaisesRegex(ValueError, "Review drafts"):
            self.build()
        with self.assertRaisesRegex(ValueError, "outside"):
            draft(
                [("duckdb", self.sql)],
                self.sql / "other",
                ["tiny"],
                {"tiny": self.counts},
                evaluation=self.e,
            )

    def test_build_and_freeze_preserve_input_and_identifiers(self):
        receipt = self.stage()
        result = self.build()
        self.assertEqual(result["models"]["final"]["rows"], 2)
        self.assertEqual(result["models"]["final"]["streams"], ["source"])
        self.assertEqual(
            receipt["sha256"],
            hashlib.sha256((self.src / "tiny/sources.duckdb").read_bytes()).hexdigest(),
        )
        self.assertEqual(
            result["models"]["final"]["sha256"], hashlib.sha256(self.table.read_bytes()).hexdigest()
        )
        counts = {"tiny": self.counts}
        release = self.root / "release"
        pin = freeze(self.out, release, ["tiny"], counts, "v1", "local-review", self.e)
        self.assertEqual(
            verify(release, ["tiny"], self.e, counts, "duckdb")["manifest_sha256"], pin
        )
        rows = (release / "tiny/final.csv").read_text()
        self.assertIn("0007,9007199254740993.123", rows)
        self.assertIn("NA,0.000", rows)
        with self.assertRaises(FileExistsError):
            self.build()
        with duckdb.connect(str(self.out / "tiny.duckdb"), read_only=True) as db:
            self.assertEqual(
                db.sql("select count(*) from main._airbyte_raw_source").fetchone(), (2,)
            )

    def test_raw_export_keeps_every_field_when_a_column_matches_an_alias(self):
        with zipfile.ZipFile(self.root / "data_api.zip", "w") as f:
            f.writestr("data/tiny/source.csv", "identifier,cost,S,raw field\n1,2.3,A,\n4,5,B,6\n")
        self.stage()
        self.build()
        with duckdb.connect(str(self.out / "tiny.duckdb"), read_only=True) as db:
            rows = db.execute("SELECT _airbyte_data FROM main._airbyte_raw_source").fetchall()
        self.assertCountEqual(
            [json.loads(row) for (row,) in rows],
            [
                {"identifier": "1", "cost": "2.3", "S": "A", "raw field": None},
                {"identifier": "4", "cost": "5", "S": "B", "raw field": "6"},
            ],
        )

    def test_wrong_inputs_or_missing_model_cannot_publish(self):
        self.stage()
        old = self.table.read_text()
        for sql in (
            "select cost from source",
            "select * from tiny.final",
            "select * from source; delete from source",
        ):
            self.table.write_text(sql)
            with self.assertRaises(ValueError):
                self.build()
            self.assertFalse((self.out / "tiny.duckdb").exists())
        self.table.write_text(old)
        receipt = self.src / "tiny/inputs.json"
        receipt.chmod(0o600)
        original = json.loads(receipt.read_text())
        original["sha256"] = "0" * 64
        receipt.write_text(json.dumps(original))
        with self.assertRaisesRegex(ValueError, "digest"):
            self.build()

    def test_mongo_absent_fields_only_apply_to_mongo_inputs(self):
        import io

        import pandas as pd

        self.config.write_text("mongodb: {config: {tables: [source]}}\n")
        values = [*MONGO_NULLS, "0001", " NA ", "N/a", "NULLs", "1234567891234567.12"]
        data = "id,value\n" + "".join(f'{i},"{v}"\n' for i, v in enumerate(values))
        with zipfile.ZipFile(self.root / "data_db.zip", "w") as f:
            f.writestr("data/tiny/source.csv", data)
        self.counts["source"] = len(values)
        meta = self.stage()
        self.assertEqual(meta["streams"]["source"]["missing_fields"], "mongo-pandas-v1")
        with duckdb.connect(str(self.src / "tiny/sources.duckdb"), read_only=True) as db:
            result = db.execute("SELECT value FROM source ORDER BY id::int").fetchall()
        expected = pd.read_csv(io.StringIO(data), low_memory=False)["value"]
        self.assertEqual([v for (v,) in result], [None if pd.isna(v) else v for v in expected])
        self.assertEqual(result[-1][0], values[-1])

    def test_staging_does_not_publish_wrong_counts(self):
        self.counts = {"source": 3}
        with self.assertRaisesRegex(ValueError, "expected 3"):
            self.stage()
        self.assertFalse((self.src / "tiny").exists())
        for value in ("", "tiny,tiny", "wrong", "../tiny"):
            with self.assertRaises(ValueError):
                selected(value, {"tiny": self.counts})

    def test_typed_source_records_both_digests_and_rejects_unrelated_headers(self):
        self.config.write_text("postgres: {config: {tables: [source]}}\n")
        with zipfile.ZipFile(self.root / "data_db.zip", "w") as f:
            f.writestr("data/tiny/source.csv", "identifier,cost\n0007,2.000\nNA,3.000\n")
        extra = self.root / "supplement"
        export = extra / "postgres/tiny/source.csv"
        export.parent.mkdir(parents=True)

        def load():
            with ExitStack() as stack:
                return stage_task(
                    Assets(self.root, stack, extra),
                    self.src,
                    "tiny",
                    self.counts,
                    config_file=self.config,
                )

        export.write_text("identifier,bad\n0007,2\nNA,3\n")
        with self.assertRaisesRegex(ValueError, "header"):
            load()
        export.write_text("identifier,cost\n0007,2\nNA,3\n")
        receipt = load()["streams"]["source"]
        self.assertEqual(receipt["origin"], "postgres_export")
        self.assertNotEqual(receipt["archive_sha256"], receipt["sha256"])
        self.assertEqual(receipt["sha256"], hashlib.sha256(export.read_bytes()).hexdigest())

    def test_api_capture_is_scoped_to_the_declared_source(self):
        extra = self.root / "supplement"
        wrong = extra / "postgres/tiny/source.csv"
        wrong.parent.mkdir(parents=True)
        wrong.write_text("identifier,cost\nwrong,0\nwrong,0\n")
        export = extra / "custom_api/tiny/source.csv"
        export.parent.mkdir(parents=True)
        export.write_text("identifier,cost\n7,2.0\nNA,3.0\n")
        with ExitStack() as stack:
            receipt = stage_task(
                Assets(self.root, stack, extra),
                self.src,
                "tiny",
                self.counts,
                config_file=self.config,
            )["streams"]["source"]
        self.assertEqual(receipt["origin"], "custom_api_export")
        self.assertEqual(receipt["sha256"], hashlib.sha256(export.read_bytes()).hexdigest())
        self.assertNotEqual(receipt["archive_sha256"], receipt["sha256"])

    def test_missing_flat_file_and_link(self):
        self.config.write_text(
            "flat_files: [{table: source, path: 'https://example.test?id=test', format: jsonl}]\n"
        )
        extra = self.root / "supplement"
        location = extra / "flat_files/test.jsonl"
        location.parent.mkdir(parents=True)
        with ExitStack() as stack:
            assets = Assets(self.root, stack, extra)

            def load():
                return stage_task(assets, self.src, "tiny", self.counts, config_file=self.config)

            with self.assertRaisesRegex(ValueError, "Missing flat file"):
                load()
            location.symlink_to(self.config)
            with self.assertRaisesRegex(ValueError, "Unexpected supplemental"):
                load()
            location.unlink()
            location.write_text('{"id":1}\n{"id":2}\n')
            self.assertEqual(load()["streams"]["source"]["origin"], "supplement")
