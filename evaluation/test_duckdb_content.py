"""Content-level controls against two independent source representations."""

import unittest

import duckdb
from eva_stage1_duckdb import (
    PROBE,
    _fingerprint,
    _from_columns,
    _record,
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

    def test_optimized_string_rows_match_strict_decoder(self):
        import json
        import random
        from unittest.mock import patch

        rng = random.Random(42)
        words = ["", "null", None, "a,b", "00033", "n/a", "🍁", "e\u0301", "\u2028", "'"]
        streams = []
        for count in (1, 3, 9, 33):
            fields = [f"F.[{n}]" for n in range(count)]
            rng.shuffle(fields)
            records = []
            for _ in range(85):
                data = {key: rng.choice(words) for key in fields}
                records.append(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
            for value in [True, False, 987654321, 0.001, "a\nb", '"', "\\", "\t", "\x00"]:
                data[fields[0]] = value
                records.append(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
            streams.append(records)
        for records in streams:
            with patch("eva_stage1_duckdb._string_layout", return_value=None):
                strict = _fingerprint(records)
            self.assertEqual(_fingerprint(records), strict)
            self.assertEqual(_fingerprint(records, columns=strict["columns"]), strict)
            self.assertNotEqual(_fingerprint(records[:-1]), strict)
        one = '{"a":"1","B":null}'
        with patch("eva_stage1_duckdb._record", wraps=_record) as decoder:
            _fingerprint([one] * 100)
            self.assertEqual(decoder.call_count, 1)
        for invalid in (
            '{"a":"1","B":"x\n"}',
            '{"a":"1","b":null,"B":null}',
            '{"a":"1","B":null}x',
            '{"a":{},"B":null}',
            '{"a":"1","C":null}',
            '{"a":"1","B":"\\q"}',
            None,
        ):
            with self.subTest(invalid=invalid), self.assertRaises((ValueError, TypeError)):
                _fingerprint([one, invalid])
        self.assertNotEqual(_fingerprint([one, one]), _fingerprint([one, one.replace("1", "2")]))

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

    def test_typed_columns_never_replace_whole_records(self):
        with duckdb.connect() as db:
            db.execute('CREATE TABLE test AS SELECT 1 AS "S", 2 AS "other field"')
            self.assertEqual(
                _from_columns(db, "test", ["S", "other field"]),
                _fingerprint(['{"s":1,"other field":2}']),
            )

    def test_database_fast_path_preserves_all_hash_bits_and_number_tokens(self):
        import eva_stage1_duckdb as receipts

        cases = [
            ['{"a":null,"B":"001","c":"🍁"}', '{"a":"na","B":"","c":"☃"}'],
            ['{"x":false,"A":-0.030000,"B":-0}', '{"x":true,"A":1.00e-100,"B":9}'],
            ['{"id":9007199254740993,"s":"a,b"}', '{"id":9007199254740992,"s":"é"}'],
            ['{"B":-1e+350,"a":12345678901234567890.0001,"day":"2026-01-01"}'],
            ['{"a1":1,"a2":2,"a3":3,"a4":4,"a5":5,"a6":6,"a7":7,"a8":8,"a9":9}'],
        ]
        sql = "select _airbyte_data::varchar from main._airbyte_raw_sample"
        with duckdb.connect() as db:
            for values in cases:
                rows = values * 150
                db.execute(
                    "create or replace table _airbyte_raw_sample as select unnest(?) as _airbyte_data",
                    [rows],
                )
                expected = _fingerprint(rows)
                actual = receipts._database_fingerprint(db, sql, False, None)
                self.assertEqual(actual, expected)
                self.assertEqual(
                    fingerprint_table(db, "sample", False, expected["columns"]), expected
                )
                self.assertIsNone(
                    receipts._database_fingerprint(db, sql, False, ["no_such_column"])
                )
            # A persistent solver macro cannot supply the comparison digest.
            db.execute("create macro sha256(x) as 'zero'")
            db.execute("create macro regexp_replace(x,y,z) as '[]'")
            self.assertEqual(receipts._database_fingerprint(db, sql, False, None), expected)

    def test_database_layout_is_checked_beyond_the_sample(self):
        import eva_stage1_duckdb as receipts

        original = '{"id":33,"x":"text"}'
        rows = [original] * 150
        sql = "select _airbyte_data::varchar from main._airbyte_raw_sample"
        with duckdb.connect() as db:
            db.execute(
                "create table _airbyte_raw_sample as select unnest(?) as _airbyte_data", [rows]
            )
            expected = _fingerprint(rows)
            db.execute("insert into _airbyte_raw_sample values (?)", [original])
            for last in (
                '{"x":"text","ID":33}',
                '{"id":33,"x":"te\\u0078t"}',
                '{"id":null,"x":"text"}',
                '{"id":33,"x":"\\u0001"}',
                '{"id":33,"x":true}',
            ):
                db.execute("update _airbyte_raw_sample set _airbyte_data=? where rowid=150", [last])
                self.assertIsNone(receipts._database_fingerprint(db, sql, False, None))
                self.assertEqual(
                    fingerprint_table(db, "sample", False), _fingerprint([*rows, last])
                )
            for invalid in (
                '["33","text"]',
                '{"id":33,"x":"text"}\\n',
                '{"id":33,"x":"text"}\nfalse',
                '{"id":033,"x":"text"}',
                '{"id":NaN,"x":"text"}',
                '{"id":1,"x":{}}',
                '{"id":33,"x":"a","X":"text"}',
                '{"id":33}',
                None,
            ):
                db.execute(
                    "update _airbyte_raw_sample set _airbyte_data=? where rowid=150", [invalid]
                )
                self.assertIsNone(receipts._database_fingerprint(db, sql, False, None))
                with self.assertRaises((ValueError, TypeError)):
                    fingerprint_table(db, "sample", False, expected["columns"])
            db.execute("update _airbyte_raw_sample set _airbyte_data=? where rowid=150", [original])
            self.assertEqual(fingerprint_table(db, "sample", False), _fingerprint([original] * 151))
            db.execute(
                """update _airbyte_raw_sample set _airbyte_data='{"id":34,"x":"text"}' where rowid=150"""
            )
            self.assertNotEqual(
                fingerprint_table(db, "sample", False), _fingerprint([original] * 151)
            )

    def test_metadata_only_row_is_counted_in_a_trusted_sparse_stream(self):
        import eva_stage1_duckdb as receipts

        # A completely blank input row can become just a generated Mongo ID.
        empty = '{"_id":"generated"}'
        row = '{"x":2}'
        with duckdb.connect() as db:
            db.execute("CREATE TABLE _airbyte_raw_sample (_airbyte_data JSON)")
            db.executemany("INSERT INTO _airbyte_raw_sample VALUES (?)", [(empty,), (row,)])
            with self.assertRaises(receipts._FieldsChanged):
                fingerprint_table(db, "sample", True)
            expected = fingerprint_table(db, "sample", True, sparse=True)
            self.assertEqual(expected["columns"], ["x"])
            self.assertEqual(expected["rows"], 2)
            expected.update(layout=receipts.SPARSE_RULE, mongo=True)
            reference = {"streams": {"sample": expected}}
            self.assertTrue(check_task(db, reference)["match"])
            db.execute(
                "UPDATE _airbyte_raw_sample SET _airbyte_data=? WHERE rowid=0",
                ['{"_id":"regenerated"}'],
            )
            self.assertTrue(check_task(db, reference)["match"])
            for changed in ['{"x":null}', row, '{"extra":3}', "[]", "null", None]:
                db.execute(
                    "UPDATE _airbyte_raw_sample SET _airbyte_data=? WHERE rowid=0", [changed]
                )
                self.assertFalse(check_task(db, reference)["match"])
            db.execute("DELETE FROM _airbyte_raw_sample WHERE rowid=0")
            self.assertFalse(check_task(db, reference)["match"])
        for rows in [[empty], ["{}", empty], [row, '{"x":[1]}']]:
            with self.assertRaises(ValueError):
                receipts._sparse_fingerprint(rows, mongo=True)

    def test_only_trusted_loads_can_pin_missing_fields_per_row(self):
        import json
        import tempfile
        from pathlib import Path

        import eva_stage1_duckdb as receipts

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        dbfile = root / "trains.duckdb"
        counts = {"trains": {"train": 3}}
        rows = [
            '{"id":1,"A":"NA","_ab_source_file_url":"one"}',
            '{"id":2,"a":null}',
            '{"id":3}',
        ]
        with duckdb.connect(str(dbfile)) as db:
            db.execute("CREATE TABLE _airbyte_raw_train (_airbyte_data JSON)")
            db.executemany("INSERT INTO _airbyte_raw_train VALUES (?)", [(r,) for r in rows])
            with self.assertRaisesRegex(ValueError, "Missing"):
                fingerprint_table(db, "train", False)
        record = receipts.build(root, ["trains"], counts, staged=False, version="pilot")
        manifest = root / "manifest.json"

        def reload():
            manifest.write_text(json.dumps(record))
            return receipts.load(manifest, receipts.sha256(manifest), ["trains"], counts)

        reference = reload()["tasks"]["trains"]
        stream = record["tasks"]["trains"]["streams"]["train"]
        self.assertEqual(stream["columns"], ["a", "id"])
        self.assertEqual(stream["layout"], receipts.SPARSE_RULE)
        with duckdb.connect(str(dbfile)) as db:
            self.assertTrue(check_task(db, reference)["match"])
            db.execute("DELETE FROM _airbyte_raw_train")
            db.executemany(
                "INSERT INTO _airbyte_raw_train VALUES (?)",
                [(rows[2],), (rows[1],), ('{"a":"NA","ID":1}',)],
            )
            self.assertTrue(check_task(db, reference)["match"])
            for changed in [
                '{"id":3,"a":null}',
                '{"id":3,"A":"NA"}',
                '{"id":2,"a":null}',
                '{"id":3,"extra":1}',
                '{"id":3,"a":{}}',
                '{"id":3,"ID":3}',
            ]:
                db.execute("DELETE FROM _airbyte_raw_train")
                db.executemany(
                    "INSERT INTO _airbyte_raw_train VALUES (?)",
                    [(rows[0],), (rows[1],), (changed,)],
                )
                self.assertFalse(check_task(db, reference)["match"])
            db.execute("DELETE FROM _airbyte_raw_train")
            db.executemany(
                "INSERT INTO _airbyte_raw_train VALUES (?)",
                [(rows[0],), ('{"id":2}',), ('{"id":3,"a":null}',)],
            )
            self.assertFalse(check_task(db, reference)["match"])
        for item, key in ((record, "origin"), (stream, "layout"), (stream, "probe")):
            old = item[key]
            item[key] = "staged" if key == "origin" else "changed"
            with self.assertRaisesRegex(ValueError, "sparse"):
                reload()
            item[key] = old
        with self.assertRaises(ValueError):
            receipts._sparse_fingerprint([])
        with self.assertRaises(ValueError):
            receipts._sparse_fingerprint([rows[1], rows[2], '{"id":1,"a":{}}'])

    def test_pinned_reuse_never_rescans_unchanged_or_skips_changed_content(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        import eva_stage1_duckdb as receipts

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        dbfile = root / "trains.duckdb"
        counts = {"trains": {"train": 2}}
        with duckdb.connect(str(dbfile)) as db:
            db.execute(
                "create table _airbyte_raw_train as select json_object('id',i) _airbyte_data from range(2) r(i)"
            )
        record = receipts.build(root, ["trains"], counts, staged=False, version="1")
        manifest = root / "earlier.json"
        manifest.write_text(json.dumps(record))
        pin = receipts.sha256(manifest)

        def repeat(pin, staged=False):
            return receipts.build(
                root, ["trains"], counts, staged=staged, version="2", reuse=manifest, reuse_pin=pin
            )

        with patch.object(receipts, "fingerprint_table", wraps=receipts.fingerprint_table) as run:
            self.assertEqual(record["tasks"], repeat(pin)["tasks"])
            run.assert_not_called()
            with self.assertRaisesRegex(ValueError, "digest"):
                repeat("1" * 64)
            with self.assertRaisesRegex(ValueError, "source kind"):
                repeat(pin, True)
            with duckdb.connect(str(dbfile)) as db:
                db.execute("update _airbyte_raw_train set _airbyte_data=json_object('id',900)")
            after = repeat(pin)
            run.assert_called_once()
            self.assertNotEqual(
                after["tasks"]["trains"]["streams"], record["tasks"]["trains"]["streams"]
            )
