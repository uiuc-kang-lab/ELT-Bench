"""Airbyte local destination for the isolated, file-backed ELT-Bench warehouse.

Keep the raw JSON layout of destination-duckdb 0.6.0. Pass protocol state
messages through verbatim after a durable commit, including any alias fields.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from decimal import Decimal
import json
from pathlib import Path
import re
import stat
import sys

import duckdb


LOCAL = Path("/local")
MAX_RECORDS = 8192
MAX_BYTES = 8 * 1024 * 1024
ENCODE = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode
SPEC = {
    "documentationUrl": "https://docs.airbyte.com/integrations/destinations/duckdb",
    "connectionSpecification": {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "ELT-Bench DuckDB",
        "type": "object",
        "properties": {
            "destination_path": {"type": "string", "title": "Assigned DuckDB path"},
            "schema": {"type": "string", "enum": ["main"], "default": "main"},
        },
        "required": ["destination_path", "schema"],
        "additionalProperties": False,
    },
    "supportsIncremental": True,
    "supported_destination_sync_modes": ["append", "overwrite"],
}


def assigned_file(config):
    """Only the host runner can allocate a work directory."""
    if set(config) != {"destination_path", "schema"} or config.get("schema") != "main":
        raise ValueError("Expected the assigned path and main schema")
    match = re.fullmatch(
        r"/local/(elt-duckdb-[a-f0-9]{32})/warehouse\.duckdb", config["destination_path"]
    )
    if not match:
        raise ValueError("Invalid attempt path")
    directory = LOCAL / match.group(1)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("The allocated directory must already be mounted under /local")
    path = directory / "warehouse.duckdb"
    for file in (path, path.with_suffix(".duckdb.wal")):
        if file.is_symlink() or (
            file.exists() and (not stat.S_ISREG(file.stat().st_mode) or file.stat().st_nlink != 1)
        ):
            raise ValueError("Invalid DuckDB file or WAL")
    return path


def connect(config):
    return duckdb.connect(
        str(assigned_file(config)),
        config={
            "enable_external_access": "false",
            "autoload_known_extensions": "false",
            "autoinstall_known_extensions": "false",
            "threads": "1",
            "memory_limit": "768MB",
        },
    )


def streams(catalog):
    assigned = {}
    names = set()
    for item in catalog["streams"]:
        table = item["stream"]["name"]
        mode = item["destination_sync_mode"]
        if not re.fullmatch("[A-Za-z0-9_]+", table) or table.lower() in names:
            raise ValueError("Invalid or duplicate stream name")
        if mode not in {"append", "overwrite"}:
            raise ValueError("Unsupported destination mode")
        assigned[table] = mode
        names.add(table.lower())
    if not assigned:
        raise ValueError("An Airbyte connection needs at least one stream")
    return assigned


def _exact_json(value):
    """Encode nested JSON without converting incoming decimals to IEEE doubles."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, str):
        return json.encoder.encode_basestring(value)
    if isinstance(value, dict):
        return "{" + ",".join(_exact_json(k) + ":" + _exact_json(v) for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_exact_json(v) for v in value) + "]"
    return ENCODE(value)


def payload(value):
    try:
        return ENCODE(value)
    except TypeError:
        # Decimal is the only object returned by our decoder without a
        # built-in JSON encoding. Keep the common path in the C encoder.
        return _exact_json(value)


def flush(db, buffer):
    for table, rows in buffer.items():
        # One scalar binding avoids the driver's per-element Python type
        # inference. JSON always escapes line feeds inside strings.
        db.execute(
            f'INSERT INTO main."_airbyte_raw_{table}" '
            "SELECT uuid()::VARCHAR, current_timestamp, payload::JSON "
            "FROM unnest(string_split(?, chr(10))) AS batch(payload)",
            ["\n".join(rows)],
        )
    buffer.clear()


def write(config, catalog, messages):
    """Bound Python buffering independently of the source's checkpoint cadence."""
    assigned = streams(catalog)
    with connect(config) as db:
        db.begin()
        for table, mode in assigned.items():
            target = f'main."_airbyte_raw_{table}"'
            if mode == "overwrite":
                db.execute(f"DROP TABLE IF EXISTS {target}")
            db.execute(f"""CREATE TABLE IF NOT EXISTS {target} (
                _airbyte_ab_id VARCHAR NOT NULL, _airbyte_emitted_at TIMESTAMP, _airbyte_data JSON
            )""")
        buffer = defaultdict(list)
        decode = json.JSONDecoder(parse_float=Decimal).decode
        rows = size = 0
        for line in messages:
            message = decode(line)
            kind = message["type"]
            if kind == "RECORD":
                record = message["record"]
                stream = record["stream"]
                if stream not in assigned or not isinstance(record["data"], dict):
                    raise ValueError("Unexpected stream or record in destination input")
                data = payload(record["data"])
                buffer[stream].append(data)
                rows += 1
                size += len(data) if data.isascii() else len(data.encode("utf-8"))
                if rows >= MAX_RECORDS or size >= MAX_BYTES:
                    flush(db, buffer)
                    rows = size = 0
            elif kind == "STATE":
                if not isinstance(message["state"], dict):
                    raise ValueError("Invalid state message")
                flush(db, buffer)
                rows = size = 0
                db.commit()
                yield line
                db.begin()
            elif kind == "TRACE" and message["trace"]["type"] == "ERROR":
                raise ValueError("Source error before a checkpoint")
            elif kind not in {"LOG", "TRACE", "CONTROL"}:
                raise ValueError("Unknown Airbyte message")
        flush(db, buffer)
        db.commit()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("spec", "check", "write"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--catalog", type=Path)
    args = parser.parse_args(argv)
    if args.command == "spec":
        print(json.dumps({"type": "SPEC", "spec": SPEC}))
        return
    config = json.loads(args.config.read_bytes())
    if args.command == "check":
        try:
            with connect(config) as db:
                db.execute("SELECT 1")
            status = {"status": "SUCCEEDED"}
        except Exception:
            status = {"status": "FAILED", "message": "Check the assigned DuckDB mount and writer"}
        print(json.dumps({"type": "CONNECTION_STATUS", "connectionStatus": status}))
        return
    catalog = json.loads(args.catalog.read_bytes())
    for state in write(config, catalog, sys.stdin):
        print(state.rstrip("\r\n"), flush=True)


if __name__ == "__main__":
    main()
