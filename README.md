# ELT-Bench++
The first comprehensive, end-to-end benchmark designed to evaluate AI agents in automating ELT pipelines.
![ELT](https://anonymous.4open.science/r/ELT-Bench-B51C/materials/elt.svg)

[![License](https://img.shields.io/badge/License-CC%20BY%20SA%204.0-orange.svg)](https://creativecommons.org/licenses/by-sa/4.0/deed.en)

## Reproducing the paper

[REPRODUCE.md](REPRODUCE.md) gives the commands and settings for the
experiments in the ELT-Bench++ paper: running each agent, evaluating a run,
computing the tables, the transformation-only study, the mutation operators
and the analysis programs.

## Environment Setup

### Install Docker and Conda 
- Ensure your machine has the [Docker environment](https://docs.docker.com/get-docker/) and the [Conda environment](https://docs.conda.io/projects/conda/en/stable/user-guide/install/index.html) installed.

### Install Airbyte 
- You can deploy Airbyte Open Source by following the [official documentation](https://docs.airbyte.com/using-airbyte/getting-started/oss-quickstart).  
*Note:* You may need to add `sudo` before `abctl` commands.

### Setup Airbyte 

- Navigate to [http://localhost:8000/](http://localhost:8000/) in your web browser. Set your username. To retrieve your password, execute:
  ```bash
  (sudo) abctl local credentials
  ```

For the default Snowflake setup, `setup/elt_setup.sh` now imports and publishes
`setup/elt_snowflake.yaml`, creates an **Elt Snowflake** Source, and writes
`setup/airbyte/airbyte_credential.json` before generating benchmark configs.
To run only the Airbyte steps from the repository root:

```bash
python setup/setup_airbyte.py
```

Install `setup/requirements.txt` in your active Python environment first. Airbyte
and the ELT API service must already be running. The helper uses credentials from
`airbyte_credential.json` or `AIRBYTE_USERNAME` / `AIRBYTE_PASSWORD`. When credentials
are missing, it reads the local abctl cluster using Docker (non-interactive sudo
is required for non-root users). It does not print passwords.

`AIRBYTE_URL` defaults to `http://localhost:8000`. Use `AIRBYTE_WORKSPACE_ID` to
select a workspace when there is more than one. Existing projects and Sources
are reused by name; a different published manifest causes setup to stop rather
than overwrite a release. The YAML CDK version must be supported by the installed
Airbyte runtime. The current Snowflake manifest uses CDK `4.3.0` for Airbyte 1.5.1.
Source creation does not run a connection test or start a sync.

Other destinations can use `--manifest setup/elt_databricks.yaml --name "Elt Databricks"`
or `--manifest setup/elt_redshift.yaml --name "Elt Redshift"`; confirm their CDK
versions are supported before publishing. For manual setup, import the manifest
in Builder, publish it, and fill `setup/airbyte/airbyte_credential.json` with the
username, password, workspace ID, and connector Definition ID (not Source ID).


### Install psql
- To insert data into PostgreSQL without installing the complete PostgreSQL database server, you can use the `psql` command-line tool. 
Please refer to the [installation instructions](https://www.timescale.com/blog/how-to-install-psql-on-mac-ubuntu-debian-windows) to install `psql` on your machine.
After successful installation, you can confirm the installation by running:

  ```bash
  psql --version
  ```

### Set up data destination

ELT-Bench ships three cloud configurations and supports a persistent DuckDB
destination. All four use the schema descriptions under `./elt-bench/schemas`.
DuckDB uses the Snowflake task definitions with its own generated destination,
load checks and scoring policy. Start with the [DuckDB operator guide](docs/DUCKDB.md)
for image setup, worker storage and reference preparation.

| Version | Benchmark folder | Config generator |
| --- | --- | --- |
| Snowflake | `./elt-bench/snowflake` | `python write_config.py --destination snowflake` |
| Databricks | `./elt-bench/databricks` | `python write_config.py --destination databricks` |
| Redshift | `./elt-bench/redshift` | `python write_config.py --destination redshift` |
| DuckDB | `./elt-bench/snowflake` | [Generate a scoped DuckDB workspace](docs/DUCKDB.md#3-prepare-the-agent-and-check-every-assignment) |

Set up whichever destination you plan to evaluate against.

#### Snowflake
- Refer to the example in `./setup/destination/setup.sql`. Copy all the contents into a Snowflake worksheet and execute "Run all" to create the necessary credentials.

- Fill in the required values in `./setup/destination/snowflake_credential.json` to ensure Airbyte can successfully connect to Snowflake.

#### Databricks
- Create a SQL warehouse in your Databricks workspace and note its **Server Hostname** and **HTTP Path**.

- Create a service principal with an OAuth secret and grant it access to that SQL warehouse, then note its **Client ID** and **Secret**. See `./documentation/databricks_authentication.md` for the authentication options supported by the Databricks SQL connector.

- Fill in the required values in `./setup/destination/databricks_credential.json` to ensure Airbyte can successfully connect to Databricks.

#### Redshift
- Create or select a Redshift provisioned cluster or Serverless workgroup and an S3 bucket that Airbyte can use for staging.

- Fill in the required values in `./setup/destination/redshift_credential.json`. The AWS access key must have read and write access to the staging bucket. Connector configuration details are available in `./documentation/destination_redshift.md`.

### Generate agent inputs
- Generate the per-database input bundles (config, schemas, data model, documentation) for your chosen destination:

  ```bash
  cd ./setup
  python write_config.py --destination snowflake    # -> ../inputs
  python write_config.py --destination databricks   # -> ../inputs_databricks
  python write_config.py --destination redshift     # -> ../inputs_redshift
  ```

  `write_config.py` copies schemas from the shared
  `./elt-bench/schemas/<database>` directory into every generated input bundle.

  The legacy `write_config_databricks.py` and `write_config_redshift.py` commands remain available as compatibility wrappers.

### Run ELT setup
- Execute the script to create Docker containers for various sources, download both source data and ground truth results for evaluation, and insert the data.
  ```bash
  cd ./setup
  bash elt_setup.sh
  ```

## Running agents
- Codex, Claude, OpenHands, and SWE-agent share one interface across
  Snowflake, Databricks, and Redshift:

  ```bash
  python agents/run.py codex --destination snowflake --only books
  ```

  Replace `codex` with `claude`, `openhands`, or `swe`, and select another
  warehouse with `--destination`. Paths are selected automatically. See
  [`agents/README.md`](agents/README.md) for setup and options.

## Evaluation

### Download the ground truth

The warehouse-specific ground-truth CSV files are publicly available in the
[ELT-Bench dataset on Hugging Face](https://huggingface.co/datasets/tttjjj/elt_bench).
Install the Hugging Face CLI and download the warehouse you want to evaluate
from the repository root:

```bash
pip install -U huggingface_hub

# Snowflake
hf download tttjjj/elt_bench --repo-type dataset \
  --include "gt_snowflake/**" --local-dir ./ground_truth

# Databricks
hf download tttjjj/elt_bench --repo-type dataset \
  --include "gt_databricks/**" --local-dir ./ground_truth

# Redshift
hf download tttjjj/elt_bench --repo-type dataset \
  --include "gt_redshift/**" --local-dir ./ground_truth
```

The downloads preserve the dataset directory structure, producing
`./ground_truth/gt_snowflake`, `./ground_truth/gt_databricks`, and
`./ground_truth/gt_redshift`. The dataset is public, so authentication is not
required.

- To evaluate the performance of an agent, use the following commands:

  ```bash
  cd evaluation
  pip install -r requirements.txt

  python eva.py --folder run_name --db-type snowflake \
    --gt-folder ../ground_truth/gt_snowflake

  python eva.py --folder run_name --db-type databricks \
    --database catalog_name --gt-folder ../ground_truth/gt_databricks

  python eva.py --folder run_name --db-type redshift \
    --gt-folder ../ground_truth/gt_redshift
  ```

  Credentials default to `./setup/destination/<db-type>_credential.json`; override this with `--credential` when needed. Use `--stage 1` or `--stage 2` to run a single stage and `--only db1,db2` to evaluate selected task schemas.

  Results are written to `./evaluation/agent_results/<run_name>`. Stage 2 requires a warehouse-specific ground-truth CSV directory containing `<schema>/<table>.csv`.

  The 100 database-specific evaluation SQL directories are organized under `./evaluation/sql`. Queries use the warehouse-neutral `schema.table` form (for example, `shipping.drivers`). Before execution, the connector maps it to Snowflake's `database.AIRBYTE_SCHEMA.table`, Databricks' `catalog.schema.table`, or Redshift's `schema.table` layout.
