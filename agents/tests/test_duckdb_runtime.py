"""Check private workspace lifetimes, skipped results and resume boundaries offline."""

from __future__ import annotations

import argparse
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import duckdb
import yaml

AGENTS = Path(__file__).resolve().parents[1]
ROOT = AGENTS.parent
sys.path.insert(0, str(AGENTS))
from common import duckdb_runtime as rt
from common.duckdb_inputs import assignment, files_for
from common.duckdb_store import (
    DATABASE,
    digest,
    open_read_only,
    read_run,
    read_snapshot,
)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.local = self.base / "airbyte"
        self.local.mkdir()
        self.out = self.base / "output"
        self.inputs = self.base / "inputs"
        self.release = ROOT / "elt-bench/snowflake"
        settings = {
            "username": "user",
            "password": "fixture",
            "workspace_id": str(uuid4()),
            "api_definition_id": str(uuid4()),
        }
        self.definition = str(uuid4())
        for name in ("trains", "pinterest"):
            src = self.release / name
            doc = assignment(src, self.definition, settings)
            dest = self.inputs / name
            for rel, path in files_for(src, doc).items():
                copy = dest / rel
                copy.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(path, copy)
            (dest / "config.yaml").write_text(yaml.safe_dump(doc))
        self.train = self.inputs / "trains"
        self.folder = self.out / "trial/trains"
        self.result = self.folder / "solver/result.json"
        parser = argparse.ArgumentParser()
        rt.add_warehouse_args(parser)
        self.args = parser.parse_args(
            [
                "--warehouse-root",
                str(self.base / "private"),
                "--run-id",
                "trial",
                "--airbyte-local-root",
                str(self.local),
                "--manifest-sha256",
                "b" * 64,
                "--content-sha256",
                "c" * 64,
            ]
        )
        vars(self.args).update(
            only="trains",
            limit=0,
            destination="duckdb",
            output_dir=str(self.out),
            overwrite=False,
            model="fixture",
            image=None,
        )
        self.enterContext(redirect_stdout(io.StringIO()))
        self.ps = self.enterContext(patch.object(rt.subprocess, "check_output", return_value=""))

    def plan(self, declare=True, **opts):
        plan = rt.plan_for(
            argparse.Namespace(**(vars(self.args) | opts)),
            "codex",
            "trial",
            self.inputs,
            self.release,
        )
        if declare and plan is not None and not opts.get("dry_run"):
            plan.declare()
        return plan

    def scope(self, runtime, overwrite=False):
        return rt.workspace(
            runtime, self.train, self.folder, overwrite, self.result, {"success", "error_max_turns"}
        )

    def finish(self, status="success", clean=True):
        self.result.parent.mkdir(exist_ok=True)
        self.result.write_text(json.dumps({"status": status, "sandbox_clean": clean}))

    def test_roster_is_checked_before_start(self):
        runtime = self.plan(
            only="trains,pinterest", shard=(1, 2), dry_run=True, airbyte_local_root=None
        )
        self.assertEqual(runtime.tasks, ("trains",))
        self.assertFalse(runtime.root.exists())
        self.assertFalse(self.out.exists())
        invalid = [
            {"only": "trains,unknown", "limit": 1},
            {"only": "../trains"},
            {"limit": -1},
            {"only": "trains,", "limit": 1},
            {"database": "shared"},
            {"source_database": "existing"},
            {"credential": "private"},
            {"variant": "dataagent"},
            {"airbyte_local_root": self.inputs},
            {"warehouse_root": self.out / "warehouse"},
            {"reference_set": "snowflake"},
            {"destination": "snowflake"},
            {"manifest_sha256": None},
            {"content_sha256": "bad"},
            {"run_id": "../../old"},
            {"resume_attempt": "bad"},
            {"resume_attempt": "1" * 32, "overwrite": True},
            {"only": "trains,pinterest", "resume_attempt": "1" * 32},
        ]
        for case in invalid:
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.plan(**case)
        self.assertFalse(runtime.root.exists())
        self.ps.assert_not_called()

    def test_preflight_has_no_effect_until_declared_and_binds_overrides(self):
        runtime = self.plan(
            declare=False, base_url="private-url", max_tokens=16, network_allow=("a",)
        )
        self.assertFalse(runtime.root.exists())
        with self.assertRaisesRegex(ValueError, "Declare"), self.scope(runtime):
            pass
        with self.assertRaisesRegex(ValueError, "runtime"):
            rt.require_task("duckdb", None, "trains", "trial")
        with self.assertRaisesRegex(ValueError, "runtime"):
            rt.require_task("redshift", runtime, "trains", "trial")
        with self.assertRaisesRegex(ValueError, "task or run"):
            rt.require_task("duckdb", runtime, "other", "trial")
        runtime.declare()
        runtime.declare()
        self.assertNotIn("private-url", (runtime.root / "trial/run.json").read_text())
        rt.require_task("duckdb", runtime, "trains", "trial")
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.plan(base_url="private-url", max_tokens=17, network_allow=("a",))
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.plan(base_url="other", max_tokens=16, network_allow=("a",))

    def test_resume_rejects_an_edited_or_linked_assignment(self):
        runtime = self.plan()
        with self.assertRaises(RuntimeError), self.scope(runtime) as mount:
            self.finish("error_api")
        resume = replace(runtime, resume=mount.handle.id)
        schema = self.folder / "schemas/train.csv"
        schema.write_text("modified")
        with self.assertRaisesRegex(ValueError, "assignment"), self.scope(resume):
            pass
        schema.unlink()
        schema.symlink_to(self.train / "schemas/train.csv")
        with self.assertRaisesRegex(ValueError, "assignment"), self.scope(resume):
            pass
        self.assertFalse((self.folder / "config.yaml").is_symlink())

    def test_pins_are_kept_outside_worker_mounts(self):
        runtime = self.plan(reference_set="snowflake", manifest_sha256=None)
        roster = read_run(runtime.root, runtime.run)
        self.assertEqual(roster["settings"]["content_sha256"], "c" * 64)
        self.assertEqual(
            roster["settings"]["manifest_sha256"], digest(ROOT / "evaluation/snowflake-v5.json")
        )
        with self.assertRaises(ValueError):
            self.plan(reference_set="snowflake", manifest_sha256=None, content_sha256="d" * 64)
        with self.scope(runtime) as mount:
            self.assertIn(f"{mount.handle.work}:/duckdb", mount.docker_args)
            self.assertNotIn(str(runtime.root), str(mount.docker_args))
            cfg = yaml.safe_load((self.folder / "config.yaml").read_bytes())
            self.assertEqual(
                cfg["duckdb"]["config"]["destination_path"], mount.handle.destination_path
            )
            self.assertNotIn("destination_path", (self.train / "config.yaml").read_text())
            self.assertNotIn("c" * 64, str(cfg))
            self.finish()
        self.assertIsNone(read_snapshot(runtime.root, "trial", "trains").path)

    def test_reopen_verify_skip_and_start_empty(self):
        runtime = self.plan()
        with self.scope(runtime) as mount:
            with duckdb.connect(str(mount.handle.work / DATABASE)) as conn:
                conn.execute("create table example as select 7 as n")
            self.finish("error_max_turns")
        prior = read_snapshot(runtime.root, runtime.run, "trains")
        self.assertFalse(mount.handle.work.exists())
        runtime.verify_previous(self.train, self.folder, self.result)
        self.finish()
        with self.assertRaises(ValueError):
            runtime.verify_previous(self.train, self.folder, self.result)
        with self.scope(runtime, overwrite=True) as new:
            self.assertFalse((new.handle.work / DATABASE).exists())
            self.assertNotEqual(mount.handle.id, new.handle.id)
            self.finish()
        self.assertIsNone(read_snapshot(runtime.root, "trial", "trains").path)
        with open_read_only(prior.path) as conn:
            self.assertEqual(conn.execute("select n from example").fetchone(), (7,))

    def test_interrupted_work_is_preserved_and_reuses_only_the_current_id(self):
        runtime = self.plan()
        with self.assertRaises(RuntimeError), self.scope(runtime) as mount:
            (self.folder / "elt/model.sql").write_text("select 1")
            self.finish("error_api")
        with self.assertRaises(ValueError):
            read_snapshot(runtime.root, runtime.run, "trains")
        resume = replace(runtime, resume=mount.handle.id)
        self.ps.return_value = "container-id"
        with self.assertRaisesRegex(RuntimeError, "still mounts"), self.scope(resume):
            pass
        self.ps.return_value = ""
        with self.scope(resume) as retry:
            self.assertEqual(mount.handle.id, retry.handle.id)
            self.assertFalse(self.result.exists())
            self.assertEqual((self.folder / "elt/model.sql").read_text(), "select 1")
            self.finish()
        with self.assertRaises(ValueError), self.scope(resume):
            pass

    def test_sandbox_failure_missing_result_and_writer_all_block_publication(self):
        runtime = self.plan()
        for case in ("sandbox", "missing", "active", "link"):
            with self.subTest(case=case):
                self.ps.return_value = "container-id" if case == "active" else ""
                with self.assertRaises(RuntimeError), self.scope(runtime, overwrite=True):
                    if case == "link":
                        self.result.parent.mkdir()
                        self.result.symlink_to(self.train / "config.yaml")
                    elif case != "missing":
                        self.finish(clean=case != "sandbox")
                with self.assertRaises(ValueError):
                    read_snapshot(runtime.root, "trial", "trains")


if __name__ == "__main__":
    unittest.main()
