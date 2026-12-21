"""Host settings and mounts for a single persistent DuckDB task."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import uuid4

import yaml

from .duckdb_inputs import preflight
from .duckdb_store import (
    DATABASE,
    DEFAULT_ROOT,
    SNOWFLAKE_MANIFEST,
    Attempt,
    checked_name,
    declare_run,
    digest,
    open_read_only,
    read_run,
    read_snapshot,
    task_directory,
    warehouse_attempt,
    write_record,
)

IMAGES = {
    "codex": "elt-swe-duckdb:latest",
    "claude": "elt-claude-duckdb:latest",
    "openhands": "elt-openhands-duckdb:1.19.1",
    "swe": "elt-swe-duckdb:latest",
    "codex-cli": "elt-swe-codex-duckdb:latest",
    "joyagent": "elt-swe-joyagent-duckdb:latest",
    "deepanalyze": "elt-swe-deepanalyze-duckdb:latest",
}


def add_warehouse_args(parser: argparse.ArgumentParser, *, has_dry_run: bool = False) -> None:
    group = parser.add_argument_group("DuckDB")
    if not has_dry_run:
        group.add_argument(
            "--dry-run",
            action="store_true",
            help="Check DuckDB inputs without starting Docker or inference",
        )
    group.add_argument(
        "--content-sha256", help="Pin the private source-content inventory before inference"
    )
    group.add_argument("--warehouse-root", type=Path, help="Private retained snapshots")
    group.add_argument(
        "--airbyte-local-root",
        type=Path,
        help="Host directory mounted at /local by Airbyte workers",
    )
    group.add_argument("--run-id", help="Run name for retained databases and task outputs")
    group.add_argument("--duckdb-image", help="Override the agent's DuckDB image")
    group.add_argument(
        "--reference-set",
        choices=("duckdb", "snowflake"),
        help="Declare native or Snowflake compatibility scoring before the run",
    )
    group.add_argument("--manifest-sha256", help="Pin the frozen native reference manifest")
    group.add_argument(
        "--resume-attempt", help="Reopen the named unfinished task after stopping previous writers"
    )


def fingerprint(directory: Path) -> str:
    """Pin file contents and names without publishing solver settings."""
    h = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("Unexpected link in solver input")
        if path.is_file():
            h.update(path.relative_to(directory).as_posix().encode() + b"\0")
            h.update(bytes.fromhex(digest(path)))
    return h.hexdigest()


def check_seed_files(inputs: Path, workspace: Path) -> None:
    """Resume keeps the solver's work but never carries a modified assignment forward."""
    for source in inputs.rglob("*"):
        rel = source.relative_to(inputs)
        if rel.as_posix() == "config.yaml":
            continue  # Always replaced from the trusted inputs before starting a worker.
        target = workspace / rel
        if (
            target.is_symlink()
            or (source.is_dir() and not target.is_dir())
            or (source.is_file() and (not target.is_file() or digest(target) != digest(source)))
        ):
            raise ValueError(f"Changed or missing assignment file on resume: {rel}")


def archive_attempt(path: Path) -> None:
    """Retain interrupted outputs outside solver mounts on explicit overwrite."""
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Unexpected link in task output")
    if not path.exists():
        return
    archive = path.parent.parent / ".previous"
    if not path.is_dir() or archive.is_symlink():
        raise ValueError("Unexpected output or archive path")
    archive.mkdir(mode=0o700, exist_ok=True)
    path.rename(archive / uuid4().hex)


def _disjoint(*roots: Path) -> None:
    for index, left in enumerate(roots):
        for right in roots[index + 1 :]:
            if left.is_relative_to(right) or right.is_relative_to(left):
                raise ValueError("Keep inputs, outputs, Airbyte /local and snapshots separate")


def _check_stopped(handle: Attempt) -> None:
    # Never remove containers on another worker's behalf. Detect orphaned
    # solvers after a hard kill even if they have no DB connection open.
    try:
        containers = subprocess.check_output(
            ["docker", "ps", "-q", "--filter", f"label=elt.duckdb.attempt={handle.id}"],
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            "Cannot verify stopped containers. Check the Docker endpoint before resuming."
        ) from exc
    if containers.strip():
        raise RuntimeError("A container still mounts this attempt. Stop it before resuming.")
    path = handle.work / DATABASE
    if path.exists() or path.is_symlink():
        with open_read_only(path) as db:
            db.execute("SELECT 1")


