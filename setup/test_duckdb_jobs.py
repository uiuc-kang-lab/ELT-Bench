"""Offline tests for the helper copied to DuckDB solver workspaces."""

import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

path = Path(__file__).parent / "duckdb/check_job_status.py"
spec = importlib.util.spec_from_file_location("duckdb_jobs", path)
jobs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(jobs)


def instance(cid, **kwargs):
    return {"attributes": {"connection_id": cid}, **kwargs}


def resource(*instances, **kwargs):
    return {"mode": "managed", "type": "airbyte_connection", "instances": instances, **kwargs}


def result(cid, status="succeeded", kind="sync"):
    return {"connectionId": cid, "jobType": kind, "status": status}


def response(*rows):
    return io.BytesIO(json.dumps({"data": list(rows)}).encode())


class WaitForSync(unittest.TestCase):
    def setUp(self):
        self.endpoint, self.headers = jobs.api("server:8000", "user", "private-value")
        self.assertEqual(self.endpoint, "http://server:8000/api/public/v1/jobs")
        self.output = io.StringIO()
        capture = redirect_stdout(self.output)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def test_all_managed_instances_only(self):
        state = {
            "resources": [
                resource(instance("one"), instance("two"), instance("old", deposed="123")),
                resource(instance("two"), instance("three")),
                resource(instance("unused"), mode="data"),
                resource({}, type="airbyte_source_postgres"),
            ]
        }
        self.assertEqual(jobs.connection_ids(state), {"one", "two", "three"})
        for bad in ([], [resource(instance(""))], [resource(instance("old", deposed="d"))]):
            with self.assertRaises(ValueError):
                jobs.connection_ids({"resources": bad})

    def test_exact_query_and_no_repoll_of_succeeded_connections(self):
        opener = Mock()
        opener.open.side_effect = [
            response(result("one")),
            response(result("two", "running")),
            response(result("two")),
        ]
        with patch.object(jobs.time, "sleep") as sleep:
            self.assertEqual(
                jobs.wait({"one", "two"}, self.endpoint, self.headers, 90, opener=opener), 0
            )
        sleep.assert_called_once_with(10)
        self.assertEqual(opener.open.call_count, 3)
        for (args, kwargs), cid in zip(opener.open.call_args_list, ["one", "two", "two"]):
            request = args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(
                parse_qs(urlsplit(request.full_url).query),
                {
                    "connectionId": [cid],
                    "jobType": ["sync"],
                    "orderBy": ["createdAt|DESC"],
                    "limit": ["1"],
                },
            )
            self.assertEqual(request.get_header("Authorization"), self.headers["Authorization"])
            self.assertLessEqual(kwargs["timeout"], 10)
        self.assertNotIn("private-value", self.output.getvalue())

    def test_missing_or_unconfirmed_is_never_success(self):
        for value in (response(), response(result("one", "running")), TimeoutError()):
            opener = Mock()
            opener.open.side_effect = [value]
            self.assertEqual(jobs.wait({"one"}, self.endpoint, self.headers, 1, opener=opener), 2)
        for status in ["failed", "cancelled", "canceled"]:
            opener = Mock()
            opener.open.return_value = response(result("one", status))
            self.assertEqual(jobs.wait({"one"}, self.endpoint, self.headers, 1, opener=opener), 1)
        with self.assertRaises(ValueError):
            jobs.wait(set(), self.endpoint, self.headers, 1)

    def test_ambiguous_or_wrong_results_never_qualify(self):
        for value in (
            response(result("other")),
            response(result("one", kind="reset")),
            response(result("one"), result("one")),
            response(result("one", "unknown")),
            io.BytesIO(b"z" * (jobs.MAX_BODY + 1)),
        ):
            opener = Mock()
            opener.open.return_value = value
            with self.assertRaises(ValueError):
                jobs.wait({"one"}, self.endpoint, self.headers, 1, opener=opener)

    def test_redirects_and_api_failures(self):
        self.assertIsNone(jobs.NoRedirect().redirect_request(None))
        for code, expected in ((302, 1), (401, 1), (429, 2), (503, 2)):
            opener = Mock()
            opener.open.side_effect = HTTPError(self.endpoint, code, "private-value", {}, None)
            self.assertEqual(
                jobs.wait({"one"}, self.endpoint, self.headers, 1, opener=opener), expected
            )
        self.assertNotIn("private-value", self.output.getvalue())

    def test_legacy_and_config_credentials_are_exclusive(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(jobs, "ROOT", Path(tmp)),
            patch.object(jobs, "wait", return_value=0) as wait,
        ):
            state = Path(tmp) / "elt/terraform.tfstate"
            state.parent.mkdir()
            state.write_text(json.dumps({"resources": [resource(instance("one"))]}))
            with redirect_stderr(self.output), self.assertRaises(SystemExit):
                jobs.main(["--server", "somewhere.invalid"])
            self.assertEqual(jobs.main([]), 1)
            wait.assert_not_called()
            (Path(tmp) / "config.yaml").write_text(
                json.dumps(
                    {
                        "Airbyte": {
                            "config": {
                                "server_url": "http://server:8000/api/public/v1/",
                                "username": "user",
                                "password": "private-value",
                            }
                        }
                    }
                )
            )
            for args in (
                [],
                ["--server", "server:8000", "--username", "user", "--password", "private-value"],
            ):
                self.assertEqual(jobs.main(args), 0)
                wait.assert_called_with({"one"}, self.endpoint, self.headers, 90)
            state.write_text(
                json.dumps({"resources": [resource(instance("one"), instance("two"))]})
            )
            self.assertEqual(jobs.main(["--connection-id", "two"]), 0)
            wait.assert_called_with({"two"}, self.endpoint, self.headers, 90)
            wait.reset_mock()
            self.assertEqual(jobs.main(["--connection-id", "unknown"]), 1)
            wait.assert_not_called()
            (Path(tmp) / "config.yaml").write_text("malformed: [private-value")
            self.assertEqual(jobs.main([]), 1)
            self.assertNotIn("private-value", self.output.getvalue())

    def test_server_syntax(self):
        for url in (
            "",
            "file:///tmp/abc",
            "http://",
            "http://u:p@test",
            "test:bad",
            "https://test/?x=1",
            "https://test/#a",
        ):
            with self.assertRaises(ValueError):
                jobs.api(url, "user", "password")
        self.assertEqual(
            jobs.api("https://example.org/custom/", "user", "password")[0],
            "https://example.org/custom/jobs",
        )


if __name__ == "__main__":
    unittest.main()
