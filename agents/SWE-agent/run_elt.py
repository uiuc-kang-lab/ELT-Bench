"""Run SWE-agent against any ELT-Bench destination."""

from __future__ import annotations

import argparse
from contextlib import chdir
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml


SWE_ROOT = Path(__file__).resolve().parent
AGENTS_DIR = SWE_ROOT.parent
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

from common import duckdb_runtime  # noqa: E402
from common.duckdb_store import write_record  # noqa: E402
from common import (  # noqa: E402
    adapt_prompt,
    default_database,
    destination_choices,
    prepare_destination,
    resolve_benchmark_path,
    resolve_inputs_path,
)


def _adapt_strings(value: Any, destination: str) -> Any:
    if isinstance(value, str):
        return adapt_prompt(value, destination)
    if isinstance(value, list):
        return [_adapt_strings(item, destination) for item in value]
    if isinstance(value, dict):
        return {key: _adapt_strings(item, destination) for key, item in value.items()}
    return value


def write_destination_config(destination: str, output_path: Path) -> None:
    with (SWE_ROOT / "config/elt_fc.yaml").open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    config = _adapt_strings(config, destination)
    with output_path.open("w", encoding="utf-8") as handle:
        yaml.safe_dump(config, handle, sort_keys=False)


def copy_task_input(source: Path, destination: Path) -> None:
    shutil.copytree(
        source,
        destination,
        ignore=shutil.ignore_patterns("*_credential.json"),
    )


def set_task_namespace(config_path: Path, destination: str, task: str, database: str) -> None:
    """Place the task in schema `task` of the shared `database`, as the other runners do."""
    with config_path.open(encoding="utf-8") as f:
        config = yaml.safe_load(f)
    dest_config = config[destination]["config"]
    dest_config["database"] = database
    dest_config["schema"] = task
    with config_path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(config, f, sort_keys=False)


# Keep completed tool or budget exits eligible for grading. Infrastructure
# failures (including autosubmitted API errors) leave an interrupted attempt.
TERMINAL = frozenset({"submitted", "exit_cost", "exit_context", "exit_format", "exit_command"})


def duckdb_config(args, mount: duckdb_runtime.Mount, workspace: Path) -> dict:
    config = _adapt_strings(
        yaml.safe_load((SWE_ROOT / "config/elt_fc.yaml").read_bytes()), "duckdb"
    )
    config["agent"]["model"] = {
        "name": args.model,
        "per_instance_cost_limit": args.cost_limit,
    }
    if args.completion_kwargs:
        config["agent"]["model"]["completion_kwargs"] = json.loads(args.completion_kwargs)
    if args.execution_timeout:
        config["agent"]["tools"]["execution_timeout"] = args.execution_timeout
    config["env"] = {
        "repo": {"type": "preexisting", "repo_name": "workspace"},
        "deployment": {
            "type": "docker",
            "image": mount.image,
            "docker_args": [
                "--network=elt-docker_elt_network",
                "-v", f"{workspace}:/workspace:ro",
                "-v", f"{workspace}/elt:/workspace/elt",
                *mount.docker_args,
            ],
        },
    }
    config["problem_statement"] = {"type": "empty", "id": workspace.name}
    config["output_dir"] = str(mount.handle.directory / "swe-results")
    return config


def run_duckdb_session(config: dict) -> str:
    from sweagent.run.hooks.abstract import RunHook
    from sweagent.run.run_single import RunSingle, RunSingleConfig

    class ExitStatus(RunHook):
        status = None

        def on_instance_completed(self, *, result):
            self.status = result.info.get("exit_status")

    with chdir(SWE_ROOT):
        run = RunSingle.from_config(RunSingleConfig.model_validate(config))
        hook = ExitStatus()
        run.add_hook(hook)
        try:
            run.run()
        finally:
            run.env.close()
    status = hook.status or "interrupted"
    if status.startswith("submitted (") and status.endswith(")"):
        status = status[len("submitted ("):-1]
    return status


