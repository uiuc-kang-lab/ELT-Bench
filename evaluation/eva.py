"""Evaluate a populated warehouse. No agent, Airbyte or dbt jobs are started."""

import argparse
import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path

if __package__:
    from .db_connectors import get_connector
    from .evaluation_io import atomic_output, result_directory
else:
    from db_connectors import get_connector
    from evaluation_io import atomic_output, result_directory

EVALUATION_DIR = Path(__file__).resolve().parent
PROJECT_DIR = EVALUATION_DIR.parent
BACKENDS = ("snowflake", "databricks", "redshift", "duckdb")


def parse_args(argv=None, *, stage=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--folder", required=True, help="Result folder under evaluation/agent_results"
    )
    parser.add_argument("--db-type", "--db_type", choices=BACKENDS, default="snowflake")
    parser.add_argument(
        "--database", help="Cloud catalog. Defaults to the Redshift credential database or elt"
    )
    parser.add_argument(
        "--rule",
        choices=("typed", "rtol"),
        default="typed",
        help="Type-aware comparison or historical relative tolerance",
    )
    parser.add_argument("--credential", type=Path, help="Cloud credential JSON")
    parser.add_argument(
        "--table-json", "--table_json", type=Path, default=EVALUATION_DIR / "table.json"
    )
    parser.add_argument(
        "--gt-folder",
        "--gt_folder",
        type=Path,
        help="Reference directory. Relative paths are under evaluation/agent_results",
    )
    parser.add_argument("--only", default="", help="Comma-separated task names")
    parser.add_argument("--skip-missing-schema", "--skip_missing_schema", action="store_true")
    if stage:
        parser.set_defaults(stage=stage)
    else:
        parser.add_argument("--stage", choices=("all", "1", "2"), default="all")
    db = parser.add_argument_group("DuckDB")
    db.add_argument(
        "--warehouse-root", type=Path, help="Private snapshot root (default .state/duckdb)"
    )
    db.add_argument("--run-id", help="Runner experiment ID (defaults to --folder)")
    db.add_argument("--attempt-id", help="Select a specific retained attempt of one task")
    db.add_argument("--duckdb-file", type=Path, help="Inspect a standalone file with --only TASK")
    db.add_argument(
        "--reference-set",
        choices=("duckdb", "snowflake"),
        help="Frozen native references or explicit Snowflake compatibility",
    )
    db.add_argument("--manifest-sha256", help="Require this frozen native manifest digest")
    db.add_argument(
        "--content-reference",
        type=Path,
        help="DuckDB Stage 1 content manifest, kept outside worker mounts",
    )
    db.add_argument("--content-sha256", help="Expected SHA-256 of the content manifest")
    args = parser.parse_args(argv)
    args.use_run_policy = args.reference_set is None and args.gt_folder is None
    args.roster = None
    if args.db_type == "duckdb":
        if args.content_sha256 and not args.content_reference:
            parser.error("--content-sha256 requires --content-reference")
        if args.credential or args.skip_missing_schema:
            parser.error("DuckDB requires no cloud credentials and cannot skip missing attempts")
        if args.duckdb_file and (
            args.warehouse_root or args.run_id or args.attempt_id or not args.only
        ):
            parser.error("Use --duckdb-file with --only TASK and no storage selectors")
        if args.attempt_id and not args.only:
            parser.error("Select one task with --only for --attempt-id")
        if not args.reference_set:
            if args.gt_folder is None or args.gt_folder.name == "gt_duckdb":
                args.reference_set = "duckdb"
            elif args.gt_folder.name == "gt_snowflake":
                args.reference_set = "snowflake"
            else:
                args.reference_set = "external"
        if args.manifest_sha256 and args.reference_set != "duckdb":
            parser.error("Only a frozen native release can be pinned with --manifest-sha256")
    elif (
        args.warehouse_root
        or args.run_id
        or args.attempt_id
        or args.duckdb_file
        or args.reference_set
        or args.manifest_sha256
        or args.content_reference
        or args.content_sha256
    ):
        parser.error("Use --db-type duckdb with DuckDB storage options")
    return args


