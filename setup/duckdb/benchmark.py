"""Compare destination processes on identical Airbyte records, with Docker networking disabled."""

import argparse
import csv
import hashlib
import json
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from uuid import uuid4


def measure(entrypoint, rows, interval):
    """Run as a fresh parent inside each Linux image so ru_maxrss is per trial."""
    with Path("/fixture/events.jsonl").open("rb") as stream:
        start = time.monotonic()
        result = subprocess.run(
            [
                *entrypoint,
                "write",
                "--config",
                "/config.json",
                "--catalog",
                "/fixture/catalog.json",
            ],
            stdin=stream,
            stdout=subprocess.PIPE,
            check=True,
        )
        elapsed = time.monotonic() - start
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    states = [
        item for item in map(json.loads, result.stdout.splitlines()) if item["type"] == "STATE"
    ]
    if [s["state"].get("data", {}).get("rows") for s in states] != [
        *range(interval, rows, interval),
        rows,
    ]:
        raise RuntimeError("Missing, repeated or misordered checkpoint")
    print(
        json.dumps(
            {
                "cpu_s": usage.ru_utime + usage.ru_stime,
                "wall_s": elapsed,
                "peak_rss_kib": usage.ru_maxrss,
            }
        )
    )


def records(source, rows):
    if not source:
        for i in range(rows):
            yield {"id": i, "category": f"group-{i % 23}", "quantity": i % 47}
        return
    with source.open(encoding="utf-8-sig", newline="") as f:
        left = rows
        while left:
            before = left
            for item in csv.DictReader(f):
                yield item
                left -= 1
                if not left:
                    return
            if before == left:
                raise ValueError("Use a nonempty CSV with a header")
            f.seek(0)


def fixture(root, source, rows, interval):
    catalog = {
        "streams": [
            {
                "stream": {
                    "name": "demo",
                    "json_schema": {"type": "object"},
                    "supported_sync_modes": ["full_refresh"],
                },
                "sync_mode": "full_refresh",
                "destination_sync_mode": "append",
            }
        ]
    }
    (root / "catalog.json").write_text(json.dumps(catalog))
    (root / "probe.py").write_bytes(Path(__file__).read_bytes())
    target = root / "events.jsonl"
    h = hashlib.sha256()
    with target.open("wb") as f:
        for index, item in enumerate(records(source, rows), start=1):
            record = {"stream": "demo", "data": item, "emitted_at": 1700000000000}
            line = json.dumps({"type": "RECORD", "record": record}).encode() + b"\n"
            h.update(line)
            f.write(line)
            if index % interval == 0 or index == rows:
                state = {"type": "STATE", "state": {"data": {"rows": index}}}
                line = json.dumps(state).encode() + b"\n"
                h.update(line)
                f.write(line)
    metadata = {
        "input_bytes": target.stat().st_size,
        "input_sha256": h.hexdigest(),
        "checkpoint_every": interval,
        "source": "generated",
    }
    if source:
        with source.open("rb") as f:
            metadata.update(source="CSV", csv_sha256=hashlib.file_digest(f, "sha256").hexdigest())
    return metadata


def inspect_image(image):
    info = json.loads(subprocess.check_output(["docker", "image", "inspect", image]))[0]
    return info["Id"], info["Config"]["Entrypoint"], info["Os"] + "/" + info["Architecture"]


def trial(root, image, entrypoint, rows, interval):
    import duckdb

    with tempfile.TemporaryDirectory(dir=root) as tmp:
        directory = Path(tmp)
        mount = directory / ("elt-duckdb-" + uuid4().hex)
        mount.mkdir()
        mount.chmod(0o733)
        config = directory / "config.json"
        config.write_text(
            json.dumps(
                {"destination_path": f"/local/{mount.name}/warehouse.duckdb", "schema": "main"}
            )
        )
        output = subprocess.check_output(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--pull",
                "never",
                "--cpus",
                "1",
                "--memory",
                "2g",
                "-v",
                f"{root / 'fixture'}:/fixture:ro",
                "-v",
                f"{mount}:/local/{mount.name}",
                "-v",
                f"{config}:/config.json:ro",
                "--entrypoint",
                "python",
                image,
                "/fixture/probe.py",
                "--measure",
                json.dumps(entrypoint),
                str(rows),
                str(interval),
            ]
        )
        stats = json.loads(output)
        path = mount / "warehouse.duckdb"
        stats["database_bytes"] = path.stat().st_size
        with duckdb.connect(
            str(path),
            read_only=True,
            config={
                "enable_external_access": "false",
                "threads": "1",
            },
        ) as db:
            count, distinct, fingerprint = db.execute("""
                SELECT COUNT(*), COUNT(DISTINCT _airbyte_ab_id), SUM(hash(json(_airbyte_data)))
                FROM main._airbyte_raw_demo
            """).fetchone()
        if count != rows or distinct != rows:
            raise RuntimeError("Incorrect record or identifier count")
        return stats, fingerprint


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="airbyte/destination-duckdb:0.6.0")
    parser.add_argument("--candidate", default="local/elt-bench-duckdb:0.1")
    parser.add_argument("--rows", type=int, default=100000)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument(
        "--checkpoint-every", type=int, help="Records per state (default: one final state)"
    )
    parser.add_argument("--csv", type=Path, help="Repeat the CSV from its first record as needed")
    args = parser.parse_args()
    interval = args.rows if args.checkpoint_every is None else args.checkpoint_every
    if min(args.rows, args.runs, interval) < 1:
        parser.error("Rows, runs and checkpoint interval must be positive")
    images = {k: inspect_image(getattr(args, k)) for k in ("baseline", "candidate")}
    if images["baseline"][2] != images["candidate"][2]:
        parser.error("Use images for the same platform")
    results = {
        k: {"tag": getattr(args, k), "image": pair[0], "trials": []} for k, pair in images.items()
    }
    with tempfile.TemporaryDirectory(prefix="elt-input-") as tmp:
        root = Path(tmp).resolve()
        inputs = root / "fixture"
        inputs.mkdir()
        metadata = fixture(inputs, args.csv, args.rows, interval)
        metadata.update(platform=images["baseline"][2], cpus=1, memory_bytes=2**31, network="none")
        expected = None
        for i in range(args.runs):
            for name in list(images) if i % 2 == 0 else reversed(images):
                print(f"Trial {i + 1}/{args.runs} {name}", file=sys.stderr, flush=True)
                stats, fingerprint = trial(root, *images[name][:2], args.rows, interval)
                if expected is not None and fingerprint != expected:
                    raise RuntimeError("Destination payload hashes differ")
                expected = fingerprint
                results[name]["trials"].append(stats)
    for data in results.values():
        data["median"] = {
            key: statistics.median(s[key] for s in data["trials"]) for key in data["trials"][0]
        }
    print(json.dumps({"rows": args.rows, **metadata, **results}, indent=2))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--measure"]:
        measure(json.loads(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]))
    else:
        main()
