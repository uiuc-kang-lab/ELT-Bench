"""Read-only adapter for one isolated DuckDB file per logical task."""

from __future__ import annotations

import csv
import sys
from pathlib import Path

if __package__:
    from .db_connectors import BaseConnector
else:
    from db_connectors import BaseConnector

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents"))
from common.duckdb_store import (
    Snapshot,
    digest,
    open_read_only,
    read_snapshot,
    validate_file,
)


def map_query(sql: str, task: str | None = None, mart: str | None = None) -> tuple[str, str]:
    """Qualify the benchmark's logical task.mart without rewriting literals or comments."""
    from sqlglot import exp, parse

    statements = parse(sql, read="snowflake")
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError("Expected one evaluation SELECT")
    query = statements[0]
    tables = list(query.find_all(exp.Table))
    if len(tables) != 1 or tables[0].catalog or not tables[0].db:
        raise ValueError("Expected one task-qualified evaluation table")
    table = tables[0]
    name = table.db
    if task is not None and name.casefold() != task.casefold():
        raise ValueError("Unexpected task in evaluation query")
    if mart is not None and table.name.casefold() != mart.casefold():
        raise ValueError("Unexpected mart in evaluation query")
    table.set("db", exp.to_identifier("elt_models"))
    return name, query.sql(dialect="duckdb")


class DuckDBConnector(BaseConnector):
    def __init__(self, config):
        super().__init__(config)
        self._active = None
        self.snapshots = {}
        tasks = config["tasks"]
        if config.get("file") is not None:
            if len(tasks) != 1 or config.get("attempt"):
                raise ValueError(
                    "A standalone DuckDB file requires exactly one task and no attempt ID"
                )
            path = Path(config["file"])
            validate_file(path)
            self.snapshots[tasks[0]] = Snapshot(path, "standalone", digest(path), "")
        else:
            if config.get("attempt") and len(tasks) != 1:
                raise ValueError("Select one task with --only when specifying --attempt-id")
            for task in tasks:
                self.snapshots[task] = read_snapshot(
                    Path(config["root"]),
                    config["run"],
                    task,
                    config.get("attempt"),
                )

    def identity(self):
        return {
            task: {
                "attempt": entry.attempt,
                "sha256": entry.sha256,
                "inputs_sha256": entry.inputs_sha256,
            }
            for task, entry in self.snapshots.items()
        }

    def check_content(self, task, reference):
        if __package__:
            from .eva_stage1_duckdb import check_task
        else:
            from eva_stage1_duckdb import check_task
        return check_task(self._database(task), reference)

    def verify_unchanged(self):
        """Detect file replacements and reopened writers during a grade."""
        self.close()
        for task, entry in self.snapshots.items():
            if entry.path is not None:
                validate_file(entry.path)
                if digest(entry.path) != entry.sha256:
                    raise ValueError(f"Warehouse changed during grading for {task}")

    def _database(self, task):
        entry = self.snapshots[task]
        if task != self._active:
            self.close()
            self._active = task
        if self._conn is None:
            if entry.path is None:
                raise ValueError(f"Empty warehouse for {task}")
            self._conn = open_read_only(entry.path)
        return self._conn

    @staticmethod
    def _norm(ident):
        return ident.casefold()

    @staticmethod
    def _quote(ident):
        return '"' + ident.replace('"', '""') + '"'

    def verify_schema(self, database, schema):
        if self.snapshots[schema].path is None:
            return False
        return bool(
            self._database(schema)
            .execute(
                "SELECT 1 FROM information_schema.schemata "
                "WHERE catalog_name=current_database() AND schema_name='main'"
            )
            .fetchone()
        )

    def list_tables(self, database, schema):
        prefix = "_airbyte_raw_"
        rows = (
            self._database(schema)
            .execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_catalog=current_database() AND table_schema='main' "
                "AND table_type='BASE TABLE' AND starts_with(lower(table_name), ?)",
                [prefix],
            )
            .fetchall()
        )
        return [name[len(prefix) :] for (name,) in rows]

    def table_size(self, database, schema, table):
        name = self._quote("_airbyte_raw_" + table)
        return self._database(schema).execute(f"SELECT COUNT(*) FROM main.{name}").fetchone()[0]

    def fetch_table(self, database, schema, table):
        return (
            self._database(schema)
            .execute(f"SELECT * FROM elt_models.{self._quote(table)}")
            .fetchdf()
        )

    def prepare_evaluation_sql(self, sql, database):
        return map_query(sql)[1]

    def query_evaluation_sql(self, sql, database):
        task, query = map_query(sql)
        return self._database(task).execute(query).fetchdf()

    def export_mart(self, database, schema, table, sql, output):
        # Stream rows as returned by the driver. Converting through a pandas
        # float column first can round identifiers and high-precision decimals.
        if sql is None:
            query = f"SELECT * FROM elt_models.{self._quote(table)}"
        else:
            _, query = map_query(sql, schema, table)
        cur = self._database(schema).execute(query)
        with output.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(col[0] for col in cur.description)
            while rows := cur.fetchmany(8192):
                writer.writerows(rows)
