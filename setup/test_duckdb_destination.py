"""Checks against real DuckDB files with Airbyte protocol messages."""

import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import duckdb

sys.path.insert(0, str(Path(__file__).parent / "duckdb"))
import benchmark
import destination
import register
import smoke


def catalog(table="cars", mode="append"):
    return {"streams": [{"stream": {"name": table}, "destination_sync_mode": mode}]}


def record(value=1, table="cars"):
    return json.dumps({"type": "RECORD", "record": {"stream": table, "data": {"id": value}}})


STATE = json.dumps(
    {
        "type": "STATE",
        "state": {
            "type": "STREAM",
            "stream": {"stream_descriptor": {"name": "cars"}, "stream_state": {"pos": 2}},
        },
    }
)


class Destination(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(destination, "LOCAL", self.root))
        self.directory = self.root / ("elt-duckdb-" + "a" * 32)
        self.directory.mkdir()
        self.file = self.directory / "warehouse.duckdb"
        self.config = {
            "destination_path": f"/local/{self.directory.name}/{self.file.name}",
            "schema": "main",
        }

    def send(self, records, streams=None):
        return list(destination.write(self.config, streams or catalog(), records))

    def rows(self):
        with duckdb.connect(str(self.file), read_only=True) as db:
            return db.execute(
                "select _airbyte_data from main._airbyte_raw_cars order by 1"
            ).fetchall()

    def test_rejects_unassigned_paths_links_and_schemas(self):
        for path in (
            "md:other",
            "/tmp/a.db",
            "/local/new.duckdb",
            "/local/elt-duckdb-" + "b" * 32 + "/warehouse.duckdb",
            self.config["destination_path"] + "/../other",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                destination.connect({**self.config, "destination_path": path})
        for change in ({"schema": "elt_models"}, {"motherduck_api_key": "example"}):
            with self.assertRaises(ValueError):
                destination.connect({**self.config, **change})
        self.assertFalse(self.file.exists())
        self.file.symlink_to(self.root / "missing")
        with self.assertRaises(ValueError):
            destination.connect(self.config)
        self.file.unlink()
        self.directory.rmdir()
        self.directory.symlink_to(self.root)
        with self.assertRaises(ValueError):
            destination.connect(self.config)

    def test_catalog_rejects_bad_names_duplicates_and_modes(self):
        for streams in (
            catalog("x; drop table foo"),
            catalog(mode="bad"),
            {"streams": catalog()["streams"] + catalog("CARS")["streams"]},
        ):
            with self.assertRaises(ValueError):
                self.send([], streams)
        self.assertFalse(self.file.exists())

    def test_mount_probe_never_creates_the_evidence_it_checks(self):
        with patch("builtins.input", return_value=""), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "No file"):
                smoke.probe_mount(self.file, self.config)
            self.assertFalse(self.file.exists())
            with destination.connect(self.config) as db:
                db.execute("SELECT 1")
            smoke.probe_mount(self.file, self.config)
            self.send([record()])
            with self.assertRaisesRegex(RuntimeError, "empty database"):
                smoke.probe_mount(self.file, self.config)
        self.assertEqual(self.rows(), [('{"id":1}',)])

    def test_mount_probe_preserves_unrelated_files_on_failure(self):
        private = self.root / "private"
        local = self.root / "shared"
        local.mkdir()
        marker = local / "keep"
        marker.write_text("sentinel")
        with (
            self.assertRaisesRegex(RuntimeError, "No file"),
            patch("builtins.input", return_value=""),
            redirect_stdout(io.StringIO()),
            smoke.probe_attempt(private, local) as handle,
        ):
            smoke.probe_mount(handle.work / "warehouse.duckdb", self.config)
        self.assertEqual(list(local.iterdir()), [marker])
        self.assertEqual(marker.read_text(), "sentinel")

    def test_checkpoints_append_overwrite_and_rollback(self):
        with patch.object(destination, "MAX_RECORDS", 1):
            self.assertEqual(self.send([record(1), record(2), STATE]), [STATE])
            with self.assertRaises(ValueError):
                self.send([record(3), STATE, record(4), record(5, "unassigned")])
            self.assertEqual(self.rows(), [('{"id":1}',), ('{"id":2}',), ('{"id":3}',)])
            with self.assertRaises(ValueError):
                self.send([record(9), "broken"], catalog(mode="overwrite"))
            self.assertEqual(len(self.rows()), 3)
            self.send([record(7)], catalog(mode="overwrite"))
            self.assertEqual(self.rows(), [('{"id":7}',)])
            self.send([], catalog(mode="overwrite"))
            self.assertEqual(self.rows(), [])

    def test_batches_are_global_across_streams_and_checkpoints(self):
        streams = {"streams": catalog()["streams"] + catalog("train")["streams"]}
        sizes = []
        flush = destination.flush

        def observe(db, buffer):
            sizes.append(sum(map(len, buffer.values())))
            flush(db, buffer)

        with (
            patch.object(destination, "MAX_RECORDS", 2),
            patch.object(destination, "flush", side_effect=observe),
        ):
            self.assertEqual(
                self.send([record(), record(table="train"), record(), STATE, STATE], streams),
                [STATE, STATE],
            )
        self.assertEqual(sizes, [2, 1, 0, 0])
        self.assertEqual(len(self.rows()), 2)
        sizes.clear()
        with (
            patch.object(destination, "MAX_BYTES", 1),
            patch.object(destination, "flush", side_effect=observe),
        ):
            self.send([record(), record()])
        self.assertEqual(sizes, [1, 1, 0])

    def test_one_scalar_parameter_per_stream_in_each_batch(self):
        db = Mock()
        buffer = {"cars": ['{"v":1}', '{"v":2}'], "train": ['{"v":3}']}
        destination.flush(db, buffer)
        self.assertEqual(buffer, {})
        self.assertEqual(db.execute.call_count, 2)
        for call, expected in zip(db.execute.call_args_list, [[1, 2], [3]], strict=True):
            query, (parameter,) = call.args
            self.assertEqual(query.count("?"), 1)
            self.assertIsInstance(parameter, str)
            self.assertEqual([json.loads(line)["v"] for line in parameter.split("\n")], expected)

    def test_json_and_source_precision(self):
        value = '{"number":123456789.123456789,"id":9223372036854775809,"note":"a\\nb","v":null}'
        self.send(['{"type":"RECORD","record":{"stream":"cars","data":' + value + "}}"])
        self.assertEqual(self.rows()[0][0], value)

    def test_batch_boundaries_preserve_multiline_text_and_nested_numbers(self):
        values = [
            "a\nb\r\nc",
            'quote " and \\\\ and \\n',
            "日☂\u2028\u0000",
            None,
            [False, {}],
            "'); DROP TABLE main._airbyte_raw_cars; --",
        ]
        nested = '{"item":[{"key":123456789.123456789},-0.000000123456789],"escaped":"a\\nb"}'
        self.send(
            [
                *(record(v) for v in values),
                '{"type":"RECORD","record":{"stream":"cars","data":' + nested + "}}",
            ]
        )
        from decimal import Decimal

        results = [json.loads(row, parse_float=Decimal) for (row,) in self.rows()]
        expected = [{"id": v} for v in values] + [json.loads(nested, parse_float=Decimal)]
        self.assertCountEqual(results, expected)

    def test_global_state_survives_and_source_error_rolls_back_only_unacknowledged_rows(self):
        state = '{"type":"STATE","state":{"type":"GLOBAL","global":{"stream_states":[]}}}'
        trace = '{"type":"TRACE","trace":{"type":"ERROR","error":{"message":"test"}}}'
        with patch.object(destination, "MAX_RECORDS", 1):
            job = destination.write(self.config, catalog(), [record(1), state, record(2), trace])
            self.assertEqual(next(job), state)
            with self.assertRaisesRegex(ValueError, "Source error"):
                next(job)
        self.assertEqual(self.rows(), [('{"id":1}',)])

    def test_invalid_number_or_nonobject_record_cannot_create_a_row(self):
        self.send([record(1)])
        for line in (
            record(float("nan")),
            '{"type":"RECORD","record":{"stream":"cars","data":[]}}',
        ):
            with self.subTest(line=line), self.assertRaises(ValueError):
                self.send([record(2), line])
        self.assertEqual(self.rows(), [('{"id":1}',)])

    def test_protocol(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.config))
        catalog_path = self.root / "catalog.json"
        catalog_path.write_text(json.dumps(catalog()))

        def call(*args):
            with (
                redirect_stdout(io.StringIO()) as stdout,
                patch.object(sys, "stdin", io.StringIO(record() + "\n" + STATE + "\n")),
            ):
                destination.main(list(args))
            return json.loads(stdout.getvalue())

        self.assertEqual(call("spec")["type"], "SPEC")
        self.assertEqual(
            call("check", "--config", str(path))["connectionStatus"]["status"], "SUCCEEDED"
        )
        self.assertEqual(
            call("write", "--config", str(path), "--catalog", str(catalog_path)), json.loads(STATE)
        )
        path.write_text("{}")
        self.assertEqual(
            call("check", "--config", str(path))["connectionStatus"]["status"], "FAILED"
        )

    def test_registration_is_explicit_and_keeps_admin_credentials_private(self):
        settings = self.root / "admin.json"
        settings.write_text(
            json.dumps({"workspace_id": "a" * 32, "username": "operator", "password": "private"})
        )
        args = argparse.Namespace(
            server="http://localhost:8000",
            airbyte_credential=settings,
            image="registry:5000/warehouse:0.1",
            output=self.root / "definition.json",
            apply=False,
        )
        opener = Mock()
        definition = "f" * 32
        opener.open.return_value = io.BytesIO(
            json.dumps({"destinationDefinitionId": definition}).encode()
        )
        with redirect_stdout(io.StringIO()) as report:
            register.register(args, opener)
            opener.open.assert_not_called()
            args.apply = True
            register.register(args, opener)
            with self.assertRaises(FileExistsError):
                register.register(args, opener)
        self.assertEqual(opener.open.call_count, 1)
        request = opener.open.call_args.args[0]
        self.assertIn("/api/v1/destination_definitions/create_custom", request.full_url)
        spec = json.loads(request.data)["destinationDefinition"]
        self.assertEqual(spec["dockerRepository"], "registry:5000/warehouse")
        self.assertEqual(spec["dockerImageTag"], "0.1")
        self.assertNotIn("private", report.getvalue())
        self.assertNotIn("operator", str(request.data))
        self.assertEqual(
            json.loads(args.output.read_bytes()), {"definition_id": register.identifier(definition)}
        )

    def test_bounded_registration_uses_the_source_endpoint_and_separate_setting(self):
        settings = self.root / "app.json"
        settings.write_text(
            json.dumps({"workspace_id": "e" * 32, "username": "test", "password": "fixture"})
        )
        args = argparse.Namespace(
            server="http://localhost:8000",
            airbyte_credential=settings,
            kind="postgres",
            image=None,
            output=self.root / "source.json",
            apply=True,
        )
        opener = Mock()
        opener.open.return_value = io.BytesIO(json.dumps({"sourceDefinitionId": "c" * 32}).encode())
        with redirect_stdout(io.StringIO()):
            register.register(args, opener)
        request = opener.open.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/api/v1/source_definitions/create_custom"))
        source = json.loads(request.data)["sourceDefinition"]
        self.assertEqual(source["dockerRepository"], "local/elt-bench-postgres")
        self.assertEqual(source["dockerImageTag"], "3.8.5-bounded")
        self.assertEqual(
            json.loads(args.output.read_bytes()),
            {"postgres_definition_id": register.identifier("c" * 32)},
        )

    def test_registration_scopes_application_credentials_to_token_request(self):
        settings = self.root / "app.json"
        credentials = {"workspace_id": "d" * 32, "client_id": "id", "client_secret": "sensitive"}
        settings.write_text(json.dumps(credentials))
        args = argparse.Namespace(
            server="http://localhost:8000/",
            airbyte_credential=settings,
            image="local/elt-bench-duckdb:0.1",
            output=self.root / "dest.json",
            apply=False,
        )
        opener = Mock()
        opener.open.side_effect = [
            io.BytesIO(b'{"access_token":"private-token"}'),
            io.BytesIO(json.dumps({"destinationDefinitionId": "a" * 32}).encode()),
        ]
        with redirect_stdout(io.StringIO()) as report:
            register.register(args, opener)
            opener.open.assert_not_called()
            args.apply = True
            register.register(args, opener)
        first, second = [call.args[0] for call in opener.open.call_args_list]
        self.assertEqual(first.full_url, "http://localhost:8000/api/public/v1/applications/token")
        self.assertEqual(json.loads(first.data)["client_secret"], "sensitive")
        self.assertNotIn("workspace_id", json.loads(first.data))
        self.assertIsNone(first.get_header("Authorization"))
        self.assertEqual(second.get_header("Authorization"), "Bearer private-token")
        visible = report.getvalue() + args.output.read_text() + second.data.decode()
        for secret in ("private-token", "sensitive", "client_secret"):
            self.assertNotIn(secret, visible)
        for bad in ({}, {"client_id": "a"}, {**credentials, "username": "x"}):
            with self.assertRaises(ValueError):
                register.authorization(args.server, bad, opener)
        self.assertEqual(opener.open.call_count, 2)
        opener.open.side_effect = [io.BytesIO(b'{"access_token":""}')]
        with self.assertRaisesRegex(ValueError, "token"):
            register.authorization(args.server, credentials, opener)


class Workload(unittest.TestCase):
    def test_csv_cycles_and_final_partial_checkpoint(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = root / "example.csv"
        source.write_text('id,message\n1,"multi\nline"\n2,other\n')
        first = benchmark.fixture(root, source, 5, 2)
        payload = (root / "events.jsonl").read_bytes()
        self.assertEqual(first["input_bytes"], len(payload))
        self.assertEqual(benchmark.fixture(root, source, 5, 2), first)
        entries = [json.loads(line) for line in payload.splitlines()]
        rows = [item["record"]["data"] for item in entries if item["type"] == "RECORD"]
        self.assertEqual([r["id"] for r in rows], ["1", "2", "1", "2", "1"])
        self.assertEqual(rows[0]["message"], "multi\nline")
        states = [item["state"]["data"]["rows"] for item in entries if item["type"] == "STATE"]
        self.assertEqual(states, [2, 4, 5])
        self.assertNotEqual(
            benchmark.fixture(root, source, 5, 5)["input_sha256"], first["input_sha256"]
        )
        source.write_text("id,message\n")
        with self.assertRaisesRegex(ValueError, "nonempty CSV"):
            benchmark.fixture(root, source, 1, 1)