@dataclass(frozen=True)
class Mount:
    handle: Attempt
    image: str

    @property
    def docker_args(self) -> list[str]:
        return [
            "--label",
            f"elt.duckdb.attempt={self.handle.id}",
            "-v",
            f"{self.handle.work}:/duckdb",
        ]

    @property
    def container_name(self) -> str:
        return f"elt-duckdb-{self.handle.id}"


@dataclass(frozen=True)
class Runtime:
    root: Path
    local: Path
    run: str
    image: str
    agent: str
    resume: str | None
    tasks: tuple[str, ...] = ()
    settings: dict | None = field(default=None, repr=False)
    seeds: dict[str, str] | None = field(default=None, repr=False)

    def declare(self) -> None:
        """Record the full denominator after startup checks and before the first task."""
        if not self.settings or not self.seeds:
            raise ValueError("Dry runs cannot declare a DuckDB run")
        declare_run(self.root, self.run, self.settings, self.seeds)

    def verify_previous(self, inputs: Path, workspace: Path, result: Path) -> None:
        snapshot = read_snapshot(self.root, self.run, inputs.name)
        directory = task_directory(self.root, self.run, inputs.name) / snapshot.attempt
        if snapshot.inputs_sha256 != fingerprint(inputs) or self._identity(workspace) != json.loads(
            (directory / "workspace.json").read_bytes()
        ):
            raise ValueError("Prior result and retained DuckDB attempt differ. Use --overwrite.")
        if (
            result.is_symlink()
            or result.parent.is_symlink()
            or digest(result) != json.loads((directory / "terminal.json").read_bytes())["sha256"]
        ):
            raise ValueError("Prior solver result changed after finalization")

    def _identity(self, workspace: Path) -> dict:
        if workspace.is_symlink() or workspace.parent.is_symlink() or not workspace.is_dir():
            raise ValueError("Missing or linked DuckDB workspace")
        info = workspace.stat()
        return {
            "agent": self.agent,
            "image": self.image,
            "device": info.st_dev,
            "inode": info.st_ino,
        }

    @contextmanager
    def attempt(self, inputs: Path, workspace: Path, *, overwrite: bool):
        roster = read_run(self.root, self.run)
        if (
            not roster
            or roster["settings"] != self.settings
            or not self.seeds
            or inputs.name not in self.seeds
            or roster["tasks"].get(inputs.name) != self.seeds[inputs.name]
        ):
            raise ValueError("Declare the selected DuckDB run before starting a task")
        if not self.resume and not overwrite and workspace.exists():
            raise ValueError(
                "DuckDB output already exists. Choose --overwrite or --resume-attempt."
            )
        with warehouse_attempt(
            self.root,
            self.run,
            inputs.name,
            self.local,
            fingerprint(inputs),
            resume=self.resume,
            require_new=not overwrite and not self.resume,
        ) as handle:
            identity = handle.directory / "workspace.json"
            if self.resume:
                if self._identity(workspace) != json.loads(identity.read_bytes()):
                    raise ValueError("Cannot resume a different solver or workspace")
                _check_stopped(handle)
                check_seed_files(inputs, workspace)
            else:
                archive_attempt(workspace)
                workspace.mkdir(mode=0o700, parents=True, exist_ok=False)
                write_record(identity, self._identity(workspace))
                shutil.copytree(inputs, workspace, dirs_exist_ok=True)
                if fingerprint(workspace) != fingerprint(inputs):
                    raise ValueError("DuckDB input changed during workspace creation")

            if (workspace / "elt").is_symlink() or not (workspace / "elt").is_dir():
                raise ValueError("Missing or linked working directory")
            # Rebuild trusted settings on resume. Never follow a link left in
            # the solver workspace or store the per-attempt path in seed inputs.
            config = yaml.safe_load((inputs / "config.yaml").read_bytes())
            config["duckdb"]["config"]["destination_path"] = handle.destination_path
            with tempfile.NamedTemporaryFile(mode="w", dir=workspace, delete=False) as f:
                yaml.safe_dump(config, f, sort_keys=False)
            os.replace(f.name, workspace / "config.yaml")
            yield Mount(handle, self.image)


