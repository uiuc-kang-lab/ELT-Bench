"""Stage-1 (extract & load) evaluator.

Checks, for every task schema, that the expected raw source tables exist in
the target warehouse with the expected row counts (from table.json), and
writes Success/Error lines to agent_results/<folder>/results.log — the file
stage 2 uses to decide which schemas to evaluate.

All warehouse access goes through db_connectors.get_connector, so the same
logic runs against Snowflake, Databricks, Redshift and DuckDB.

Usage:
    python eva_stage1.py --folder claude_v5_databricks \
        --db_type databricks --database elt_claude_v5 \
        --credential ./databricks_credential.json \
        [--table_json ./table.json] [--only db1,db2] [--skip_missing_schema]
"""

if __package__:
    from .evaluation_io import atomic_output, result_directory
else:
    from evaluation_io import atomic_output, result_directory


def write_message(message, log_file):
    with open(log_file, "a") as f:
        f.write(message + "\n")


def evaluate_stage1(
    folder,
    database,
    connector,
    table_list,
    schemas,
    skip_missing_schema=False,
    *,
    content_check=None,
):
    directory = result_directory(folder)
    log = directory / "results.log"
    log.unlink(missing_ok=True)
    (directory / "stage2.json").unlink(missing_ok=True)
    (directory / "report.json").unlink(missing_ok=True)
    with atomic_output(log) as pending:
        _check_sources(
            pending, database, connector, table_list, schemas, skip_missing_schema, content_check
        )


def _check_sources(
    log_file, database, connector, table_list, schemas, skip_missing_schema, content_check
):
    for schema in schemas:
        tables = table_list[schema]
        if connector.verify_schema(database, schema):
            available = {connector._norm(t) for t in connector.list_tables(database, schema)}
        elif skip_missing_schema:
            write_message(f"Skipped: {schema} schema not found in {database}", log_file)
            print(f"{schema} (skipped: schema not found)")
            continue
        else:
            available = set()
        success, missing, wrong = [], [], []
        for table, expected in tables.items():
            if connector._norm(table) not in available:
                missing.append(table)
                continue
            size = connector.table_size(database, schema, table)
            if size == expected:
                success.append(table)
            else:
                wrong.append(table)
                write_message(
                    f"{schema}.{table} has {size} rows, expected {expected} rows", log_file
                )
        if missing or wrong:
            write_message(
                f"Error: {schema} Successful table: {success}  Not_found_table: {missing}, "
                f"Incorrect_size_tables: {wrong}",
                log_file,
            )
        elif content_check is not None and not content_check(schema):
            write_message(f"Error: {schema} source content mismatch", log_file)
        else:
            write_message(
                f"Success: {schema} schema and tables verified. Success tables: {success}", log_file
            )
        print(schema)


if __name__ == "__main__":
    if __package__:
        from .eva import main
    else:
        from eva import main
    main(stage="1")
