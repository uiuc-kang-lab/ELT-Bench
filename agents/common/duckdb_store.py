"""Attempt-scoped DuckDB storage shared by the runners and the evaluator.

Airbyte can only see the working file under its /local mount. A completed
attempt publishes a private read-only snapshot, outside all solver mounts.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from uuid import uuid4


DEFAULT_ROOT = Path(__file__).resolve().parents[2] / ".state" / "duckdb"
SNOWFLAKE_MANIFEST = "snowflake-v5.json"
DATABASE = "warehouse.duckdb"
FORMAT = 1


def checked_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}", value):
        raise ValueError("Use a simple run or task name")
    return value


def _child(parent: Path, name: str) -> Path:
    path = parent / checked_name(name)
    if path.is_symlink():
        raise ValueError(f"Unexpected link in warehouse store: {name}")
    return path


def write_record(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        pending = Path(f.name)
        try:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def validate_file(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
        raise ValueError("Expected a nonempty, unlinked DuckDB database file")
    wal = path.with_name(path.name + ".wal")
    if wal.is_symlink() or (wal.exists() and wal.stat().st_size):
        raise ValueError(
            "DuckDB has an active or unrecovered WAL. Close all writers before grading."
        )


def open_read_only(path: Path):
    import duckdb

    validate_file(path)
    db = duckdb.connect(
        str(path),
        read_only=True,
        config={
            "enable_external_access": "false",
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
            "threads": "1",
        },
    )
    try:
        # Match the reference builder and dbt even on a host in a different
        # time zone. DuckDB exposes this setting after the connection opens.
        db.execute("SET TimeZone='UTC'")
    except Exception:
        db.close()
        raise
    return db


@dataclass(frozen=True)
class Snapshot:
    path: Path | None
    attempt: str
    sha256: str | None
    inputs_sha256: str


def task_directory(root: Path, run: str, task: str) -> Path:
    return _child(_child(root.expanduser().resolve(), run), task)


def read_run(root: Path, run: str) -> dict | None:
    path = _child(_child(root.expanduser().resolve(), run), "run.json")
    if not path.exists():
        return None
    record = json.loads(path.read_bytes())
    if record["version"] != FORMAT or record["run"] != run or not record["tasks"]:
        raise ValueError("Invalid DuckDB run record")
    return record


def declare_run(root: Path, run: str, settings: dict, inputs: dict[str, str]) -> None:
    """Record the denominator before any worker starts, including missing attempts.

    Separate invocations can add shards to one run. Never shrink the roster or
    mix model budgets, reference policies or changed inputs within it.
    """
    import fcntl

    directory = _child(root.expanduser().resolve(), run)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _child(directory, "roster.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = read_run(root, run)
        tasks = dict(previous["tasks"]) if previous else {}
        if previous and previous["settings"] != settings:
            raise ValueError("Run settings changed. Choose a new --run-id.")
        for name, value in inputs.items():
            checked_name(name)
            if name in tasks and tasks[name] != value:
                raise ValueError("DuckDB inputs changed. Choose a new --run-id.")
            tasks[name] = value
        if not tasks:
            raise ValueError("Empty DuckDB run")
        write_record(
            directory / "run.json",
            {
                "version": FORMAT,
                "run": run,
                "settings": settings,
                "tasks": tasks,
            },
        )


def _attempt_id(directory: Path, requested: str | None = None) -> str:
    value = requested or json.loads(_child(directory, "current.json").read_bytes())["attempt"]
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{32}", value):
        raise ValueError("Invalid DuckDB attempt ID")
    return value


def read_snapshot(root: Path, run: str, task: str, attempt: str | None = None) -> Snapshot:
    directory = task_directory(root, run, task)
    attempt = _attempt_id(directory, attempt)
    folder = _child(directory, attempt)
    record = json.loads(_child(folder, "manifest.json").read_bytes())
    if (record["version"], record["run"], record["task"], record["attempt"]) != (
        FORMAT,
        run,
        task,
        attempt,
    ):
        raise ValueError("Warehouse manifest belongs to a different run, task or attempt")
    roster = read_run(root, run)
    if roster and roster["tasks"].get(task) != record["inputs_sha256"]:
        raise ValueError("Warehouse input differs from the declared DuckDB run")
    if record.get("declared") and not roster:
        raise ValueError("Missing DuckDB run record")
    if record["status"] == "empty":
        return Snapshot(None, attempt, None, record["inputs_sha256"])
    if record["status"] != "ready":
        raise ValueError(f"DuckDB attempt {attempt} is not finalized")
    path = _child(folder, DATABASE)
    validate_file(path)
    if path.stat().st_size != record["bytes"] or digest(path) != record["sha256"]:
        raise ValueError("DuckDB snapshot differs from the finalized manifest")
    return Snapshot(path, attempt, record["sha256"], record["inputs_sha256"])


@dataclass(frozen=True)
class Attempt:
    directory: Path
    work: Path

    @property
    def id(self) -> str:
        return self.directory.name

    @property
    def destination_path(self) -> str:
        return f"/local/{self.work.name}/{DATABASE}"


def _publish(handle: Attempt, record: dict) -> None:
    source = handle.work / DATABASE
    manifest = handle.directory / "manifest.json"
    if not source.exists() and not source.is_symlink():
        # An agent may finish without loading anything. Never fall back to an older run.
        write_record(manifest, {**record, "status": "empty"})
        return

    # Hold a shared DuckDB file lock while copying. A writer that is still
    # active, an incompatible file, or a WAL must not produce a passing snapshot.
    target = handle.directory / DATABASE
    with open_read_only(source) as db:
        db.execute("SELECT 1")
        before = source.stat()
        with source.open("rb") as src, target.open("xb") as dst:
            if not os.path.samestat(before, os.fstat(src.fileno())):
                raise ValueError("DuckDB file changed during finalization")
            h = hashlib.sha256()
            while block := src.read(1024 * 1024):
                h.update(block)
                dst.write(block)
            dst.flush()
            os.fsync(dst.fileno())
        validate_file(source)
        after = source.stat()
        if (
            not os.path.samestat(before, after)
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_size != target.stat().st_size
        ):
            raise ValueError("DuckDB file changed during finalization")
    target.chmod(0o400)
    write_record(
        manifest,
        {
            **record,
            "status": "ready",
            "sha256": h.hexdigest(),
            "bytes": before.st_size,
        },
    )


@contextmanager
def warehouse_attempt(
    root: Path,
    run: str,
    task: str,
    local_root: Path,
    inputs_sha256: str,
    *,
    resume: str | None = None,
    require_new: bool = False,
):
    """Hold one writer lease per run and task. Only the current unfinished ID can resume."""
    import fcntl

    root = root.expanduser().resolve()
    local = local_root.expanduser().resolve(strict=True)
    if not local.is_dir() or local == root or local in root.parents or root in local.parents:
        raise ValueError("Use separate private storage and Airbyte /local roots")
    folder = task_directory(root, run, task)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _child(folder, "writer.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"A writer already owns {run}/{task}") from exc
        roster = read_run(root, run)
        if roster and roster["tasks"].get(task) != inputs_sha256:
            raise ValueError("DuckDB inputs differ from the declared run")
        if require_new and _child(folder, "current.json").exists():
            raise ValueError(
                "Run already has a DuckDB attempt. Use --overwrite or --resume-attempt."
            )
        attempt = _attempt_id(folder, resume) if resume else uuid4().hex
        directory = _child(folder, attempt)
        work = _child(local, f"elt-duckdb-{attempt}")
        manifest = directory / "manifest.json"
        record = dict(
            version=FORMAT,
            run=run,
            task=task,
            attempt=attempt,
            inputs_sha256=inputs_sha256,
            declared=bool(roster),
        )
        if resume:
            saved = json.loads(_child(directory, "manifest.json").read_bytes())
            if (
                attempt != _attempt_id(folder)
                or not work.is_dir()
                or saved.get("status") not in {"running", "interrupted"}
                or any(saved.get(k) != v for k, v in record.items())
                or saved.get("work_identity") != [work.stat().st_dev, work.stat().st_ino]
            ):
                raise ValueError(
                    "Can only resume the current unfinished attempt with unchanged inputs"
                )
            # A killed copy may have left an unpublished partial snapshot.
            _child(directory, DATABASE).unlink(missing_ok=True)
        else:
            directory.mkdir(mode=0o700)
            work.mkdir(mode=0o700)
            # Airbyte and the solver may run under different container UIDs.
            work.chmod(0o733)
        handle = Attempt(directory, work)
        active = {**record, "work_identity": [work.stat().st_dev, work.stat().st_ino]}
        write_record(manifest, {**active, "status": "running"})
        write_record(folder / "current.json", {"attempt": attempt})
        try:
            yield handle
            _publish(handle, record)
        except BaseException:
            write_record(manifest, {**active, "status": "interrupted"})
            raise
        else:
            shutil.rmtree(work)