def select_tasks(args, counts):
    if args.only:
        tasks = {name.strip() for name in args.only.split(",")}
        unknown = tasks.difference(counts)
        if unknown:
            raise ValueError("Unknown task(s) in --only: " + ", ".join(sorted(unknown)))
    elif args.roster:
        tasks = set(args.roster["tasks"])
        if tasks.difference(counts):
            raise ValueError("The run includes tasks missing from the source count inventory")
    elif args.db_type == "duckdb":
        from common.duckdb_store import checked_name

        run_dir = args.warehouse_root / checked_name(args.run_id)
        tasks = {name for name in counts if (run_dir / name / "current.json").is_file()}
    else:
        tasks = set(counts)
    if not tasks:
        raise ValueError("No tasks selected. Check the run ID, warehouse root and task names.")
    if args.roster and tasks.difference(args.roster["tasks"]):
        raise ValueError("The selected task was not declared for this run")
    return sorted(tasks)


def check_run(args):
    """Read settings chosen by the host before the first model call."""
    from common.duckdb_store import read_run

    args.roster = read_run(args.warehouse_root, args.run_id)
    if not args.roster:
        return
    settings = args.roster["settings"]
    policy = settings["reference_set"]
    if policy not in ("duckdb", "snowflake"):
        raise ValueError("Unknown reference policy in DuckDB run")
    if args.use_run_policy:
        args.reference_set = policy
        args.gt_folder = (EVALUATION_DIR / "agent_results" / f"gt_{policy}").resolve()
    if policy != args.reference_set:
        raise ValueError("Reference policy differs from the declared DuckDB run")
    content_pin = settings.get("content_sha256")
    if content_pin:
        if not args.content_reference or args.content_sha256 not in (None, content_pin):
            raise ValueError("Provide the source content reference pinned for this run")
        args.content_sha256 = content_pin
    pin = settings.get("manifest_sha256")
    if pin:
        if args.manifest_sha256 and args.manifest_sha256 != pin:
            raise ValueError("Manifest digest differs from the declared DuckDB run")
        args.manifest_sha256 = pin


def file_digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def write_json(path, value):
    with atomic_output(path) as pending:
        pending.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def finish_report(args, directory, tasks, snapshots, results):
    """Keep the original denominator when Stage 1 gates a task out of Stage 2."""
    outcomes = {}
    for task in tasks:
        marts = results.get(task)
        if marts is None:
            transformation = "blocked"
        elif not marts or any(m.get("status") != "ok" for m in marts.values()):
            transformation = "error"
        elif all(m["match"] for m in marts.values()):
            transformation = "passed"
        else:
            transformation = "failed"
        outcomes[task] = {
            "attempt": snapshots[task]["attempt"],
            "load": "passed" if marts is not None else "failed",
            "transformation": transformation,
        }
    evidence = ["results.log", "stage1.json", "references.json", "stage2.json"]
    if args.content_reference:
        evidence.append("stage1_content.json")
    passed = sum(o["transformation"] == "passed" for o in outcomes.values())
    errors = sum(o["transformation"] == "error" for o in outcomes.values())
    write_json(
        directory / "report.json",
        {
            "version": 2,
            "load_check": "content" if args.content_reference else "counts_only",
            "content_sha256": args.content_sha256,
            "content_pinned_at_launch": bool(
                args.roster and args.roster["settings"].get("content_sha256")
            ),
            "models_total": sum(
                len(list((EVALUATION_DIR / "sql" / t).glob("*.sql"))) for t in tasks
            ),
            "models_passed": sum(
                m.get("status") == "ok" and m.get("match") is True
                for tables in results.values()
                for m in tables.values()
            ),
            "run": None if args.duckdb_file else args.run_id,
            "reference_set": args.reference_set,
            "rule": args.rule,
            "reference_pinned_at_launch": bool(
                args.roster and args.roster["settings"].get("manifest_sha256")
            ),
            "declared": len(args.roster["tasks"]) if args.roster else None,
            "selected": len(tasks),
            "load_passed": len(results),
            "transformation_passed": passed,
            "transformation_errors": errors,
            "tasks": outcomes,
            "evidence_sha256": {name: file_digest(directory / name) for name in evidence},
        },
    )
    print(
        f"DuckDB ({args.reference_set}) checked {len(tasks)} task(s). "
        f"{len(results)} passed loading, {passed} passed transformation, {errors} had errors."
    )