def require_task(destination: str, runtime: Runtime | None, task: str, run: str) -> None:
    """Fail before any cloud reset, cleanup or skip in programmatic runner calls."""
    if (destination == "duckdb") != (runtime is not None):
        raise ValueError("DuckDB tasks require their own runtime and output directory")
    if runtime is not None and (runtime.run != run or task not in runtime.tasks):
        raise ValueError("Unexpected DuckDB task or run")


def _selection(release: Path, args: argparse.Namespace) -> tuple[str, ...]:
    if args.limit < 0:
        raise ValueError("Use a positive task limit or 0 for all tasks")
    tasks = sorted(
        checked_name(p.name) for p in release.iterdir() if p.is_dir() and not p.name.startswith(".")
    )
    if args.only:
        wanted = {t.strip() for t in args.only.split(",")}
        missing = wanted.difference(tasks)
        if missing:
            raise ValueError("Unknown tasks in --only: " + ", ".join(sorted(missing)))
        tasks = [t for t in tasks if t in wanted]
    if args.limit:
        tasks = tasks[: args.limit]
    if getattr(args, "shard", None):
        k, n = args.shard
        tasks = tasks[k::n]
    if not tasks:
        raise ValueError("No tasks selected for this DuckDB run")
    return tuple(tasks)


def plan_for(
    args: argparse.Namespace, agent: str, experiment: str, inputs: Path, release: Path
) -> Runtime | None:
    """Check all selected assignments before touching credentials, models or work files."""
    if args.destination != "duckdb":
        options = (
            "run_id",
            "warehouse_root",
            "airbyte_local_root",
            "duckdb_image",
            "resume_attempt",
            "manifest_sha256",
            "reference_set",
            "content_sha256",
        )
        if any(getattr(args, key, None) is not None for key in options) or (
            agent != "swe" and args.dry_run
        ):
            raise ValueError("DuckDB options require --destination duckdb")
        return None

    if any(
        getattr(args, key, None) is not None
        for key in ("credential", "database", "source_database")
    ) or getattr(args, "skip_prepare", False):
        raise ValueError(
            "DuckDB needs a fresh file. Omit --credential, --database, --source_database and --skip-prepare."
        )
    if getattr(args, "variant", None) == "dataagent":
        raise ValueError("JoyAgent's DataAgent database tool cannot use an embedded DuckDB file.")
    tasks = _selection(release, args)
    if args.resume_attempt is not None and (
        len(tasks) != 1
        or not args.only
        or "," in args.only
        or args.overwrite
        or not re.fullmatch("[0-9a-f]{32}", args.resume_attempt)
    ):
        raise ValueError(
            "Resume a single --only TASK with a valid --resume-attempt ID and without --overwrite"
        )
    run = checked_name(args.run_id or experiment)
    policy = args.reference_set or "duckdb"
    for key in ("manifest_sha256", "content_sha256"):
        pin = getattr(args, key)
        if pin is not None and not re.fullmatch("[a-f0-9]{64}", pin):
            raise ValueError("Expected lowercase SHA-256 digests for DuckDB reference pins")
    if policy == "snowflake" and args.manifest_sha256 is not None:
        raise ValueError("Compatibility mode always uses the pinned Snowflake inventory")
    if policy == "duckdb" and not args.manifest_sha256 and not args.dry_run:
        raise ValueError("Supply the private --manifest-sha256 or select --reference-set snowflake")
    local = args.airbyte_local_root or os.environ.get("ELT_AIRBYTE_LOCAL_ROOT")
    if not local and not args.dry_run:
        raise ValueError("Supply --airbyte-local-root or ELT_AIRBYTE_LOCAL_ROOT")
    root = (args.warehouse_root or DEFAULT_ROOT).expanduser().resolve()
    args.output_dir = str(Path(args.output_dir).expanduser().resolve())
    paths = [root, Path(args.output_dir), inputs.resolve()]
    if local:
        local = Path(local).expanduser().resolve(strict=True)
        if not local.is_dir():
            raise ValueError("Expected the host directory mounted at /local")
        paths.append(local)
    if any(":" in str(path) for path in paths):
        raise ValueError("Docker bind paths may not contain a colon")
    _disjoint(*paths)
    preflight(inputs, release, list(tasks))
    explicit = getattr(args, "image", None) or getattr(args, "task_image", None)
    if explicit and args.duckdb_image and explicit != args.duckdb_image:
        raise ValueError("Use one image override for this DuckDB run")
    image = args.duckdb_image or explicit or IMAGES[agent]
    if (
        not explicit
        and not args.duckdb_image
        and getattr(args, "network_access", None) == "restricted"
    ):
        image = image.split(":", 1)[0] + ":restricted"
    if hasattr(args, "image"):
        args.image = image
    if hasattr(args, "task_image"):
        args.task_image = image
    plan = Runtime(root, local, run, image, agent, args.resume_attempt, tasks)
    if args.dry_run:
        for task in tasks:
            print(f"DRY RUN {agent} {task} duckdb {image} {policy}", flush=True)
        return plan

    import duckdb  # noqa: F401  Verify the host reader before inference.

    settings = {
        "agent": agent,
        "model": args.model,
        "image": image,
        "reference_set": policy,
        "manifest_sha256": args.manifest_sha256,
        "content_sha256": args.content_sha256,
        "limits": {
            k: getattr(args, k)
            for k in (
                "max_turns",
                "cost_limit",
                "task_timeout",
                "timeout_hours",
                "exec_timeout",
                "execution_timeout",
                "variant",
                "reasoning_effort",
                "temperature",
                "max_new_tokens",
                "max_output_chars",
                "network_access",
                "network_allow",
                "backend",
                "genie_image",
                "allow_overage",
                "mode",
                "max_tokens",
                "max_input_tokens",
                "max_observe",
                "responses_api",
                "price_in",
                "price_out",
            )
            if hasattr(args, k)
        },
    }
    if policy == "snowflake":
        inventory = Path(__file__).resolve().parents[2] / "evaluation" / SNOWFLAKE_MANIFEST
        settings["manifest_sha256"] = digest(inventory)
    # Overrides may contain endpoint credentials. Compare their digests, never their values.
    for key in ("completion_kwargs", "extra_params", "rename_params", "drop_params", "base_url"):
        value = getattr(args, key, None)
        if value is not None:
            settings[key + "_sha256"] = hashlib.sha256(
                json.dumps(value, sort_keys=True).encode()
            ).hexdigest()
    return replace(
        plan,
        settings=json.loads(json.dumps(settings)),
        seeds={task: fingerprint(inputs / task) for task in tasks},
    )


