"""Local storage lifecycle checks. No Docker or Airbyte credentials needed."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common.duckdb_store import (  # noqa: E402
    DATABASE,
    open_read_only,
    read_snapshot,
    warehouse_attempt,
)


class WarehouseStorage(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = base / "private"
        self.local = base / "airbyte"
        self.local.mkdir()

    def start(self, task="trains", *, resume=None, digest="fixture"):
        return warehouse_attempt(self.store, "run", task, self.local, digest, resume=resume)

    def read(self, attempt=None):
        return read_snapshot(self.store, "run", "trains", attempt)

    def test_reader_uses_the_reference_build_time_zone(self):
        path = self.local / DATABASE
        with duckdb.connect(str(path)) as db:
            db.execute("CREATE TABLE times AS SELECT '2021-07-01 00:30:00+00'::TIMESTAMPTZ AS t")
        with open_read_only(path) as db:
            row = db.execute(
                "SELECT current_setting('TimeZone'), t::DATE::VARCHAR FROM times"
            ).fetchone()
            self.assertEqual(row, ("UTC", "2021-07-01"))

    def test_retains_database_and_separates_new_attempts(self):
        with self.start() as first:
            self.assertEqual(first.destination_path, f"/local/{first.work.name}/warehouse.duckdb")
            with duckdb.connect(str(first.work / DATABASE)) as d:
                d.execute("CREATE TABLE a AS SELECT 42 AS value")
            with self.assertRaisesRegex(ValueError, "not finalized"):
                self.read()
        self.assertFalse(first.work.exists())
        saved = self.read()
        self.assertEqual(saved.attempt, first.id)
        self.assertFalse(saved.path.is_relative_to(self.local))
        with open_read_only(saved.path) as d:
            self.assertEqual(d.execute("SELECT * FROM a").fetchall(), [(42,)])
            with self.assertRaises(duckdb.Error):
                d.execute("DROP TABLE a")
            with self.assertRaises(duckdb.Error):
                d.execute("SELECT * FROM read_csv(?)", [str(Path(__file__).resolve())])
        with self.start() as second:
            self.assertNotEqual(second.id, first.id)
            self.assertFalse((second.work / DATABASE).exists())
        self.assertIsNone(self.read().path)
        self.assertEqual(self.read(first.id), saved)
        with self.assertRaises(ValueError):
            with self.start(resume=first.id):
                self.fail("must not resume a completed attempt")

    def test_lease_is_per_task_and_recovery_is_explicit(self):
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            with self.start() as task:
                with self.assertRaisesRegex(RuntimeError, "writer"):
                    with self.start():
                        self.fail("second writer")
                with self.start("books") as other:
                    self.assertNotEqual(task.work, other.work)
                with duckdb.connect(str(task.work / DATABASE)) as d:
                    d.execute("CREATE TABLE a(i INT)")
                raise RuntimeError("cancelled")
        with self.assertRaisesRegex(ValueError, "not finalized"):
            self.read()
        with self.assertRaisesRegex(ValueError, "unchanged inputs"):
            with self.start(resume=task.id, digest="changed"):
                self.fail("wrong inputs")
        with self.start(resume=task.id) as resumed:
            self.assertEqual(task, resumed)
            with duckdb.connect(str(resumed.work / DATABASE)) as d:
                d.execute("INSERT INTO a VALUES (1)")
        self.assertEqual(self.read().attempt, task.id)

    def test_tampering_and_wal_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "WAL"):
            with self.start() as attempt:
                with duckdb.connect(str(attempt.work / DATABASE)) as d:
                    d.execute("CREATE TABLE t(x INT)")
                (attempt.work / (DATABASE + ".wal")).write_bytes(b"interrupted")
        with self.assertRaisesRegex(ValueError, "not finalized"):
            self.read()
        with self.start() as clean:
            with duckdb.connect(str(clean.work / DATABASE)) as d:
                d.execute("CREATE TABLE b(y INT)")
        path = self.read().path
        path.chmod(0o600)
        with path.open("r+b") as f:
            f.write(b"tampered")
        with self.assertRaisesRegex(ValueError, "differs"):
            self.read()

    def test_writer_process_crash_preserves_the_last_committed_transaction(self):
        # Bypass the child driver's normal shutdown while a transaction is open.
        child = """
import duckdb, os, sys
db = duckdb.connect(sys.argv[1], config={"threads": "1"})
db.execute("CREATE TABLE t AS SELECT 1 AS value")
db.execute("CHECKPOINT")
db.execute("INSERT INTO t VALUES (2)")
db.begin()
db.execute("INSERT INTO t VALUES (3)")
os._exit(42)
"""
        with self.assertRaisesRegex(ValueError, "WAL"):
            with self.start() as task:
                path = task.work / DATABASE
                worker = subprocess.run([sys.executable, "-c", child, str(path)], timeout=90)
                self.assertEqual(worker.returncode, 42)
        self.assertFalse((task.directory / DATABASE).exists())
        with self.assertRaisesRegex(ValueError, "not finalized"):
            self.read()
        with self.assertRaisesRegex(ValueError, "WAL"):
            open_read_only(path)
        # Explicit operator recovery succeeds under the same lease. Merely
        # attempting to grade above must never recover or delete the WAL.
        with self.start(resume=task.id):
            with duckdb.connect(str(path)) as recovered:
                recovered.execute("CHECKPOINT")
        with open_read_only(self.read().path) as db:
            self.assertEqual(db.execute("SELECT * FROM t ORDER BY 1").fetchall(), [(1,), (2,)])

    def test_fails_closed_on_links_and_unsafe_roots(self):
        for name in ["", "../trains", ".", "bad/name"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                with self.start(name):
                    self.fail("unsafe task")
        with self.assertRaises(ValueError):
            with warehouse_attempt(self.local / "unsafe", "run", "trains", self.local, "test"):
                self.fail("overlapping roots")
        with self.assertRaises(ValueError):
            with self.start() as attempt:
                (attempt.work / DATABASE).symlink_to(__file__)
        with self.assertRaisesRegex(ValueError, "not finalized"):
            self.read()