@contextmanager
def evaluation_lock(directory):
    import fcntl

    with (directory / ".grading.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("This result directory is being graded") from exc
        yield


def evaluate(args, directory, counts, tasks, connector):
    if __package__:
        from .eva_stage1 import evaluate_stage1
        from .eva_stage2 import evaluate_stage2
    else:
        from eva_stage1 import evaluate_stage1
        from eva_stage2 import evaluate_stage2

    log = directory / "results.log"
    receipt = directory / "stage1.json"
    run_load = args.stage in ("all", "1")
    content_file = directory / "stage1_content.json"
    content_check = None
    if args.content_reference:
        if __package__:
            from .eva_stage1_duckdb import load
        else:
            from eva_stage1_duckdb import load
        reference = load(args.content_reference, args.content_sha256, tasks, counts)
        checked = {t: {"match": False, "status": "blocked_by_counts"} for t in tasks}

        def content_check(task):
            checked[task] = connector.check_content(task, reference["tasks"][task])
            return checked[task]["match"]

    if run_load:
        receipt.unlink(missing_ok=True)
        evaluate_stage1(
            args.folder,
            args.database,
            connector,
            counts,
            tasks,
            skip_missing_schema=args.skip_missing_schema,
            content_check=content_check,
        )
        if args.content_reference:
            write_json(
                content_file,
                {
                    "rule": reference["rule"],
                    "origin": reference["origin"],
                    "version": reference["version"],
                    "reference_sha256": args.content_sha256,
                    "tasks": checked,
                },
            )
    if not log.is_file():
        raise FileNotFoundError(f"Stage 1 results do not exist: {log}")
    if args.db_type == "duckdb":
        binding = {
            "backend": "duckdb",
            "run": args.run_id if not args.duckdb_file else None,
            "snapshots": connector.identity(),
            "declared_run": args.roster,
            "reference_set": args.reference_set,
            "manifest_pin": args.manifest_sha256,
            "raw_counts": {t: counts[t] for t in tasks},
            "content_pin": args.content_sha256,
            "content_check_sha256": file_digest(EVALUATION_DIR / "eva_stage1_duckdb.py")
            if args.content_reference
            else None,
            "content_report_sha256": file_digest(content_file) if args.content_reference else None,
            "log_sha256": file_digest(log),
            "stage1_sha256": file_digest(EVALUATION_DIR / "eva_stage1.py"),
            "connector_sha256": file_digest(EVALUATION_DIR / "duckdb_connector.py"),
        }
        if run_load:
            connector.verify_unchanged()
            write_json(receipt, binding)
        elif not receipt.is_file() or json.loads(receipt.read_bytes()) != binding:
            raise ValueError(
                "Stage 1 is stale or belongs to a different DuckDB attempt. Run both stages."
            )
    elif not run_load and receipt.is_file():
        raise ValueError("Cannot reuse a DuckDB Stage 1 log with a cloud warehouse")
    if args.stage == "1":
        return

    if not args.gt_folder.is_dir():
        raise FileNotFoundError(f"Ground-truth CSV directory does not exist: {args.gt_folder}")
    if args.db_type == "duckdb":
        if __package__:
            from .freeze_duckdb import verify
        else:
            from freeze_duckdb import verify
        release = verify(args.gt_folder, tasks, EVALUATION_DIR, counts, args.reference_set)
        if args.manifest_sha256 and release.get("manifest_sha256") != args.manifest_sha256:
            raise ValueError("Reference manifest differs from the requested SHA-256")
        write_json(
            directory / "references.json",
            {
                "source": args.gt_folder.name,
                "policy": args.reference_set,
                "rule": args.rule,
                **release,
                "stage1_sha256": file_digest(receipt),
                "stage2_sha256": file_digest(EVALUATION_DIR / "eva_stage2.py"),
                "evaluator_sha256": file_digest(EVALUATION_DIR / "eva.py"),
            },
        )
    results = evaluate_stage2(
        args.folder,
        connector,
        database=args.database,
        gt_folder=args.gt_folder,
        rule=args.rule,
        only=set(tasks),
    )
    if args.db_type == "duckdb":
        try:
            connector.verify_unchanged()
            if verify(args.gt_folder, tasks, EVALUATION_DIR, counts, args.reference_set) != release:
                raise ValueError("Reference set changed during grading")
        except BaseException:
            (directory / "stage2.json").unlink(missing_ok=True)
            raise
        finish_report(args, directory, tasks, connector.identity(), results)
    return results


def main(argv=None, *, stage=None):
    args = parse_args(argv, stage=stage)
    args.table_json = args.table_json.expanduser().absolute()
    if args.content_reference:
        args.content_reference = args.content_reference.expanduser().absolute()
    if args.credential:
        args.credential = args.credential.expanduser().absolute()
    if args.duckdb_file:
        args.duckdb_file = args.duckdb_file.expanduser().absolute()
    if args.db_type == "duckdb":
        import sys

        sys.path.insert(0, str(PROJECT_DIR / "agents"))
        from common.duckdb_store import DEFAULT_ROOT

        args.run_id = args.run_id or args.folder
        args.warehouse_root = (args.warehouse_root or DEFAULT_ROOT).expanduser().resolve()

    reference = args.reference_set or args.db_type
    args.gt_folder = (
        EVALUATION_DIR / "agent_results" / (args.gt_folder or f"gt_{reference}")
    ).resolve()
    previous = Path.cwd()
    try:
        os.chdir(EVALUATION_DIR)
        directory = result_directory(args.folder)
        if (
            directory == args.gt_folder
            or directory in args.gt_folder.parents
            or args.gt_folder in directory.parents
        ):
            raise ValueError("Keep results separate from ground truth")
        with evaluation_lock(directory):
            # Invalidate prior scores even when opening the new snapshot fails.
            for name in ("report.json", "stage2.json", "references.json"):
                (directory / name).unlink(missing_ok=True)
            if args.stage != "2":
                for name in ("stage1.json", "stage1_content.json", "results.log"):
                    (directory / name).unlink(missing_ok=True)
            counts = json.loads(args.table_json.read_bytes())
            if args.db_type == "duckdb" and not args.duckdb_file:
                check_run(args)
                if (
                    directory == args.gt_folder
                    or directory in args.gt_folder.parents
                    or args.gt_folder in directory.parents
                ):
                    raise ValueError("Keep results separate from ground truth")
            tasks = select_tasks(args, counts)
            if args.db_type == "duckdb":
                config = {
                    "root": args.warehouse_root,
                    "run": args.run_id,
                    "tasks": tasks,
                    "attempt": args.attempt_id,
                    "file": args.duckdb_file,
                }
            else:
                default = PROJECT_DIR / "setup/destination" / f"{args.db_type}_credential.json"
                config = json.loads((args.credential or default).read_bytes())
                if args.db_type == "redshift":
                    if args.database:
                        config["database"] = args.database
                    args.database = config.get("database")
                elif args.database is None:
                    args.database = "elt"
            connector = get_connector(args.db_type, config)
            try:
                return evaluate(args, directory, counts, tasks, connector)
            finally:
                connector.close()
    finally:
        os.chdir(previous)


if __name__ == "__main__":
    main()
