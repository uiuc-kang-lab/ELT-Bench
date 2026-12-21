"""Build private source-derived DuckDB databases from reviewed model SQL.

Use duckdb_reference_sql.py to prepare drafts first. This operator command runs
only the reviewed DuckDB root. It has no CSV reference or agent-output argument.
Use freeze_duckdb.py separately after independent parity review.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

import duckdb

if __package__:
    from .duckdb_reference_sql import inspect_sql, model_files
    from .duckdb_sources import HERE, identifier, private_root, selected, sha256
    from .freeze_duckdb import contract
else:
    from duckdb_reference_sql import inspect_sql, model_files
    from duckdb_sources import HERE, identifier, private_root, selected, sha256
    from freeze_duckdb import contract


def plan(sql_root, task, counts, evaluation=HERE):
    if (sql_root / "inventory.json").exists() or (sql_root.parent / "inventory.json").exists():
        raise ValueError("Review drafts and place approved queries in a separate SQL directory")
    directory = sql_root / task
    columns, grading, definition = contract(evaluation, task)
    files = model_files(directory)
    if (
        directory.is_symlink()
        or not directory.is_dir()
        or set(files) != {name.casefold() for name in columns}
    ):
        raise ValueError(f"Provide exactly the required model queries for {task}")
    queries = {}
    for model in sorted(columns):
        path = files[model.casefold()]
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Invalid model file {task}/{model}")
        data = path.read_bytes()
        text = data.decode("utf-8-sig").strip().removesuffix(";")
        if text.strip() == grading[model].read_text().strip().removesuffix(";"):
            raise ValueError("Provide a transformation, not a grading query")
        if any(tok in text for tok in ("{{", "{%", "{#")):
            raise ValueError("Provide reviewed DuckDB SQL, without template expressions")
        _, relations = inspect_sql(text, "duckdb", task, counts)
        if any(t.catalog or t.db.lower() not in {"", "main"} for t in relations):
            raise ValueError("Use only the prepared main schema in reviewed SQL")
        queries[model] = (
            text,
            {
                "sha256": hashlib.sha256(data).hexdigest(),
                "streams": sorted({t.name.casefold() for t in relations}),
            },
        )
    return queries, columns, definition


def build_task(sources, sql_root, output, task, counts, *, evaluation=HERE):
    """Publish only after every source, statement, model header and final file checks out."""
    queries, columns, definition = plan(sql_root, task, counts, evaluation)
    inputs = sources / task
    source = inputs / "sources.duckdb"
    manifest = inputs / "inputs.json"
    if (
        inputs.is_symlink()
        or source.is_symlink()
        or manifest.is_symlink()
        or not manifest.is_file()
        or not source.is_file()
    ):
        raise ValueError(f"Invalid staged source folder for {task}")
    raw = manifest.read_bytes()
    meta = json.loads(raw)
    config = evaluation.parent / "elt-bench/snowflake" / task / "config.yaml"
    expected = {name.casefold(): value for name, value in counts.items()}
    if (
        meta["format"] != 1
        or meta["task"] != task
        or meta["config_sha256"] != sha256(config)
        or {k: v["rows"] for k, v in meta["streams"].items()} != expected
    ):
        raise ValueError(f"Input contract changed for {task}")
    target = output / (task + ".duckdb")
    sidecar = output / (task + ".json")
    if any(p.is_symlink() or p.exists() for p in (target, sidecar)):
        raise FileExistsError(f"A build for {task} already exists. Use a fresh directory.")
    output.mkdir(mode=0o700, exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=output, prefix=".gold-") as tmp:
        dbfile = Path(tmp) / "build.duckdb"
        shutil.copyfile(source, dbfile)
        if sha256(dbfile) != meta["sha256"]:
            raise ValueError(f"Source digest mismatch for {task}")
        receipt = {
            "format": 1,
            "task": task,
            "duckdb": duckdb.__version__,
            "inputs_sha256": hashlib.sha256(raw).hexdigest(),
            "model_definition_sha256": definition,
            "models": {},
        }
        settings = {
            "threads": 1,
            "memory_limit": "768MB",
            "preserve_insertion_order": False,
            "temp_directory": str(Path(tmp) / "spill"),
            "enable_external_access": False,
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
        }
        with duckdb.connect(str(dbfile), config=settings) as db:
            db.execute("SET TimeZone='UTC'")
            db.execute("SET lock_configuration=true")
            tables = db.execute("""
                SELECT table_schema, table_name, table_type FROM information_schema.tables
                WHERE table_catalog = current_database()
            """).fetchall()
            if sorted(tables) != sorted(("main", name, "BASE TABLE") for name in expected):
                raise ValueError("Expected only source tables in the staged database")
            for stream, rows in expected.items():
                relation = "main." + identifier(stream)
                if db.execute(f"SELECT count(*) FROM {relation}").fetchone()[0] != rows:
                    raise ValueError(f"Unexpected input count for {task}.{stream}")
            db.execute("CREATE SCHEMA elt_models")
            for model, (text, proof) in queries.items():
                statements = db.extract_statements(text)
                if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
                    raise ValueError(f"Expected one SELECT for {task}.{model}")
                dest = "elt_models." + identifier(model)
                db.execute(f"CREATE TABLE {dest} AS {text}")
                actual = sorted(
                    c[0].casefold() for c in db.execute(f"SELECT * FROM {dest} LIMIT 0").description
                )
                if actual != columns[model]:
                    raise ValueError(
                        f"Wrong columns for {task}.{model}: {sorted(set(actual) ^ set(columns[model]))}"
                    )
                proof["rows"] = db.execute(f"SELECT count(*) FROM {dest}").fetchone()[0]
                receipt["models"][model] = proof
            for stream in expected:
                table = "main." + identifier(stream)
                dest = "main." + identifier("_airbyte_raw_" + stream)
                # An alias in to_json(alias) binds to a column of that name first.
                db.execute(
                    f"CREATE TABLE {dest} AS SELECT to_json(struct_pack(*COLUMNS(*))) "
                    f"AS _airbyte_data FROM {table}"
                )
                db.execute(f"DROP TABLE {table}")
            db.execute("CHECKPOINT")
        receipt["database_sha256"] = sha256(dbfile)
        record = Path(tmp) / "build.json"
        record.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        dbfile.chmod(0o400)
        record.chmod(0o400)
        # Hard links commit without replacing an existing completed build.
        os.link(record, sidecar)
        try:
            os.link(dbfile, target)
        except BaseException:
            sidecar.unlink()
            raise
    return receipt


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sources", type=Path, required=True, help="Output from duckdb_sources.py")
    p.add_argument("--sql-root", type=Path, required=True, help="Reviewed <task>/<model>.sql files")
    p.add_argument("--output", type=Path, required=True, help="Private trusted databases")
    p.add_argument("--only", help="Comma-separated task list. Defaults to the full release.")
    args = p.parse_args(argv)
    counts = json.loads((HERE / "table.json").read_bytes())
    roots = [private_root(v) for v in (args.sources, args.sql_root, args.output)]
    if any(a.is_relative_to(b) for i, a in enumerate(roots) for j, b in enumerate(roots) if i != j):
        p.error("Use separate directories for sources, reviewed SQL and trusted databases")
    for task in selected(args.only, counts):
        proof = build_task(*roots, task, counts[task])
        print(task, len(proof["models"]), "models", proof["database_sha256"], flush=True)


if __name__ == "__main__":
    main()
