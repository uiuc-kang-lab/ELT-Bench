"""Build and check private, order-independent DuckDB source-content receipts.

The source for a release is either a verified staged input distribution or an
independent Airbyte load. Keep the latter distinct when a source applies type
conversions. The comparison never reads transformed models or cloud hashes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

import duckdb

if __package__:
    from .duckdb_connector import open_read_only
    from .duckdb_sources import HERE, identifier, private_root, selected, sha256
else:
    from duckdb_connector import open_read_only
    from duckdb_sources import HERE, identifier, private_root, selected, sha256


RULE = "duckdb-flat-v1"
SPARSE_RULE = "duckdb-sparse-v1"
ENCODE = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode
PROBE = (
    '{"B":"0007","a":12345678901234567890.123,"c":null,"d":"NA"}',
    '{"b":"7","A":0,"D":"☃","c":"2026-01-01 23:59:59.123456"}',
)


def _fields(pairs):
    obj = {}
    for key, value in pairs:
        name = key.casefold()
        if name in obj:
            raise ValueError("Ambiguous raw record fields")
        obj[name] = value
    return obj


def _invalid_number(_):
    raise ValueError("Invalid JSON number")


# Keep the exact text of numeric tokens. Converting a JSON decimal through
# binary floating point first can make changes to the low digits invisible.
DECODE = json.JSONDecoder(
    object_pairs_hook=_fields, parse_int=str, parse_float=str, parse_constant=_invalid_number
).decode


class _FieldsChanged(ValueError):
    """A valid flat object has a different field set from earlier records."""


def _record(text, mongo, *, sparse=False):
    if text is None:
        raise ValueError("Missing record payload")
    obj = DECODE(text)
    if not isinstance(obj, dict):
        raise TypeError("Expected a flat record")
    data = {
        k: v
        for k, v in obj.items()
        if not k.startswith(("_airbyte_", "_ab_")) and not (mongo and k == "_id")
    }
    if not data and not sparse:
        raise _FieldsChanged("Missing record fields")
    if any(isinstance(v, (list, dict)) for v in data.values()):
        raise ValueError("Expected a flat record")
    return {k: ("true" if v else "false") if isinstance(v, bool) else v for k, v in data.items()}


def _summary(columns, n, total, rule=RULE):
    # Addition retains multiplicity, unlike XOR. Python integers never wrap.
    stamp = ENCODE([rule, columns, n, str(total)]).encode()
    return {"columns": list(columns), "rows": n, "sha256": hashlib.sha256(stamp).hexdigest()}


def _string_layout(text, names):
    """Recognize a fixed set of keys with unescaped strings or nulls only.

    A full match proves the values are already in the canonical encoding. A
    different layout, escapes, numbers and booleans use the strict JSON path.
    Compile once after the decoder has validated the first row's field names.
    """
    if len(text) > 4096 or len(names) > 32:
        return None
    obj = json.loads(text, parse_int=str, parse_float=str)
    if len(obj) != len(names) or ENCODE(obj) != text:
        return None
    order = {key.casefold(): i for i, key in enumerate(obj, 1)}
    if set(order) != set(names):
        return None
    positions = tuple(order[k] for k in names)
    value = r'(null|"[^"\\\x00-\x1f]*")'
    pattern = ",".join(re.escape(ENCODE(k)) + ":" + value for k in obj)
    return re.compile("{" + pattern + "}").fullmatch, positions


def _fingerprint(rows, mongo=False, columns=None):
    names = tuple(columns) if columns else None
    keys = set(names) if names else None
    n = total = 0
    layout = None
    failures = 0
    for text in rows:
        result = None
        if layout is not None and text is not None:
            match, positions = layout
            if "\\" not in text:
                result = match(text)
            if not result:
                failures += 1
                if failures >= 32 and failures * 2 > n:
                    layout = None
        if result:
            values = result.group(*positions) if len(positions) > 1 else (result[1],)
            row = "[" + ",".join(values) + "]"
        else:
            data = _record(text, mongo)
            if names is None:
                names = tuple(sorted(data))
                keys = set(names)
            if len(data) != len(names) or data.keys() != keys:
                raise _FieldsChanged("Missing or unexpected record field")
            if n == 0:
                layout = _string_layout(text, names)
            row = ENCODE([data[k] for k in names])
        total += int.from_bytes(hashlib.sha256(row.encode()).digest(), "big")
        n += 1
    if not names:
        raise ValueError("Cannot infer fields in an empty stream")
    return _summary(names, n, total)


def _sparse_fingerprint(rows, mongo=False):
    """Hash present keys on each row so omitted fields stay distinct from nulls."""
    names = set()
    n = total = 0
    for text in rows:
        # The logical row may be empty after discarding connector metadata.
        # Hash it as [] and retain its multiplicity. Require at least one
        # named data field across the stream before accepting the layout.
        data = _record(text, mongo, sparse=True)
        names.update(data)
        row = ENCODE(sorted(data.items()))
        total += int.from_bytes(hashlib.sha256(row.encode()).digest(), "big")
        n += 1
    if not names:
        raise ValueError("Cannot infer fields in an empty stream")
    return _summary(sorted(names), n, total, SPARSE_RULE)


def _sparse_probe():
    return _sparse_fingerprint([PROBE[0], '{"a":null,"b":"0007"}'])["sha256"]


def _values(cursor):
    while batch := cursor.fetchmany(8192):
        for (text,) in batch:
            yield text


def _from_columns(db, table, columns, mongo=False):
    # The distribution stores plain CSV inputs as strings. Project these in
    # DuckDB in one pass. Other types go through the same JSON decoder used
    # for Airbyte so timestamps and numbers retain their serialized value.
    relation = "main." + identifier(table)
    description = db.execute(f"select * from {relation} limit 0").description
    names = {d[0].casefold(): d[0] for d in description}
    if len(names) != len(description) or [d[0] for d in description] != columns:
        raise ValueError("Staged fields disagree with receipt")
    keys = sorted(names)
    if any(str(d[1]) != "VARCHAR" for d in description) or any(
        k.startswith(("_airbyte_", "_ab_")) or (mongo and k == "_id") for k in keys
    ):
        return _fingerprint(
            _values(
                db.execute(f"select to_json(struct_pack(*COLUMNS(*)))::varchar from {relation}")
            ),
            mongo,
        )
    selection = ", ".join(identifier(names[name]) for name in keys)
    cur = db.execute(f"select to_json([{selection}])::varchar from {relation}")
    n = total = 0
    for row in _values(cur):
        # DuckDB prints uppercase hex for a few escaped control characters.
        if "\\u00" in row:
            row = ENCODE(json.loads(row))
        total += int.from_bytes(hashlib.sha256(row.encode()).digest(), "big")
        n += 1
    return _summary(keys, n, total)


class _Number(str):
    """Distinguish numeric tokens from JSON strings in a layout sample."""


def _database_fingerprint(db, sql, mongo, columns):
    """Aggregate simple fixed-layout records in DuckDB without losing hash bits.

    A regular expression with literal keys proves that each field is in its
    exact canonical representation. Use the decoder if even one row differs.
    The first sample only chooses a candidate layout, it never authorizes it.
    """
    sample = db.execute(sql + " LIMIT 128").fetchall()
    if len(sample) < 128 or not sample[0][0] or len(sample[0][0]) > 2048:
        return None
    first = sample[0][0]
    data = _record(first, mongo)
    keys = tuple(columns or sorted(data))
    obj = json.loads(first, parse_float=_Number, parse_int=_Number)
    # RE2's replacement syntax supports up to nine captured values. Any
    # ignored metadata, duplicate or unusual names also use the decoder.
    if (
        len(obj) > 9
        or (len(obj) > 4 and not any(isinstance(v, _Number) for v in obj.values()))
        or len(obj) != len(keys)
        or set(keys) != data.keys()
        or not all(re.fullmatch(r"[A-Za-z0-9_]+", name) for name in obj)
    ):
        return None
    fields, positions = [], {}
    for index, (name, value) in enumerate(obj.items(), 1):
        group = "\\" + str(index)
        if isinstance(value, _Number):
            token = r"(-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)"
            group = '"' + group + '"'
        elif isinstance(value, bool):
            token = "(true|false)"
            group = '"' + group + '"'
        else:
            token = r'(null|"[^"\\\x00-\x1f]*")'
        fields.append('"' + name + '":' + token)
        positions[name.casefold()] = group
    pattern = r"^\{" + ",".join(fields) + r"\}"
    match = re.compile(pattern).fullmatch
    if any(text is None or not match(text) for (text,) in sample):
        return None
    replacement = "[" + ",".join(positions[key] for key in keys) + "]"
    # regexp_replace returns the input unchanged on a miss. Check *both*
    # prefixes so an untrusted array cannot impersonate a successful match.
    # Sum four unsigned words separately in DuckDB's 128-bit accumulators.
    # Python recombines them with carry, matching the arbitrary-precision sum.
    sums = ", ".join(
        f"system.main.sum(('0x' || system.main.substr(h, {offset}, 16))::UBIGINT)"
        for offset in (1, 17, 33, 49)
    )
    aggregate = f"""
        WITH converted AS (
            SELECT raw, system.main.regexp_replace(raw, ?, ?) AS encoded
            FROM ({sql}) AS records(raw)
        ), hashed AS (
            SELECT CASE WHEN system.main.starts_with(raw, '{{') AND system.main.starts_with(encoded, '[')
                        THEN system.main.sha256(encoded) END AS h FROM converted
        )
        SELECT system.main.count(*), system.main.count(h), {sums} FROM hashed
    """
    n, valid, *words = db.execute(aggregate, [pattern + r"\z", replacement]).fetchone()
    if not n or n != valid:
        return None
    total = sum(word << (64 * i) for i, word in enumerate(reversed(words)))
    return _summary(keys, n, total)


def fingerprint_table(db, name, mongo, columns=None, *, sparse=False):
    table = "main." + identifier("_airbyte_raw_" + name)
    sql = f"SELECT _airbyte_data::VARCHAR FROM {table}"
    if sparse:
        return _sparse_fingerprint(_values(db.execute(sql)), mongo)
    fast = _database_fingerprint(db, sql, mongo, columns)
    if fast is not None:
        return fast
    return _fingerprint(_values(db.execute(sql)), mongo, columns)


def _receipt(stage, task, counts):
    root = stage / task
    path = root / "sources.duckdb"
    receipt = root / "inputs.json"
    if any(p.is_symlink() for p in (root, path, receipt)):
        raise ValueError("Unexpected source link")
    meta = json.loads(receipt.read_bytes())
    if (
        meta["format"] != 1
        or meta["task"] != task
        or meta["sha256"] != sha256(path)
        or {k: v["rows"] for k, v in meta["streams"].items()}
        != {k.casefold(): v for k, v in counts.items()}
    ):
        raise ValueError(f"Invalid input receipt for {task}")
    return path, meta


def task_fingerprints(root, task, counts, staged, previous=None):
    """Compute a complete inventory before publishing any stream for a task."""
    import yaml

    config = HERE.parent / "elt-bench/snowflake" / task / "config.yaml"
    mongo = {
        s.casefold()
        for s in yaml.safe_load(config.read_bytes())
        .get("mongodb", {})
        .get("config", {})
        .get("tables", [])
    }
    streams = {}
    if staged:
        path, meta = _receipt(root, task, counts)
        if meta["config_sha256"] != sha256(config):
            raise ValueError(f"Configuration changed for {task}")
        before = meta["sha256"]
    else:
        path = root / (task + ".duckdb")
        if path.is_symlink():
            raise ValueError("Unexpected database link")
        before = sha256(path)
    if previous is not None and before == previous["source_sha256"]:
        # The file bytes, source assignment, rule, probe, and engine were
        # independently checked. Still reject a newly created WAL.
        with open_read_only(path):
            pass
        if sha256(path) != before:
            raise ValueError(f"Input database changed for {task}")
        return previous
    with open_read_only(path) as db:
        if not staged:
            names = db.execute("""select lower(table_name) from information_schema.tables
                 where table_schema='main' and table_catalog=current_database()
                   and table_type='BASE TABLE' and starts_with(lower(table_name),'_airbyte_raw_')""").fetchall()
            if {name for (name,) in names} != {"_airbyte_raw_" + k.casefold() for k in counts}:
                raise ValueError(f"Unexpected raw inventory in {task}")
        for stream, expected in sorted(counts.items()):
            k = stream.casefold()
            if staged:
                rec = _from_columns(db, k, meta["streams"][k]["columns"], k in mongo)
            else:
                try:
                    rec = fingerprint_table(db, k, k in mongo)
                except _FieldsChanged:
                    # Some file connectors omit null fields. Only a trusted
                    # load can select this layout, never a graded attempt.
                    rec = fingerprint_table(db, k, k in mongo, sparse=True)
                    rec.update(layout=SPARSE_RULE, probe=_sparse_probe())
            if rec["rows"] != expected:
                raise ValueError(f"Unexpected row count for {task}.{k}")
            streams[k] = {**rec, "mongo": k in mongo}
    if sha256(path) != before:
        raise ValueError(f"Input database changed for {task}")
    return {"source_sha256": before, "config_sha256": sha256(config), "streams": streams}


def build(root, tasks, counts, *, staged, version, reuse=None, reuse_pin=None):
    if not version.strip() or not tasks:
        raise ValueError("A named release and tasks are required")
    entries = {}
    previous = {}
    if reuse is not None:
        meta = load(reuse, reuse_pin, tasks, counts)
        if (
            meta.get("origin") != ("staged" if staged else "airbyte")
            or meta.get("duckdb") != duckdb.__version__
        ):
            raise ValueError("Reusing content requires the same source kind and DuckDB version")
        previous = meta["tasks"]
    for task in tasks:
        old = previous.get(task)
        entries[task] = task_fingerprints(root, task, counts[task], staged, old)
        print(
            task,
            len(entries[task]["streams"]),
            "streams",
            "verified unchanged" if entries[task] is old else "computed",
            flush=True,
        )
    return {
        "warehouse": "duckdb",
        "version": version,
        "origin": "staged" if staged else "airbyte",
        "duckdb": duckdb.__version__,
        "rule": RULE,
        "probe": _fingerprint(PROBE),
        "tasks": entries,
    }


def load(path, pin, tasks, counts):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a source reference file")
    data = path.read_bytes()
    if not pin or hashlib.sha256(data).hexdigest() != pin:
        raise ValueError("Source content reference digest mismatch")
    meta = json.loads(data)
    if (
        meta.get("warehouse") != "duckdb"
        or meta.get("rule") != RULE
        or not meta.get("version")
        or meta.get("probe") != _fingerprint(PROBE)
        or meta.get("origin") not in {"airbyte", "staged"}
    ):
        raise ValueError("Incompatible source content reference")
    for task in tasks:
        expected = {k.casefold(): n for k, n in counts[task].items()}
        info = meta["tasks"].get(task, {})
        spec = info.get("streams", {})
        if not expected or {k: v["rows"] for k, v in spec.items()} != expected:
            raise ValueError(f"Incomplete source content reference for {task}")
        config = HERE.parent / "elt-bench/snowflake" / task / "config.yaml"
        if info["config_sha256"] != sha256(config):
            raise ValueError(f"Outdated configuration for {task}")
        for stream in spec.values():
            if ("layout" in stream or "probe" in stream) and (
                meta["origin"] != "airbyte"
                or stream.get("layout") != SPARSE_RULE
                or stream.get("probe") != _sparse_probe()
            ):
                raise ValueError("Incompatible sparse stream fingerprint")
            columns = stream["columns"]
            if (
                not columns
                or columns != sorted(set(columns))
                or not re.fullmatch("[a-f0-9]{64}", stream["sha256"])
                or not isinstance(stream["mongo"], bool)
            ):
                raise ValueError("Invalid stream fingerprint")
    return meta


def check_task(db, reference):
    result = {}
    for name, expected in reference["streams"].items():
        try:
            rec = fingerprint_table(
                db,
                name,
                expected["mongo"],
                expected["columns"],
                sparse=expected.get("layout") == SPARSE_RULE,
            )
            matched = all(rec[k] == expected[k] for k in ("columns", "rows", "sha256"))
            result[name] = {
                "status": "ok" if matched else "changed",
                "match": matched,
                "rows": rec["rows"],
                "sha256": rec["sha256"],
            }
        except (ValueError, duckdb.Error, TypeError, UnicodeError) as e:
            # Do not echo source data, SQL strings or private operator paths.
            result[name] = {"status": "error", "error": type(e).__name__, "match": False}
    return {"match": bool(result) and all(r["match"] for r in result.values()), "streams": result}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    inputs = p.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--sources", type=Path, help="Independent staged source databases")
    inputs.add_argument("--trusted-dir", type=Path, help="Independent original Airbyte loads")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--only")
    p.add_argument(
        "--reuse", type=Path, help="Previous compatible manifest for unchanged input files"
    )
    p.add_argument("--reuse-sha256", help="Required expected digest of the previous manifest")
    args = p.parse_args(argv)
    if bool(args.reuse) != bool(args.reuse_sha256):
        p.error("Supply --reuse and --reuse-sha256 together")
    counts = json.loads((HERE / "table.json").read_bytes())
    tasks = selected(args.only, counts)
    output = private_root(args.output)
    root = private_root(args.sources or args.trusted_dir)
    if args.output.is_symlink() or output.exists() or output.is_relative_to(root):
        raise FileExistsError("Choose a new reference path outside the input directory")
    data = build(
        root,
        tasks,
        counts,
        staged=bool(args.sources),
        version=args.version,
        reuse=args.reuse,
        reuse_pin=args.reuse_sha256,
    )
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        pending = Path(tmp) / "content.json"
        pending.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
        pending.chmod(0o400)
        os.link(pending, output)
    print("Content reference SHA-256", sha256(output))


if __name__ == "__main__":
    main()