@contextmanager
def workspace(
    runtime: Runtime | None, inputs: Path, directory: Path, overwrite: bool, result: Path, terminal
):
    """Retain only terminal sessions, including attempts that exhausted their budget."""
    if runtime is None:
        yield None
        return
    with runtime.attempt(inputs, directory, overwrite=overwrite) as mount:
        if (
            not result.is_relative_to(directory)
            or result.parent.is_symlink()
            or result.is_symlink()
        ):
            raise ValueError("Unexpected solver output path")
        if result.exists():
            if not runtime.resume or not result.is_file():
                raise ValueError("Unexpected prior solver result")
            shutil.move(result, mount.handle.directory / ("earlier-" + uuid4().hex + ".json"))
        print(f"DuckDB run {runtime.run} task {inputs.name} attempt {mount.handle.id}", flush=True)
        yield mount
        _check_stopped(mount.handle)
        if result.is_symlink() or result.parent.is_symlink() or not result.is_file():
            raise RuntimeError("Missing or linked solver result")
        record = json.loads(result.read_bytes())
        if record.get("status") not in terminal or record.get("sandbox_clean", True) is not True:
            raise RuntimeError(
                "Incomplete or invalid solver session. The attempt remains ungraded."
            )
        write_record(
            mount.handle.directory / "terminal.json",
            {"sha256": digest(result), "status": record["status"]},
        )
