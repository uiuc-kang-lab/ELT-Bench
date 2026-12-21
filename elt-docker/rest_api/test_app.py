"""Exercise the REST server with the same offset paging convention as the connector."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class SourceAPI(unittest.TestCase):
    def setUp(self):
        self.client = app.app.test_client()
        self.addCleanup(app._records.cache_clear)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "source.csv"
        self.source.write_text("id,note,cost\n1,,0.5\n2,ok,\n3,last,5\n", encoding="utf-8")

    def page(self, route, offset):
        response = self.client.get(route, query_string={"limit": 2, "offset": offset})
        self.assertEqual(response.status_code, 200)
        return json.loads(response.data, parse_constant=lambda value: self.fail(value))

    def test_all_pages_are_finite_strict_json_and_cached(self):
        reader = app.pd.read_csv
        routes = (
            "/marketo/program",
            "/zuora/invoice_item",
            "/zuora/invoice_payment",
            "/zuora/refund_invoice_payment",
            "/zuora/subscription",
        )
        for route in routes:
            with self.subTest(route=route), patch.object(
                app.pd, "read_csv", side_effect=lambda path, **kw: reader(self.source, **kw)
            ) as called:
                self.assertEqual(
                    self.page(route, 0),
                    [{"id": 1, "note": None, "cost": 0.5}, {"id": 2, "note": "ok", "cost": None}],
                )
                self.assertEqual(self.page(route, 2), [{"id": 3, "note": "last", "cost": 5}])
                self.assertEqual(self.page(route, 4), [])
                self.assertEqual(called.call_count, 1)
                self.assertEqual(called.call_args.args[0], "./data" + route + ".csv")


if __name__ == "__main__":
    unittest.main()
