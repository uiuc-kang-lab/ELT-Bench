# DuckDB workspace

Read `/workspace/data_model.yaml` for the output requirements and
`/workspace/schemas/` for the source fields. Use the settings in
`/workspace/config.yaml`. Keep credentials and Terraform state private.
Example values in the connector documentation are illustrative.

## Load the assigned streams

Work under `/workspace/elt`. The supplied `main.tf` pins the provider.
Configure it in a separate Terraform file. See [provider settings](airbyte_Provider.md),
[the DuckDB destination](destination_duckdb.md), [connections](connection.md)
and the references for the assigned sources. Use each stream's name and
sync mode from the configuration.

Apply Terraform and [trigger each sync](trigger_job.md). DuckDB allows a
single writing process. Close readers before a sync and wait for it to
succeed before starting the next one. Check the connection you just
triggered with `python /workspace/check_job_status.py --connection-id ID`.
Once all syncs have started, check them together with
`python /workspace/check_job_status.py --timeout 90`. Exit 0 confirms
success, 1 indicates an error and 2 means some results are pending.
Check pending jobs again before retrying or running dbt.

## Transform the data

Airbyte writes JSON records to the `_airbyte_data` column of
`main._airbyte_raw_<stream>`. The supplied `/workspace/profiles.yml`
uses the same database under `/duckdb/warehouse.duckdb`. Configure the
dbt project for the `elt_environment` profile and the `elt_models`
output schema. From the project directory run
`dbt run --profiles-dir /workspace` and verify the requested tables.
Leave the completed database and working files in place.
