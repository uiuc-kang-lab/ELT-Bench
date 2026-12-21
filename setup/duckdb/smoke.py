"""Exercise the destination, Terraform schema, dbt and a retained file without network access."""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

SETUP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SETUP.parent / "agents"))
from common.duckdb_store import DATABASE, open_read_only, read_snapshot, warehouse_attempt  # noqa: E402


def docker(image, mounts, *command, stdin=""):
    volumes = [arg for source, target in mounts for arg in ("-v", f"{source}:{target}")]
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "-i",
            "-e",
            "DBT_SEND_ANONYMOUS_USAGE_STATS=false",
            *volumes,
            image,
            *command,
        ],
        text=True,
        input=stdin,
        stdout=subprocess.PIPE,
        check=True,
    )
    return result.stdout


@contextmanager
def probe_attempt(private, local):
    """Use the same allocation and publication code as a real run."""
    handle = None
    try:
        with warehouse_attempt(private, "smoke", "demo", local, "fixture") as handle:
            yield handle
    finally:
        if handle and handle.work.is_dir():
            # A failed remote check may still have an active writer. Only
            # remove an empty directory. Never sweep other Airbyte jobs.
            try:
                handle.work.rmdir()
            except OSError:
                print(f"Inspect the unfinished test directory {handle.work}", file=sys.stderr)


def probe_mount(path, config):
    """Require a newly created file before starting any local writer."""
    print("Use this configuration for a connection check in the dedicated Airbyte workspace.")
    print(json.dumps(config, indent=2))
    input("Press Enter after the destination check succeeds and its worker stops. ")
    if not path.is_file():
        raise RuntimeError("No file appeared on the host. Check the worker's /local mount.")
    with open_read_only(path) as db:
        if db.execute("SELECT count(*) FROM information_schema.tables").fetchone()[0]:
            raise RuntimeError("A fresh destination check should produce an empty database")
    print("The Airbyte test file is readable on the host.")


def check(root, connector, agent, *, probe=None):
    local, private, fixture, workspace = [
        root / name for name in ("local", "store", "fixture", "work")
    ]
    if probe is None:
        local.mkdir()
    else:
        local = probe.expanduser().resolve(strict=True)
    for directory in (fixture, workspace):
        directory.mkdir()
    shutil.copyfile(SETUP / "duckdb_profiles.yml", workspace / "profiles.yml")
    shutil.copyfile(SETUP / "main.tf", workspace / "main.tf")
    (workspace / "dbt_project.yml").write_text(
        "name: smoke\nversion: '1.0'\nprofile: elt_environment\n"
    )
    (workspace / "models").mkdir()
    (workspace / "models" / "sample.sql").write_text(
        "{{ config(materialized='table') }}\n"
        "SELECT sum((_airbyte_data->>'id')::INTEGER) AS value FROM main._airbyte_raw_demo\n"
    )
    with probe_attempt(private, local) as handle:
        config = {"destination_path": handle.destination_path, "schema": "main"}
        if probe is not None:
            probe_mount(handle.work / DATABASE, config)
        (fixture / "config.json").write_text(json.dumps(config))
        (fixture / "catalog.json").write_text(
            json.dumps(
                {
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
            )
        )
        mounts = [(handle.work, "/local/" + handle.work.name), (fixture, "/fixture:ro")]
        common = ["--config", "/fixture/config.json"]
        status = docker(connector, mounts, "check", *common)
        if not any(
            json.loads(line).get("connectionStatus", {}).get("status") == "SUCCEEDED"
            for line in status.splitlines()
        ):
            raise RuntimeError("Destination check failed")
        for value in (1, 2):
            state = {
                "type": "STATE",
                "state": {
                    "type": "STREAM",
                    "stream": {
                        "stream_descriptor": {"name": "demo"},
                        "stream_state": {"cursor": value},
                    },
                },
            }
            record = {
                "type": "RECORD",
                "record": {
                    "stream": "demo",
                    "data": {"id": value},
                    "emitted_at": 1700000000000,
                },
            }
            output = docker(
                connector,
                mounts,
                "write",
                *common,
                "--catalog",
                "/fixture/catalog.json",
                stdin=json.dumps(record) + "\n" + json.dumps(state) + "\n",
            )
            if state not in [json.loads(line) for line in output.splitlines()]:
                raise RuntimeError("The connector did not acknowledge the expected checkpoint")
            with open_read_only(handle.work / DATABASE) as db:
                if db.execute("SELECT count(*) FROM main._airbyte_raw_demo").fetchone() != (value,):
                    raise RuntimeError("Writes did not persist across destination jobs")
        # Validate the pinned provider locally. Never apply or contact Airbyte.
        (workspace / "destination.tf").write_text(
            'resource "airbyte_destination_custom" "demo" {\n'
            '  name = "demo"\n'
            f'  workspace_id = "{uuid4()}"\n'
            f'  definition_id = "{uuid4()}"\n'
            f"  configuration = jsonencode({json.dumps(config)})\n"
            "}\n"
        )
        print(
            docker(
                agent,
                [(workspace, "/workspace"), (handle.work, "/duckdb")],
                "sh",
                "-ec",
                "cd /workspace\nterraform init -backend=false -input=false -no-color\n"
                "terraform validate -no-color\ndbt run --profiles-dir /workspace --no-use-colors",
            )
        )
    snapshot = read_snapshot(private, "smoke", "demo")
    if snapshot.path is None or handle.work.exists():
        raise RuntimeError("Missing snapshot or stale working directory")
    with open_read_only(snapshot.path) as db:
        if db.execute("SELECT value FROM elt_models.sample").fetchall() != [(3,)]:
            raise RuntimeError("Unexpected dbt result after worker exit")
    print("Two separate writes and the dbt model survived worker exit.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connector", default="local/elt-bench-duckdb:0.1")
    parser.add_argument("--agent", default="elt-swe-duckdb:latest")
    parser.add_argument(
        "--probe-airbyte-mount",
        type=Path,
        help="Wait for a real destination check on the host directory mounted at /local",
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="elt-duckdb-check-") as tmp:
        check(Path(tmp).resolve(), args.connector, args.agent, probe=args.probe_airbyte_mount)


if __name__ == "__main__":
    main()
