"""The six harnesses get the same task requirements and no reference solutions."""

import ast
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import yaml

AGENTS = Path(__file__).resolve().parents[1]
ROOT = AGENTS.parent
sys.path.insert(0, str(AGENTS))
from common import duckdb_inputs as inputs


def prompts():
    for name in ("codex_agent", "claude_agent", "openhands", "joyagent", "deepanalyze"):
        parsed = ast.parse((AGENTS / name / "run.py").read_bytes())
        values = {
            node.targets[0].id: node.value.value
            for node in parsed.body
            if isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
        }
        yield name, values["SYSTEM_PROMPT_TEMPLATE"], values["TASK_INSTRUCTION"]
    swe = yaml.safe_load((AGENTS / "SWE-agent/config/elt_fc.yaml").read_bytes())
    templates = swe["agent"]["templates"]
    yield "swe", templates["system_template"], templates["instance_template"]


class DuckDBInputs(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dest = tmp / "inputs"
        self.release = tmp / "elt-bench/snowflake"
        self.release.mkdir(parents=True)
        # The generator reads the same tracked files as a real installation.
        for name in ("documentation", "setup", "elt-bench/schemas"):
            (tmp / name).symlink_to(ROOT / name, target_is_directory=True)
        source = self.release / "trains"
        source.mkdir()
        for name in ("config.yaml", "data_model.yaml"):
            (source / name).write_bytes((ROOT / "elt-bench/snowflake/trains" / name).read_bytes())
        (source / "private.sql").write_text("do not install")
        self.identity = str(uuid4())
        self.settings = {
            "username": "fixture",
            "password": "test",
            "workspace_id": str(uuid4()),
            "api_definition_id": str(uuid4()),
        }
        self.train = self.dest / "trains"

    def generate(self):
        return inputs.generate(self.release, self.dest, self.identity, self.settings)

    def check(self):
        inputs.preflight(self.dest, self.release, ["trains"])

    def test_setup_cli_keeps_private_airbyte_settings_out_of_the_checkout(self):
        setup = self.dest.parent / "setup"
        spec = importlib.util.spec_from_file_location("write_config", setup / "write_config.py")
        command = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(command)
        command.SCRIPT_DIR = setup
        airbyte = self.dest.parent / "scoped.json"
        destination = self.dest.parent / "definition.json"
        airbyte.write_text(json.dumps({**self.settings, "unrelated": "never ship"}))
        destination.write_text(json.dumps({"definition_id": self.identity}))
        command.main(
            [
                "--destination",
                "duckdb",
                "--credential",
                str(destination),
                "--airbyte-credential",
                str(airbyte),
                "--dest",
                str(self.dest),
            ]
        )
        self.check()
        config = (self.train / "config.yaml").read_text()
        self.assertNotIn("never ship", config)
        self.assertNotIn(str(airbyte), config)
        self.assertEqual(
            yaml.safe_load(config)["Airbyte"]["config"]["workspace_id"],
            self.settings["workspace_id"],
        )
        self.assertFalse(list(self.dest.rglob("*.json")))

    def test_optional_bounded_postgres_definition_is_scoped_to_assigned_sources(self):
        release = ROOT / "elt-bench/snowflake"
        override = {**self.settings, "postgres_definition_id": str(uuid4())}
        for task in ("trains", "sales"):
            plan = inputs.assignment(release / task, self.identity, self.settings)
            adjusted = inputs.assignment(release / task, self.identity, override)
            if task == "sales":
                plan["Airbyte"]["config"]["postgres_definition_id"] = override[
                    "postgres_definition_id"
                ]
            self.assertEqual(adjusted, plan)
        with self.assertRaises(ValueError):
            inputs.assignment(
                release / "sales", self.identity, {**override, "postgres_definition_id": "invalid"}
            )

    def test_assignment(self):
        self.assertEqual(self.generate(), (1, self.dest))
        self.check()
        self.generate()
        self.check()
        text = (self.train / "config.yaml").read_text()
        self.assertNotIn("snowflake", text.casefold())
        self.assertEqual(
            yaml.safe_load(text)["duckdb"]["config"],
            {"definition_id": self.identity, "schema": "main"},
        )
        self.assertFalse(list(self.train.rglob("*.sql")))
        self.assertFalse(list(self.train.rglob("*credential*.json")))
        self.assertEqual(
            {f.name for f in (self.train / "documentation").glob("source_*.md")},
            {"source_custom_api.md", "source_file.md"},
        )
        self.assertEqual(
            (self.train / "data_model.yaml").read_bytes(),
            (self.release / "trains/data_model.yaml").read_bytes(),
        )
        self.assertNotIn("destination_path", text)
        profile = yaml.safe_load((self.train / "profiles.yml").read_text())["elt_environment"]
        self.assertEqual(profile["outputs"][profile["target"]]["settings"]["TimeZone"], "UTC")

    def test_reject_cross_task_data_and_untrusted_paths(self):
        self.generate()
        for name in (
            "answer.sql",
            "elt/answer.sql",
            "documentation/secret.md",
            "gt_duckdb.csv",
            "profiles.yml.bak",
        ):
            with self.subTest(name=name):
                f = self.train / name
                f.write_text("do not install")
                with self.assertRaises(ValueError):
                    self.check()
                with self.assertRaises(ValueError):
                    self.generate()
                self.assertTrue(f.is_file())
                f.unlink()
        f = self.train / "schemas/cars.csv"
        body = f.read_bytes()
        f.write_bytes(body + b"changed")
        with self.assertRaises(ValueError):
            self.check()
        f.unlink()
        f.symlink_to(ROOT / "elt-bench/schemas/trains/cars.csv")
        with self.assertRaises(ValueError):
            self.check()

    def test_reject_extra_settings_and_missing_credentials(self):
        self.generate()
        config = self.train / "config.yaml"
        doc = yaml.safe_load(config.read_bytes())
        doc["duckdb"]["config"]["destination_path"] = "/local/someone/warehouse.duckdb"
        config.write_text(yaml.safe_dump(doc))
        with self.assertRaises(ValueError):
            self.check()
        with self.assertRaises(ValueError):
            inputs.generate(self.release, self.dest, "<placeholder>", self.settings)
        self.settings["password"] = "<password>"
        with self.assertRaises(ValueError):
            self.generate()

    def test_neutral_prompts_preserve_the_final_response_and_tool_contracts(self):
        for name, system, task in prompts():
            with self.subTest(harness=name):
                rendered = inputs.adapt(task)
                self.assertIn(inputs.TASK, rendered)
                self.assertIn("DuckDB", inputs.adapt(system))
                self.assertNotRegex(
                    inputs.adapt(system) + "\n" + rendered,
                    r"(?i)Snowflake|Databricks|Redshift|expected rows|grader|reward|ground.truth|--password|gt_duckdb|/evaluation/",
                )
                if name == "swe":
                    self.assertIn("{{working_dir}}", rendered)
                    self.assertIn("{{open_file}}", rendered)
                else:
                    self.assertIn("RESULT: SUCCESS", rendered)
                    self.assertIn("RESULT: FAIL", rendered)


if __name__ == "__main__":
    unittest.main()
