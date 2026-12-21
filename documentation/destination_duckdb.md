# DuckDB destination

Use the Terraform resource `airbyte_destination_custom` in the assigned
Airbyte workspace. The installed provider expects these fields.

| Field | Type | Value |
| --- | --- | --- |
| `name` | String | A name for this destination |
| `workspace_id` | String | `Airbyte.config.workspace_id` |
| `definition_id` | String | `duckdb.config.definition_id` |
| `configuration` | JSON string | Encode `destination_path` and `schema` from `duckdb.config` with `jsonencode` |

Use the destination namespace for the connections. Airbyte uses the assigned
path under `/local/`. The same file is mounted at `/duckdb/warehouse.duckdb`
for Python and dbt inside your workspace. Close readers and wait for the
current sync to finish before another write.
