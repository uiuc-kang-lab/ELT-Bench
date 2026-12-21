"""Content-level controls against two independent source representations."""

import unittest

import duckdb
from eva_stage1_duckdb import (
    PROBE,
    _fingerprint,
    _from_columns,
    check_task,
    fingerprint_table,
)


class Content(unittest.TestCase):
    def test_order_multiplicity_and_exact_tokens(self):
        a, b = PROBE
        original = _fingerprint([a, b, a])
        same = '{"a":12345678901234567890.123,"d":"NA","C":null,"b":"0007","_ab_source_file_url":"abc"}'
        self.assertEqual(original, _fingerprint([b, a, same]))
        for changed in (
            b,
            a.replace("890.123", "890.124"),
            a.replace("0007", "7"),
            a.replace("null", '"NA"'),
            a.replace('"NA"', "null"),
        ):
            self.assertNotEqual(original, _fingerprint([a, b, changed]))
        self.assertNotEqual(_fingerprint([b]), _fingerprint([b.replace("123456", "123457")]))
        self.assertNotEqual(
            _fingerprint(['{"x":"a","y":"bc"}']), _fingerprint(['{"x":"ab","y":"c"}'])
        )
        self.assertEqual(
            _fingerprint(['{"x":1,"_id":"gen"}'], mongo=True), _fingerprint(['{"X":"1"}'])
        )
        self.assertNotEqual(_fingerprint(['{"x":1,"_id":"gen"}']), _fingerprint(['{"x":1}']))

    def test_ambiguous_or_missing_data_never_becomes_an_empty_pass(self):
        for record in ('{"id":2,"ID":2}', None, '{"x":NaN}', "{}", "[]", '{"x":[2]}', "{"):
            with self.subTest(record=record), self.assertRaises((ValueError, TypeError)):
                _fingerprint([record])
        with self.assertRaises(ValueError):
            _fingerprint(['{"x":1,"y":null}', '{"x":1}'])
        with duckdb.connect() as db:
            self.assertFalse(check_task(db, {"streams": {}})["match"])
            missing = check_task(db, {"streams": {"absent": {"mongo": False, "columns": ["x"]}}})
            self.assertFalse(missing["match"])

    def test_staged_columns_and_airbyte_json(self):
        with duckdb.connect() as db:
            db.execute('create table test ("id" varchar,"space name" varchar)')
            db.executemany(
                "insert into test values (?,?)",
                [("7", "NA"), (None, "0"), ("", ""), ("007", "Café\t☃\n"), ("q", "\x0b\x1f")],
            )
            db.execute(
                "create table _airbyte_raw_test as select to_json(t) _airbyte_data from test t"
            )
            self.assertEqual(
                _from_columns(db, "test", ["id", "space name"]),
                fingerprint_table(db, "test", False),
            )
