"""Generate and verify the files exposed to a DuckDB solver.

The published task, schemas and requirements are shared with Snowflake.
Only the Airbyte destination, job control and dbt profile change.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path
from uuid import UUID

import yaml

from .duckdb_store import checked_name

SOURCES = {
    "postgres": "source_postgres.md",
    "mongodb": "source_mongodb_v2.md",
    "custom_api": "source_custom_api.md",
    "aws_s3": "source_s3.md",
    "flat_files": "source_file.md",
}


def _uuid(value):
    try:
        return str(UUID(str(value)))
    except ValueError:
        raise ValueError("Expected an installed Airbyte workspace or definition UUID") from None


def assignment(source: Path, definition_id: str, airbyte: dict) -> dict:
    """No cloud destination, host paths or attempt identifiers in the seed."""
    document = yaml.safe_load((source / "config.yaml").read_bytes())
    document.pop("snowflake")
    if set(document) - {"Airbyte", *SOURCES}:
        raise ValueError(f"Unexpected assignment in {source.name}")
    settings = document["Airbyte"]["config"]
    settings.pop("snowflake_definition_id")
    settings["workspace_id"] = _uuid(airbyte["workspace_id"])
    for key in ("username", "password"):
        value = airbyte[key]
        if not isinstance(value, str) or not value.strip() or value.strip().startswith("<"):
            raise ValueError(f"Set the Airbyte {key} before generating DuckDB inputs")
        settings[key] = value
    if "postgres" in document and "postgres_definition_id" in airbyte:
        settings["postgres_definition_id"] = _uuid(airbyte["postgres_definition_id"])
    if "custom_api" in document:
        settings["custom_api_definition_id"] = _uuid(airbyte["api_definition_id"])
    document["duckdb"] = {"config": {"definition_id": _uuid(definition_id), "schema": "main"}}
    return document


def files_for(source: Path, document: dict) -> dict[str, Path]:
    """An allowlist also prevents shipping a prior solution or evaluation assets."""
    release = source.parent.parent
    root = release.parent
    setup = root / "setup"
    docs = root / "documentation"
    files = {
        "data_model.yaml": source / "data_model.yaml",
        "elt/main.tf": setup / "main.tf",
        "profiles.yml": setup / "duckdb_profiles.yml",
        "check_job_status.py": setup / "duckdb/check_job_status.py",
        "documentation/README.md": setup / "duckdb/workspace.md",
    }
    guides = ["airbyte_Provider.md", "connection.md", "trigger_job.md", "destination_duckdb.md"]
    streams = []
    for family, guide in SOURCES.items():
        if family not in document:
            continue
        guides.append(guide)
        config = document[family]
        if family in ("flat_files", "aws_s3"):
            entries = config if family == "flat_files" else config["data"]
            names = [entry["table"] for entry in entries if entry["sync_mode"]]
            if len(names) != len(entries):
                raise ValueError(f"Missing sync mode in {source.name}")
        else:
            names = config["config"]["tables"] if config["config"]["sync_mode"] else []
        if not names:
            raise ValueError(f"Missing {family} streams in {source.name}")
        streams.extend(name.casefold() for name in names)
    files.update({"documentation/" + name: docs / name for name in guides})
    schemas = release / "schemas" / source.name
    tables = list(schemas.glob("*.csv"))
    if (
        not tables
        or len(set(streams)) != len(streams)
        or sorted(streams) != sorted(path.stem.casefold() for path in tables)
    ):
        raise ValueError(f"Source streams and schemas differ for {source.name}")
    files.update({"schemas/" + path.name: path for path in tables})
    for name, path in files.items():
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Invalid release file {name} for {source.name}")
    return files


def _installed(directory: Path) -> set[str]:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"Missing or linked solver directory for {directory.name}")
    installed = set()
    for path in directory.rglob("*"):
        name = path.relative_to(directory).as_posix()
        if not path.is_symlink():
            if path.is_dir() and name in {"documentation", "schemas", "elt"}:
                continue
            if path.is_file():
                installed.add(name)
                continue
        raise ValueError(f"Unexpected file or link in inputs for {directory.name}")
    return installed


def generate(release: Path, dest: Path, definition_id: str, airbyte: dict) -> tuple[int, Path]:
    """Stage each bundle privately. Never delete an unrelated workspace."""
    tasks = sorted(d for d in release.iterdir() if d.is_dir() and not d.name.startswith("."))
    if not tasks:
        raise ValueError("No published tasks")
    if dest.is_symlink() or dest.resolve().is_relative_to(release.parent.resolve()):
        raise ValueError("Choose an input folder outside the published tasks")
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    plans = []
    for source in tasks:
        final = dest / checked_name(source.name)
        document = assignment(source, definition_id, airbyte)
        files = files_for(source, document)
        if final.is_symlink() or (
            final.exists() and _installed(final) - files.keys() - {"config.yaml"}
        ):
            raise ValueError(f"Use a clean DuckDB input folder for {source.name}")
        plans.append((final, document, files))
    for final, document, files in plans:
        with tempfile.TemporaryDirectory(dir=dest) as tmp:
            new = Path(tmp) / "new"
            new.mkdir(mode=0o700)
            for name, origin in files.items():
                target = new / name
                target.parent.mkdir(exist_ok=True)
                shutil.copyfile(origin, target)
            config = new / "config.yaml"
            config.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
            config.chmod(0o600)
            old = Path(tmp) / "old"
            if final.exists():
                final.rename(old)
            try:
                new.rename(final)
            except BaseException:
                if old.exists() and not final.exists():
                    old.rename(final)
                raise
    return len(plans), dest


def preflight(inputs: Path, release: Path, tasks: list[str]) -> None:
    """Verify the entire requested roster before starting the first attempt."""
    for name in tasks:
        source = release / checked_name(name)
        local = inputs / name
        installed = _installed(local)
        if source.is_symlink() or "config.yaml" not in installed:
            raise ValueError(f"Missing or linked assignment for {name}")
        try:
            doc = yaml.safe_load((local / "config.yaml").read_bytes())
            expected = assignment(
                source,
                doc["duckdb"]["config"]["definition_id"],
                {
                    **doc["Airbyte"]["config"],
                    "api_definition_id": doc["Airbyte"]["config"].get("custom_api_definition_id"),
                },
            )
        except (KeyError, TypeError, AttributeError, yaml.YAMLError):
            raise ValueError(f"Invalid task configuration for {name}") from None
        if doc != expected:
            raise ValueError(f"Input assignment differs from published task {name}")
        files = files_for(source, expected)
        if installed != {*files, "config.yaml"}:
            raise ValueError(f"Unexpected or missing solver files for {name}")
        for rel, original in files.items():
            if (local / rel).read_bytes() != original.read_bytes():
                raise ValueError(f"Modified solver file {rel} for {name}")


TASK = """Build the assigned ELT pipeline in /workspace/elt. Preserve the supplied files.
Read /workspace/config.yaml, /workspace/data_model.yaml, /workspace/schemas/
and /workspace/documentation/README.md. Keep credentials and state private.

