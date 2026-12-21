"""Freeze references from independently prepared operator databases, before agent runs."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import tempfile

import yaml

if __package__:
    from .duckdb_connector import DuckDBConnector
else:
    from duckdb_connector import DuckDBConnector

from common.duckdb_store import SNOWFLAKE_MANIFEST, checked_name, digest, write_record

EVALUATION_DIR = Path(__file__).resolve().parent
MANIFEST = "duckdb-references.json"
FORMAT = 1


def contract(evaluation: Path, task: str):
    model = evaluation.parent / "elt-bench" / "snowflake" / task / "data_model.yaml"
    definitions = yaml.safe_load(model.read_bytes())["models"]
    columns = {
        m["name"].casefold(): sorted(c["name"].casefold() for c in m["columns"])
        for m in definitions
    }
    queries = {p.stem: p for p in (evaluation / "sql" / task).glob("*.sql")}
    if (
        not queries
        or set(columns) != {key.casefold() for key in queries}
        or len(columns) != len(definitions)
        or len(columns) != len(queries)
    ):
        raise ValueError(f"Model definitions and grading queries disagree for {task}")
    # Query and CSV filenames are case-sensitive. DuckDB identifiers are not.
    return {key: columns[key.casefold()] for key in queries}, queries, digest(model)


def reference_files(root: Path, tasks, evaluation: Path):
    """Check the published table and column inventory before accepting any grade."""
    files, models, sql = {}, {}, {}
    for task in tasks:
        checked_name(task)
        directory = root / task
        columns, queries, models[task] = contract(evaluation, task)
        found = {p.stem for p in directory.glob("*.csv") if p.is_file()}
        if directory.is_symlink() or set(queries) != found:
            raise ValueError(
                f"Incomplete or unexpected reference set for {task}. "
                f"Missing {sorted(set(queries) - found)}, extra {sorted(found - set(queries))}"
            )
        for mart, query in sorted(queries.items()):
            table = directory / (mart + ".csv")
            if table.is_symlink():
                raise ValueError("Unexpected reference link")
            with table.open(encoding="utf-8-sig", newline="") as f:
                header = next(csv.reader(f), [])
            if sorted(k.casefold() for k in header) != columns[mart]:
                raise ValueError(f"Incorrect reference columns for {task}.{mart}")
            files[f"{task}/{mart}.csv"] = digest(table)
            sql[f"{task}/{mart}.sql"] = digest(query)
    return {
        "files": files,
        "models": models,
        "sql": sql,
        "sort_keys_sha256": digest(evaluation / "sort_key.json"),
    }


def verify(root, tasks, evaluation, counts, policy):
    inventory = reference_files(root, tasks, evaluation)
    path = root / MANIFEST
    if policy == "duckdb":
        if not path.is_file() or path.is_symlink():
            raise ValueError("Native DuckDB references require a frozen duckdb-references.json")
        meta = json.loads(path.read_bytes())
        if (
            meta["format"] != FORMAT
            or meta["warehouse"] != "duckdb"
            or not meta["version"]
            or not meta["source_revision"]
            or meta["sort_keys_sha256"] != inventory["sort_keys_sha256"]
        ):
            raise ValueError("Invalid or outdated DuckDB reference manifest")
        for task in tasks:
            if meta["raw_counts"].get(task) != counts[task] or not meta["source_sha256"].get(task):
                raise ValueError(f"Reference inventory changed for {task}")
        for field in ("files", "sql", "models"):
            for name, value in inventory[field].items():
                if meta[field].get(name) != value:
                    raise ValueError(f"Frozen DuckDB reference differs for {name}")
        inventory.update(
            manifest_sha256=digest(path),
            version=meta["version"],
            source_revision=meta["source_revision"],
        )
    elif path.exists():
        raise ValueError("A native DuckDB manifest requires the DuckDB reference policy")
    elif policy == "snowflake":
        # A directory name or a correct header alone cannot identify the v5 release.
        published = evaluation / SNOWFLAKE_MANIFEST
        meta = json.loads(published.read_bytes())
        original = json.loads((evaluation / "table.json").read_bytes())
        for task in tasks:
            if original.get(task) != counts[task]:
                raise ValueError(f"Source counts differ from the published release for {task}")
        for name, value in inventory["files"].items():
            if meta["files"].get(name) != value:
                raise ValueError(f"Snowflake v5 reference differs for {name}")
        inventory.update(
            manifest_sha256=digest(published),
            dataset=meta["dataset"],
            source_revision=meta["revision"],
        )
    return inventory


def freeze(trusted: Path, output: Path, tasks, counts, version, revision, evaluation: Path):
    import duckdb

    if not version.strip() or not revision.strip():
        raise ValueError("Provide a reference version and transformation source revision")
    if output.is_symlink() or output.exists():
        raise FileExistsError("Select a new reference directory. Existing releases are immutable.")
    output = output.resolve()
    trusted = trusted.resolve(strict=True)
    if output.is_relative_to(trusted) or trusted.is_relative_to(output):
        raise ValueError("Keep trusted databases separate from reference files")
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".duckdb-freeze-", dir=output.parent) as tmp:
        stage = Path(tmp) / "release"
        stage.mkdir(mode=0o700)
        sources = {}
        for task in tasks:
            checked_name(task)
            path = trusted / (task + ".duckdb")
            connector = DuckDBConnector({"file": path, "tasks": [task]})
            try:
                names = {name.casefold() for name in connector.list_tables("", task)}
                if not counts[task] or names != {name.casefold() for name in counts[task]}:
                    raise ValueError(f"Missing or unexpected raw tables for {task}")
                for stream, expected in counts[task].items():
                    if connector.table_size("", task, stream) != expected:
                        raise ValueError(f"Wrong source count for {task}.{stream}")
                sources[task] = connector.identity()[task]["sha256"]
                target = stage / task
                target.mkdir()
                _, queries, _ = contract(evaluation, task)
                for mart, query in queries.items():
                    connector.export_mart(
                        "", task, mart, query.read_text(), target / (mart + ".csv")
                    )
                if digest(path) != sources[task]:
                    raise ValueError(f"Trusted database changed during export for {task}")
            finally:
                connector.close()
        metadata = {
            "format": FORMAT,
            "warehouse": "duckdb",
            "version": version,
            "source_revision": revision,
            "duckdb": duckdb.__version__,
            "source_sha256": sources,
            "raw_counts": {t: counts[t] for t in tasks},
            **reference_files(stage, tasks, evaluation),
        }
        write_record(stage / MANIFEST, metadata)
        for file in stage.rglob("*"):
            if file.is_file():
                file.chmod(0o400)
        if output.exists() or output.is_symlink():
            raise FileExistsError(output)
        stage.rename(output)
    return digest(output / MANIFEST)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--trusted-dir",
        type=Path,
        required=True,
        help="Independent operator files named <task>.duckdb",
    )
    parser.add_argument("--output", type=Path, required=True, help="A new private directory")
    parser.add_argument("--version", required=True)
    parser.add_argument("--source-revision", required=True, help="Trusted transformation revision")
    parser.add_argument("--only", help="Comma-separated subset. Defaults to the whole release.")
    args = parser.parse_args(argv)
    counts = json.loads((EVALUATION_DIR / "table.json").read_bytes())
    tasks = sorted({t.strip() for t in args.only.split(",")} if args.only is not None else counts)
    if not tasks or set(tasks).difference(counts):
        parser.error("Unknown or empty task list")
    pin = freeze(
        args.trusted_dir,
        args.output,
        tasks,
        counts,
        args.version,
        args.source_revision,
        EVALUATION_DIR,
    )
    print(f"Froze {len(tasks)} task(s). Manifest SHA-256 {pin}")


if __name__ == "__main__":
    main()
