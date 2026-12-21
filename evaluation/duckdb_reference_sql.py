"""Prepare private DuckDB drafts from operator-supplied warehouse transformations.

This step never executes supplied SQL, chooses a winner or writes benchmark answers.
Review the generated SQL and move approved models to a separate directory before
running duckdb_gold.py. Use compiled SQL for projects with custom dbt macros.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tempfile
from pathlib import Path

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

if __package__:
    from .duckdb_sources import HERE, private_root, selected
else:
    from duckdb_sources import HERE, private_root, selected

DIALECTS = ("snowflake", "databricks", "redshift", "duckdb")
# Only this literal dbt form is supported. Never render arbitrary Jinja.
_SOURCE = re.compile(
    r"""\{\{\s*source\(\s*['"]raw['"]\s*,\s*['"]([A-Za-z_]\w*)['"]\s*\)\s*\}\}""",
    re.IGNORECASE,
)


def inspect_sql(text, dialect, task, streams):
    """Resolve CTEs, reject unknown base relations and identify every source read."""
    if dialect not in DIALECTS:
        raise ValueError(f"Unsupported dialect {dialect}")
    source_sql = _SOURCE.sub(r'main."\1"', text)
    if any(mark in source_sql for mark in ("{{", "{%", "{#")):
        raise ValueError("Compile dbt expressions separately before importing this model")
    statements = [s for s in parse(source_sql, read=dialect) if s is not None]
    if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.SetOperation)):
        raise ValueError("A model must contain exactly one SELECT query")
    query = statements[0]
    if query.find(exp.DML, exp.DDL, exp.Into, exp.Command):
        raise ValueError("Use a read-only model query")
    allowed = {name.casefold() for name in streams}
    sources = []
    for scope in traverse_scope(query):
        for _, relation in scope.selected_sources.values():
            if not isinstance(relation, exp.Table):
                continue  # a locally defined CTE or derived table
            table = relation.name.casefold()
            schema = relation.db.casefold()
            catalog = relation.catalog.casefold()
            if not isinstance(relation.this, exp.Identifier) or table not in allowed:
                raise ValueError(f"Expected a declared input stream, found {relation.name!r}")
            if catalog and schema not in (task.casefold(), "airbyte_schema"):
                raise ValueError("Unexpected catalog and schema")
            if schema not in ("", "raw", "main", "airbyte_schema", task.casefold()):
                raise ValueError(f"Unexpected source schema {schema!r}")
            if schema == "airbyte_schema" and catalog and catalog != task.casefold():
                raise ValueError("Unexpected source task")
            sources.append(relation)
    if not sources:
        raise ValueError("A transformation must read a declared input stream")
    return query, sources


def translate(text, dialect, task, streams):
    query, sources = inspect_sql(text, dialect, task, streams)
    for table in sources:
        table.set("catalog", None)
        table.set("db", exp.to_identifier("main"))
    sql = query.sql(dialect="duckdb", pretty=True, unsupported_level=ErrorLevel.RAISE) + "\n"
    inspect_sql(sql, "duckdb", task, streams)
    return sql, sorted({t.name.casefold() for t in sources})


def parse_root(arg):
    dialect, sep, location = arg.partition("=")
    if not sep or dialect not in DIALECTS or not location or not Path(location).is_dir():
        raise argparse.ArgumentTypeError("Expected DIALECT=directory with task/model.sql files")
    return dialect, Path(location).resolve()


def model_files(directory):
    """Index source filenames consistently on both Linux and case-insensitive drives."""
    paths = {}
    for path in directory.glob("*.sql"):
        name = path.stem.casefold()
        if name in paths:
            raise ValueError(f"Ambiguous SQL files for {directory.name}/{name}")
        paths[name] = path
    return paths


def draft(roots, output, tasks, counts, *, evaluation=HERE):
    if len({label for label, _ in roots}) != len(roots):
        raise ValueError("Use one reference root per dialect")
    output = private_root(output)
    if any(output.is_relative_to(root) for _, root in roots):
        raise ValueError("Keep the draft directory outside the original SQL roots")
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    inventory = []
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".draft-") as tmp:
        staging = Path(tmp) / "drafts"
        staging.mkdir(mode=0o700)
        for task in tasks:
            files = {dialect: model_files(root / task) for dialect, root in roots}
            for query in sorted((evaluation / "sql" / task).glob("*.sql")):
                rel = Path(task) / query.name
                for dialect, root in roots:
                    candidate = files[dialect].get(query.stem.casefold())
                    record = {"dialect": dialect, "task": task, "model": query.stem}
                    inventory.append(record)
                    if candidate is None:
                        record["status"] = "missing"
                        continue
                    if candidate.is_symlink() or not candidate.resolve().is_relative_to(root):
                        raise ValueError(f"Unexpected source link for {rel}")
                    record["source_file"] = candidate.name
                    data = candidate.read_bytes()
                    record["original_sha256"] = hashlib.sha256(data).hexdigest()
                    try:
                        if data.strip() == query.read_bytes().strip():
                            raise ValueError("This is the evaluator's output query")
                        sql, deps = translate(data.decode("utf-8-sig"), dialect, task, counts[task])
                    except (ValueError, SqlglotError) as e:
                        record.update(status="needs_review", reason=str(e)[:500])
                        continue
                    target = staging / dialect / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(sql.encode())
                    record.update(
                        status="draft",
                        streams=deps,
                        duckdb_sha256=hashlib.sha256(sql.encode()).hexdigest(),
                    )
        (staging / "inventory.json").write_text(
            json.dumps(inventory, indent=2, sort_keys=True) + "\n"
        )
        staging.rename(output)
    return inventory


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--reference-sql",
        type=parse_root,
        action="append",
        required=True,
        help="DIALECT=folder with <task>/<model>.sql. Repeat for different warehouses.",
    )
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--only", help="Comma-separated subset of tasks")
    args = p.parse_args(argv)
    counts = json.loads((HERE / "table.json").read_bytes())
    tasks = selected(args.only, counts)
    records = draft(args.reference_sql, args.output, tasks, counts)
    ready = sum(r["status"] == "draft" for r in records)
    print(
        ready,
        "drafts;",
        sum(r["status"] == "needs_review" for r in records),
        "need manual review;",
        sum(r["status"] == "missing" for r in records),
        "missing",
    )
    if not ready:
        raise SystemExit("No usable transformations. Check inventory.json.")


if __name__ == "__main__":
    main()