def run_duckdb(args, warehouse, inputs: Path) -> int:
    if args.dry_run:
        return 0
    if args.execution_timeout and args.execution_timeout > 300:
        # Same process-local aiohttp override as sweagent_long_commands.py.
        import aiohttp.client

        aiohttp.client.DEFAULT_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=30)
    warehouse.declare()
    root = Path(args.output_dir).expanduser().resolve() / warehouse.run
    for task in warehouse.tasks:
        folder = root / task
        result = folder / "swe/result.json"
        if result.exists() and not args.overwrite and not warehouse.resume:
            warehouse.verify_previous(inputs / task, folder, result)
            print(f"SKIP {task} (verified result)")
            continue
        with duckdb_runtime.workspace(
            warehouse, inputs / task, folder, args.overwrite, result, TERMINAL
        ) as mount:
            status = run_duckdb_session(duckdb_config(args, mount, folder))
            result.parent.mkdir(mode=0o700, exist_ok=True)
            write_record(result, {"task": task, "status": status, "finished": status in TERMINAL})
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    duckdb_runtime.add_warehouse_args(parser, has_dry_run=True)
    parser.add_argument("--destination", choices=destination_choices(), default="snowflake")
    parser.add_argument("--model", default="claude-3-5-sonnet-20241022")
    parser.add_argument("--suffix", default="eltbench")
    parser.add_argument("--cost-limit", type=float, default=6.0)
    parser.add_argument("--test_path", "-t")
    parser.add_argument("--elt_bench")
    parser.add_argument("--output_dir", default=str(AGENTS_DIR / "output"))
    parser.add_argument("--credential", help="Host-side credential JSON override.")
    parser.add_argument(
        "--database",
        help="Database/catalog holding one schema per task (default: 'elt' for "
        "snowflake; one database (redshift) or catalog (databricks) per run, named "
        "after the experiment).",
    )
    parser.add_argument(
        "--completion-kwargs",
        help="JSON passed to litellm.completion via --agent.model.completion_kwargs, e.g. "
        '\'{"_skip_responses_api_bridge": true}\' for GPT-5.4 (newer litellm bridges it to the '
        "Responses API and drops tool calls that come with text).",
    )
    parser.add_argument(
        "--execution-timeout",
        type=int,
        help="Per-command timeout in seconds (SWE-agent default 30). Values above 300 run "
        "sweagent through sweagent_long_commands.py, which lifts aiohttp's 300 s client limit.",
    )
    parser.add_argument("--only", default="", help="Comma-separated task names.")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument(
        "--skip-prepare",
        action="store_true",
        help="Do not reset the destination namespace before a task.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print commands without preparing a warehouse or launching SWE-agent.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    inputs_root = resolve_inputs_path(args.destination, args.test_path)
    benchmark_root = resolve_benchmark_path(args.destination, args.elt_bench)
    if not inputs_root.is_dir():
        raise SystemExit(f"inputs dir not found: {inputs_root}")
    if not benchmark_root.is_dir():
        raise SystemExit(f"elt-bench dir not found: {benchmark_root}")

    experiment = f"swe-{args.model.split('/')[-1]}-{args.suffix}-{args.destination}"
    warehouse = duckdb_runtime.plan_for(args, "swe", experiment, inputs_root, benchmark_root)
    if warehouse:
        return run_duckdb(args, warehouse, inputs_root)

    tasks = sorted(path.name for path in benchmark_root.iterdir() if path.is_dir())
    if args.only:
        selected = {name.strip() for name in args.only.split(",") if name.strip()}
        tasks = [name for name in tasks if name in selected]
    if args.limit > 0:
        tasks = tasks[: args.limit]

    # Same layout as the other runners: one schema per task inside a database
    # (Redshift) / catalog (Databricks) per run, or the shared Snowflake "elt".
    database = args.database or default_database(args.destination, experiment)
    print(f"Destination namespace: database {database}, one schema per task")
    output_root = Path(args.output_dir).expanduser().resolve() / experiment
    failures = 0

    with tempfile.TemporaryDirectory(prefix="elt-bench-swe-config-") as config_tmp:
        config_path = Path(config_tmp) / f"elt_fc_{args.destination}.yaml"
        write_destination_config(args.destination, config_path)

        for task in tasks:
            task_input = inputs_root / task
            task_output = output_root / task
            if task_output.exists() and not args.overwrite:
                print(f"SKIP {task}: output exists")
                continue

            with tempfile.TemporaryDirectory(prefix=f"elt-bench-{task}-") as workspace_tmp:
                workspace = Path(workspace_tmp) / "workspace"
                copy_task_input(task_input, workspace)
                if database:
                    set_task_namespace(workspace / "config.yaml", args.destination, task, database)
                launcher = ["sweagent"]
                if args.execution_timeout and args.execution_timeout > 300:
                    launcher = [sys.executable, str(SWE_ROOT / "sweagent_long_commands.py")]
                command = [
                    *launcher,
                    "run",
                    f"--env.repo.path={workspace}",
                    "--config",
                    str(config_path),
                    f"--problem_statement.id={task}",
                    "--agent.model.per_instance_cost_limit",
                    str(args.cost_limit),
                    "--agent.model.name",
                    args.model,
                ]
                if args.completion_kwargs:
                    command += ["--agent.model.completion_kwargs", args.completion_kwargs]
                if args.execution_timeout:
                    command += ["--agent.tools.execution_timeout", str(args.execution_timeout)]
                print(f"RUN {task}: {' '.join(command)}", flush=True)
                if args.dry_run:
                    continue

                if not args.skip_prepare:
                    try:
                        credential = args.credential
                        if credential is None:
                            generated = task_input / f"{args.destination}_credential.json"
                            credential = str(generated) if generated.is_file() else None
                        # The workspace copy carries the (possibly rewritten) namespace.
                        namespace = prepare_destination(
                            args.destination, workspace, credential
                        )
                        print(f"Prepared {namespace}")
                    except Exception as exc:
                        failures += 1
                        print(f"FAIL {task}: destination preparation failed: {exc}")
                        continue

                result = subprocess.run(command, cwd=SWE_ROOT, check=False)
                if task_output.exists():
                    shutil.rmtree(task_output)
                task_output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(workspace, task_output)
                if result.returncode:
                    failures += 1
                    print(f"FAIL {task}: sweagent exited with {result.returncode}")

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
