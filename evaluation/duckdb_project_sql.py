"""Resolve other benchmarks' model SQL into private, inspectable DuckDB drafts.

Read-only static compilation of SELECT dependencies. No project code, macros,
profiles, answer databases, or other build products are loaded or executed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tempfile
from collections import defaultdict
from pathlib import Path

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

if __package__:
    from .duckdb_reference_sql import DIALECTS, inspect_sql
    from .duckdb_sources import HERE, private_root, selected
else:
    from duckdb_reference_sql import DIALECTS, inspect_sql
    from duckdb_sources import HERE, private_root, selected

LITERAL_CALL = re.compile(r"""\{\{\s*(ref|var)\s*\(\s*['"](\w+)['"]\s*\)\s*\}\}""")
SOURCE_CALL = re.compile(r"""\{\{\s*source\s*\(\s*['"](\w+)['"]\s*,\s*['"](\w+)['"]\s*\)\s*\}\}""")
SKIP = {"target", "tests", "logs", "dbt_packages", "node_modules", "__pycache__"}


def _project_files(root):
    paths = defaultdict(list)
    for path in sorted(root.rglob("*.sql")):
        if any(part.startswith(".") or part in SKIP for part in path.relative_to(root).parts):
            continue
        if path.resolve() != path or not path.is_file():
            raise ValueError("Use regular SQL files in the project directory")
        paths[path.stem.casefold()].append(path)
    return paths


def _parse(data, dialect):
    def replace(m):
        namespace = "project_ref" if m[1] == "ref" else "project_var"
        return f'{namespace}."{m[2]}"'

    code = SOURCE_CALL.sub(r'"\1"."\2"', LITERAL_CALL.sub(replace, data))
    if any(t in code for t in ("{{", "{%", "{#")):
        raise ValueError("Project has unsupported macros. Review or compile separately")
    statements = [stmt for stmt in parse(code, read=dialect) if stmt is not None]
    if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.SetOperation)):
        raise ValueError("Only a single SELECT is supported")
    stmt = statements[0]
    if stmt.find(exp.DML, exp.DDL, exp.Into, exp.Command):
        raise ValueError("Expected a read-only query")
    return stmt


def resolve(model, root, files, dialect, task, counts, bindings, originals):
    """Inline only unambiguous project dependencies. Every leaf must be declared."""
    known = {x.casefold() for x in counts}
    active = set()
    aliases = {}
    ctes = []

    def visit(name):
        if name in active:
            raise ValueError(f"Cyclic reference to {name}")
        if name in aliases:
            return aliases[name]
        choices = files.get(name, ())
        if len(choices) != 1:
            raise ValueError(f"Missing or ambiguous project model {name}")
        path = choices[0]
        data = path.read_bytes()
        originals[str(path.relative_to(root))] = hashlib.sha256(data).hexdigest()
        query = _parse(data.decode("utf-8-sig"), dialect)
        active.add(name)
        for scope in traverse_scope(query):
            for _, table in scope.selected_sources.values():
                if not isinstance(table, exp.Table):
                    continue
                if not isinstance(table.this, exp.Identifier) or table.catalog:
                    raise ValueError("Unexpected qualified or external source")
                schema = table.db.casefold()
                leaf = table.name.casefold()
                key = f"{schema}.{leaf}" if schema else leaf
                if schema == "project_var":
                    key = f"var.{leaf}"
                if key in bindings:
                    target, namespace = bindings[key], "main"
                elif schema in ("main", "raw", "") and leaf in known:
                    target, namespace = leaf, "main"
                elif (
                    schema
                    in (
                        "project_ref",
                        "models",
                        "mart",
                        "marts",
                        "intermediate",
                        "staging",
                        "utils",
                        "",
                    )
                    and leaf in files
                ):
                    target, namespace = visit(leaf), None
                else:
                    raise ValueError(f"Supply a reviewed source mapping for {key}")
                if target != leaf and not table.alias:
                    table.set(
                        "alias", exp.TableAlias(this=exp.to_identifier(table.name, quoted=True))
                    )
                table.set("db", exp.to_identifier(namespace) if namespace else None)
                table.set("this", exp.to_identifier(target, quoted=True))
        active.remove(name)
        alias = f"__ref_sql_{len(ctes)}"
        aliases[name] = alias
        sql = query.sql(dialect="duckdb", pretty=True, unsupported_level=ErrorLevel.RAISE)
        ctes.append(f'"{alias}" AS (\n{sql}\n)')
        return alias

    final = visit(model.casefold())
    text = "WITH " + ",\n".join(ctes) + f'\nSELECT * FROM "{final}"\n'
    _, streams = inspect_sql(text, "duckdb", task, counts)
    return text, sorted({t.name.casefold() for t in streams})


def prepare(specs, output, counts, *, evaluation=HERE):
    output = private_root(output)
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    if not isinstance(specs, list) or not specs:
        raise ValueError("Provide a nonempty list of reference projects")
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    seen = set()
    records = []
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".projects-") as tmp:
        draft = Path(tmp) / "review"
        draft.mkdir(mode=0o700)
        for item in specs:
            (task,) = selected(item["task"], counts)
            label = item["label"]
            dialect = item["dialect"]
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", label) or (label.casefold(), task) in seen:
                raise ValueError("Use a unique project label per task")
            if dialect not in DIALECTS:
                raise ValueError("Unsupported SQL dialect")
            root = Path(item["root"]).resolve(strict=True)
            if not root.is_dir() or output.is_relative_to(root):
                raise ValueError("Choose a separate SQL project directory")
            files = _project_files(root)
            seen.add((label.casefold(), task))
            mappings = item.get("sources", {})
            bindings = {k.casefold(): v.casefold() for k, v in mappings.items()}
            if len(bindings) != len(mappings) or not set(bindings.values()) <= {
                k.casefold() for k in counts[task]
            }:
                raise ValueError("Project mapping must use a declared task stream")
            for query in sorted((evaluation / "sql" / task).glob("*.sql")):
                name = query.stem
                rec = {
                    "task": task,
                    "model": name,
                    "project": label,
                    "dialect": dialect,
                    "bindings": bindings,
                    "files": {},
                }
                records.append(rec)
                if name.casefold() not in files:
                    rec["status"] = "missing"
                    continue
                try:
                    sql, streams = resolve(
                        name, root, files, dialect, task, counts[task], bindings, rec["files"]
                    )
                except (ValueError, SqlglotError, RecursionError) as err:
                    rec.update(status="needs_review", reason=str(err)[:350])
                    continue
                path = draft / label / task / query.name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(sql)
                rec.update(
                    status="draft",
                    streams=streams,
                    duckdb_sha256=hashlib.sha256(sql.encode()).hexdigest(),
                )
        (draft / "inventory.json").write_text(json.dumps(records, indent=2, sort_keys=True) + "\n")
        draft.rename(output)
    return records


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--projects",
        required=True,
        type=Path,
        help="Private JSON list of task, label, dialect, root and optional source mappings",
    )
    p.add_argument("--output", required=True, type=Path)
    args = p.parse_args(argv)
    records = prepare(
        json.loads(args.projects.read_bytes()),
        args.output,
        json.loads((HERE / "table.json").read_bytes()),
    )
    for status in ("draft", "needs_review", "missing"):
        print(status, sum(t["status"] == status for t in records))
    if not any(r["status"] == "draft" for r in records):
        raise SystemExit("Review the project inputs in inventory.json")


if __name__ == "__main__":
    main()