Configure Airbyte in a new Terraform file alongside the supplied main.tf.
Use the assigned workspace, sources, streams, sync modes, destination and
connection settings. Initialize, validate, plan and apply the configuration.
Trigger a sync for each applied connection through the Airbyte API. Wait
for each sync to succeed before starting the next one. Check the applied
connections with python /workspace/check_job_status.py --timeout 90.

Use one dbt project with the supplied profile and the synced tables in
DuckDB. Write a model for each requested table. From the project directory
run dbt run --profiles-dir /workspace. Verify the resulting tables against
the requirements. Diagnose errors before retrying and report any unresolved
failures. Leave the working files and database in place."""


def adapt(text: str) -> str:
    """Preserve harness tool instructions, result format and SWE template fields."""
    text = re.sub(r"\b(?:Snowflake|Databricks|Redshift)\b", "DuckDB", text)
    if "1. Initialize the Airbyte Provider" in text:
        text, n = re.subn(
            r"(?ms)^We're currently building the ELT pipeline.*?^5\. Terminate the Task:[^\n]*",
            lambda _: TASK,
            text,
        )
        if n != 1:
            raise ValueError("Unsupported task prompt. Check the DuckDB instructions.")
    return text.replace(
        "only files under\n{container_workdir} are visible.",
        "the assigned database is mounted at /duckdb/warehouse.duckdb.",
    )
