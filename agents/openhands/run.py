"""OpenHands Agent runner for ELT-Bench.

Uses the OpenHands Agent SDK (`openhands-sdk`) to drive an OpenHands agent
against each ELT task in `../../elt-bench/`. For every database it:

  1. Copies the destination-specific task inputs into the per-run output
     directory, points the task at its own schema (`--database` holds one
     schema per task), and resets that namespace on the host (the agent
     never sees the separate credential file).
  2. Mounts that directory as `/workspace` in a fresh `elt-swe-openhands`
     container on the `elt-docker_elt_network`.
  3. Inside that container (running as the host user), starts
     `openhands-agent-server` on port 8000, published on a free 127.0.0.1
     port. All agent tool calls (file_editor / terminal / grep / glob)
     execute INSIDE the container, sandboxed by the bind-mount: they cannot
     see anything on the host other than `/workspace`, which is read-only
     except for `/workspace/elt`.
  4. The host process drives the LLM and Conversation, talks to the
     in-container agent-server via `RemoteWorkspace`, and writes
     `openhands/result.json` with the trajectory, turn count, cost, and
     final status.

Usage:
    export LLM_API_KEY=...                 # or ANTHROPIC_API_KEY / OPENAI_API_KEY
    python run.py --destination snowflake --database openhands_test --model anthropic/claude-opus-4-7
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import yaml
from openhands.sdk import (
    LLM,
    Agent,
    Conversation,
    Message,
    TextContent,
)
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    Event,
    MessageEvent,
    ObservationEvent,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.tool import Tool
from openhands.sdk.workspace.remote.base import RemoteWorkspace

# Even though tool *execution* happens inside the container, the host still
# needs the Action/Observation classes registered with pydantic so the
# RemoteConversation websocket loop can deserialize events the server emits
# (FileEditorAction, TerminalObservation, etc.). Importing these modules
# triggers their registration via DiscriminatedUnionMixin.
import openhands.tools.file_editor  # noqa: F401
import openhands.tools.terminal  # noqa: F401
import openhands.tools.grep  # noqa: F401
import openhands.tools.glob  # noqa: F401

from openhands.sdk.context.condenser import LLMSummarizingCondenser

AGENT_DIR = Path(__file__).resolve().parent
AGENTS_DIR = AGENT_DIR.parent
if str(AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENTS_DIR))

from common import duckdb_runtime  # noqa: E402
from common import (  # noqa: E402
    TRANSFORM_TASK_INSTRUCTION,
    adapt_prompt,
    copy_transform_inputs,
    default_database,
    destination_choices,
    get_destination,
    prepare_destination,
    resolve_benchmark_path,
    resolve_inputs_path,
)


from common.network_guard import (  # noqa: E402
    ContainerNetworkGuard, NETWORK_INSTRUCTION, add_network_arguments,
    policy_identity, require_matching_network_policy, check_offline_dependencies,
)
from common.network_policy import build_network_policy, selected_model_api_base  # noqa: E402


# ---------- logging ----------

logger = logging.getLogger("openhands_agent")
logger.setLevel(logging.DEBUG)
# The SDK installs its own handler on the root logger; don't print twice.
logger.propagate = False

LOG_DIR = AGENT_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
_ts = datetime.datetime.now().strftime("%Y%m%d@%H%M%S")
_fmt = logging.Formatter(
    "[%(asctime)s %(levelname)s %(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
_file = logging.FileHandler(LOG_DIR / f"run-{_ts}-{os.getpid()}.log", encoding="utf-8")
_file.setFormatter(_fmt)
_file.setLevel(logging.DEBUG)
_std = logging.StreamHandler(sys.stdout)
_std.setFormatter(_fmt)
_std.setLevel(logging.INFO)
logger.addHandler(_file)
logger.addHandler(_std)


# ---------- constants ----------

IMAGE_NAME = "elt-swe-openhands"
NETWORK_NAME = "elt-docker_elt_network"
CONTAINER_WORKDIR = "/workspace"
CONTAINER_HOME = "/tmp/home"
AGENT_SERVER_READY_TIMEOUT_SEC = 120  # cold start ~10s; padded for slower hosts
# Wall-clock cap for one task's conversation. The SDK's default (3600 s)
# cuts off long but healthy runs (Redshift syncs + dbt can exceed an hour);
# --max_turns is the intended limit.
CONVERSATION_TIMEOUT_SEC = 6 * 3600

SYSTEM_PROMPT_TEMPLATE = """You are a data engineer skilled in databases, SQL, and building ELT pipelines.

You are running inside Docker container `{container}` ({image} image on the
{network} network). Your working directory is `{container_workdir}`. All your
tools (file_editor / terminal / grep / glob) operate inside this container —
paths are relative to {container_workdir}, and only files under
{container_workdir} are visible. You may only modify files under
{container_workdir}/elt.

Your goal is to build an ELT pipeline by extracting data from multiple sources, such as custom APIs, PostgreSQL, MongoDB, flat files, and the cloud service S3.
The extracted data will be loaded into a target system, Snowflake, followed by writing transformation queries to construct final tables for downstream use.
This task is divided into two stages:
1. Data Extraction and Loading – Using Airbyte's Terraform provider.
2. Data Transformation – Using the DBT Project workflow for Snowflake.


First, you should _always_ include a general thought about what you're going to do next.
Then issue the corresponding tool call. Wait for the tool result before continuing with more discussion and commands.
"""

# --source_database runs: the source tables are already loaded and only the
# transformation stage is asked for (task text in common/transform_only.py).
TRANSFORM_SYSTEM_PROMPT_TEMPLATE = """You are a data engineer skilled in databases, SQL, and building ELT pipelines.

You are running inside Docker container `{container}` ({image} image on the
{network} network). Your working directory is `{container_workdir}`. All your
tools (file_editor / terminal / grep / glob) operate inside this container —
paths are relative to {container_workdir}, and only files under
{container_workdir} are visible. You may only modify files under
{container_workdir}/elt.

Your goal is to complete the data transformation stage of an ELT pipeline. The data has already been extracted from multiple sources, such as custom APIs, PostgreSQL, MongoDB, flat files, and the cloud service S3, and loaded into a target system, Snowflake.
You need to write transformation queries to construct final tables for downstream use, using the DBT Project workflow for Snowflake.


First, you should _always_ include a general thought about what you're going to do next.
Then issue the corresponding tool call. Wait for the tool result before continuing with more discussion and commands.
"""

TASK_INSTRUCTION = """We're currently building the ELT pipeline using Airbyte Terraform and DBT. Here's the detailed instruction:

INSTRUCTIONS:
 # Stage 1: Data Extraction and Loading Hints#
1. Initialize the Airbyte Provider: Use /workspace/config.yaml to configure the username, password, and server URL in /workspace/elt/main.tf. You can refer to /workspace/documentation/airbyte_Provider.md, then run `terraform init`.
• Important: You must not modify any provided code in /workspace/elt/main.tf.
2. Configure Sources and Destinations: Use /workspace/config.yaml to set up the listed sources and destinations in in Terraform file located in /workspace/elt. The values in config.yaml represent the actual configurations required for the project.
3. Refer to Documentation for Configuration Guidance: You must consult the Airbyte documentation located in /workspace/documentation to understand how to configure sources and destinations.
• Important: The values in the documentation are for reference only. DO NOT use them directly. And you must not fill the fields with random values or placeholders. Instead, fill in the fields based on the field names in /workspace/documentation and the realistic values specified in /workspace/config.yaml. The field names in /workspace/documentation and /workspace/config.yaml may not match exactly. In such cases, you need to infer values for certain fields. If you forget the realistic values for configuring sources and destinations in Terraform file located in /workspace/elt, you must go back and read /workspace/config.yaml to retrieve them.
4. Establish Connections: After creating sources and destinations, establish connections between them by following /workspace/documentation/connection.md. For each connection, include the name and sync_mode fields in configuration.streams to streamline only the tables defined in /workspace/config.yaml.
5. Apply the Configuration: Once all necessary configurations are written, run `terraform apply` to create the resources.
6. Retrieve Connection IDs: After successfully creating sources, destinations and connections, obtain the connection IDs for all newly created connections from the terraform.tfstate file, as these will be needed to trigger the jobs.
7. Trigger Sync Jobs: For each connection ID, trigger the job using the Airbyte API (refer to /workspace/documentation/trigger_job.md and use /workspace/config.yaml to retrieve the required values).
8. Monitor Job Status: After all jobs have been triggered, check the status of all jobs by running `python /workspace/check_job_status.py --server <server> --username <username> --password <password>` (replace <server>, <username>, and <password> with the actual values). Keep checking until all jobs have completed. Proceed to the next stage only if all data extraction and loading jobs are successful. If any job fails, fix it and retry before moving on.
9. Error Handling: If an error occurs, DO NOT modify any provided files. Instead, verify the configuration against the provided documentation and review previous steps to identify and resolve the issue. If the issue persists after multiple retries, terminate the task.

#  Stage 2: Data Transformation Hints#
1. Initialize the DBT Project: Set up a new DBT project by configuring it with /workspace/config.yaml, and remove the example directory under the models directory.
2. Understand the Data Model: Review data_model.yaml in /workspace to understand the required data models and their column descriptions. Then, write SQL queries to generate these defined data models, referring to the files in the /workspace/schemas directory to understand the schemas of source tables.
• Important: Write a separate query for each data model, and if using any DBT project variables, ensure they have already been declared.
3. Validate Table Locations: Ensure all SQL queries reference the correct database and schema names for source tables. If you encounter a "table not found" error, refer to /workspace/config.yaml to obtain the correct configuration. If the table does not exist, the issue is likely due to a failure in data extraction and loading in Stage 1, and you should return to Stage 1 to resolve it.
4. Run the DBT Project: Execute `dbt run` to apply transformations and generate the final data models in Snowflake, fixing any errors reported by DBT.
5. Terminate the Task: Terminate the task if all transformations align with data_model.yaml and the final tables in Snowflake are accurate and verified. Alternatively, terminate if you are unable to resolve the issues after multiple retries.

When done (or giving up), print a single final line:
    RESULT: SUCCESS   — pipeline built and final tables populated
    RESULT: FAIL: <short reason>
"""

# LiteLLM (inside the container) reads the provider key from the provider's
# variable: the first name below is what the container gets; the host may set
# any of them. LLM_API_KEY on the host overrides the lookup.
PROVIDER_KEY_ENV: dict[str, tuple[str, ...]] = {
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    # e.g. together_ai/zai-org/GLM-5.3
    "together_ai": (
        "TOGETHER_API_KEY", "TOGETHER_AI_API_KEY", "TOGETHERAI_API_KEY", "TOGETHER_AI_TOKEN",
    ),
}


# Final statuses that count as a completed attempt (the agent itself ended:
# it finished, ran out of iterations, or the stuck detector stopped it);
# anything else (LLM/API errors, crashes) is retried on the next invocation
# without --overwrite.
KEEP_STATUSES = frozenset({"success", "error_max_turns", "stuck", "error_tool_parse"})
# Tool-call markup emitted as plain text (e.g. GLM's <tool_call>/<arg_key>
# format when the provider fails to parse it). A message without a parsed
# tool call ends the run, so a "finished" run whose last word is such text
# ended prematurely; it is recorded as "error_tool_parse" and, like hitting
# max turns, counted as the agent's own failure (kept, not retried).
LEAKED_TOOL_CALL = re.compile(r"<tool_call>|<arg_key>|</arg_value>")


# ---------- helpers ----------

def resolve_api_key(model: str) -> tuple[str, str]:
    """Return (container env var name, key) for `model`'s provider.

    The key is taken from LLM_API_KEY, else from the provider's own variable;
    another provider's key is never used as a fallback.
    """
    provider = model.split("/", 1)[0].lower() if "/" in model else "anthropic"
    names = PROVIDER_KEY_ENV.get(provider, ("LLM_API_KEY",))
    api_key = os.environ.get("LLM_API_KEY") or next(
        (os.environ[n] for n in names if os.environ.get(n)), None
    )
    if not api_key:
        raise SystemExit(
            f"No API key for {model!r}: export LLM_API_KEY or {names[0]}."
        )
    return names[0], api_key


def free_local_port() -> int:
    """An unused TCP port on 127.0.0.1 for one task's agent-server."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run(cmd: list[str], check: bool = True, **kw: Any) -> subprocess.CompletedProcess:
    logger.debug("$ %s", " ".join(cmd))
    return subprocess.run(cmd, check=check, text=True, capture_output=True, **kw)


def ensure_container(
    container_name: str,
    mnt_dir: Path,
    port: int,
    session_key: str,
    env_extra: dict[str, str] | None = None,
    image: str = IMAGE_NAME,
    network_guard: ContainerNetworkGuard | None = None,
    mount: duckdb_runtime.Mount | None = None,
) -> None:
    """(Re)create a fresh ELT container running the OpenHands agent-server.

    `mnt_dir` is bind-mounted to `/workspace`. The container exposes the
    agent-server on `port`. SESSION_API_KEY is set inside the container; the
    host must send the same value as `X-Session-API-Key` (RemoteWorkspace
    handles this when you pass `api_key=<session_key>`).
    """
    existing = _run(
        ["docker", "ps", "-aq", "-f", f"name=^{container_name}$"], check=False
    ).stdout.strip()
    if existing:
        logger.info("Removing existing container %s", container_name)
        _run(["docker", "rm", "-f", container_name], check=False)

    mnt_abs = str(mnt_dir.resolve())
    logger.info(
        "Starting container %s (mount %s -> %s, agent-server on host port %d)",
        container_name, mnt_abs, CONTAINER_WORKDIR, port,
    )
    # The agent-server runs the LLM call *inside* the container, and litellm reads
    # the provider key from the container's own environment (the host-side LLM
    # api_key is a SecretStr and is NOT serialized to the remote). Forward the
    # resolved key here, otherwise the run dies with
    # "litellm.AuthenticationError: Missing Anthropic API Key".
    # Secrets are passed by name (`-e NAME`, value taken from the docker CLI's
    # environment) so they never appear in the host process list.
    if network_guard is not None:
        network_guard.start()
    secret_env = {
        "SESSION_API_KEY": session_key, **(env_extra or {}),
        **(network_guard.environment if network_guard else {}),
    }
    env_args: list[str] = []
    for k in secret_env:
        env_args += ["-e", k]
    uid, gid = os.getuid(), os.getgid()
    _run([
        "docker", "run", "-d", "--rm",
        "--name", container_name,
        "--network", NETWORK_NAME,
        *(mount.docker_args if mount else []),
        *(network_guard.docker_security_args if network_guard else []),
        # Run as the host user so files the agent creates stay host-owned
        # (editable, and removable by --overwrite).
        "--user", f"{uid}:{gid}",
        "-e", f"HOME={CONTAINER_HOME}",
        "-e", "USER=agent",
        *env_args,
        *_workspace_mounts(mnt_abs),
        "-w", CONTAINER_WORKDIR,
        # Only reachable from this host.
        "-p", f"127.0.0.1:{port}:8000",
        image,
        # No agent process runs until the host has installed the egress policy.
        "sleep", "infinity",
    ], env={**os.environ, **secret_env})
    _run([
        "docker", "exec", "-u", "0", container_name, "sh", "-c",
        f"echo 'agent:x:{uid}:{gid}::{CONTAINER_HOME}:/bin/bash' >> /etc/passwd"
        f" && (getent group {gid} >/dev/null || echo 'agent:x:{gid}:' >> /etc/group)",
    ])
    if network_guard is not None:
        network_guard.install(container_name)
    _run([
        "docker", "exec", "-d", container_name, "sh", "-c",
        # Keep the server's state out of the read-only task input mount.
        f"mkdir -p {CONTAINER_HOME} && cd {CONTAINER_HOME} && "
        "exec python -m openhands.agent_server --host 0.0.0.0 --port 8000",
    ])
    _wait_for_agent_server(f"http://127.0.0.1:{port}/", AGENT_SERVER_READY_TIMEOUT_SEC)


def _workspace_mounts(mnt_abs: str) -> list[str]:
    """Mount the task dir read-only, with only `elt/` writable.

    This enforces the task rule ("you may only modify files under
    /workspace/elt") for every tool, including the terminal.
    """
    return [
        "-v", f"{mnt_abs}:{CONTAINER_WORKDIR}:ro",
        "-v", f"{mnt_abs}/elt:{CONTAINER_WORKDIR}/elt",
    ]


def _wait_for_agent_server(url: str, timeout_sec: int) -> None:
    """Poll `url` until it returns HTTP 200 or `timeout_sec` elapses."""
    deadline = time.monotonic() + timeout_sec
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, OSError) as e:
            last_err = e
        time.sleep(0.5)
    raise RuntimeError(f"agent-server not ready at {url} (last error: {last_err})")


def stop_container(container_name: str) -> None:
    _run(["docker", "rm", "-f", container_name], check=False)


def copy_initial_files(src: Path, dst: Path) -> None:
    """Mirror `src` contents into `dst` (like `cp -r src/. dst/`)."""
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name.endswith("_credential.json"):
            continue
        target = dst / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)


def set_task_namespace(
    config_path: Path, destination: str, db: str, database: str | None
) -> None:
    """Place the task in schema `db` of the shared `database`.

    Snowflake task templates default to one database per task with a fixed
    AIRBYTE_SCHEMA; Databricks/Redshift templates already use schema = task.
    """
    with config_path.open(encoding="utf-8") as f:
        config = yaml.safe_load(f)
    dest_config = config[destination]["config"]
    if database:
        dest_config["database"] = database
    dest_config["schema"] = db
    with config_path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(config, f, sort_keys=False)


# ---------- trajectory capture ----------

class TrajectoryRecorder:
    """Collects OpenHands events into a JSON-serializable transcript."""

    def __init__(self) -> None:
        self.turns: list[dict[str, Any]] = []
        self.num_turns: int = 0
        self.total_cost_usd: float | None = None
        self.usage: dict[str, Any] | None = None
        self.is_error: bool = False
        # "success", "error_max_turns", "stuck", or "error"/"exception" for
        # failures worth retrying; set by finalize().
        self.status: str | None = None
        self.final_text: str = ""
        self.error_text: str = ""
        # code of the last ConversationErrorEvent (e.g. "MaxIterationsReached",
        # or the exception class name of an LLM/runtime failure)
        self.error_code: str | None = None

    def finalize(self, execution_status: str | None, exc: BaseException | None) -> None:
        """Derive the attempt status once the run has ended."""
        if self.error_code == "MaxIterationsReached":
            self.status = "error_max_turns"
        elif execution_status == "stuck" or (exc is not None and "stuck" in str(exc)):
            self.status = "stuck"
        elif exc is None and execution_status in (None, "finished"):
            self.status = (
                "error_tool_parse" if LEAKED_TOOL_CALL.search(self.final_text) else "success"
            )
        else:
            self.status = "exception" if self.error_code is None and exc is not None else "error"
        self.is_error = self.status != "success"
        if exc is not None and not self.error_text:
            self.error_text = str(exc)

    def _serialize(self, event: Event) -> dict[str, Any]:
        # Prefer pydantic dump where available; fall back to repr.
        if hasattr(event, "model_dump"):
            try:
                return {"type": event.__class__.__name__, **event.model_dump(mode="json")}
            except Exception:
                pass
        return {"type": event.__class__.__name__, "repr": repr(event)}

    def _action_text(self, event: ActionEvent) -> str:
        # Some Action events have .action with a tool name + input; others have .thought.
        bits = []
        thought = getattr(event, "thought", None)
        if thought:
            bits.append(str(thought))
        tool_name = getattr(event, "tool_name", None) or getattr(getattr(event, "action", None), "tool_name", None)
        if tool_name:
            bits.append(f"[tool_use {tool_name}]")
        return " ".join(bits) or repr(event)

    def _observation_text(self, event: ObservationEvent) -> str:
        obs = getattr(event, "observation", None)
        if obs is None:
            return repr(event)
        if hasattr(obs, "to_text"):
            try:
                return obs.to_text()
            except Exception:
                pass
        if hasattr(obs, "model_dump_json"):
            try:
                return obs.model_dump_json()
            except Exception:
                pass
        return str(obs)

    def record(self, event: Event) -> None:
        self.turns.append(self._serialize(event))
        if isinstance(event, ActionEvent):
            self.num_turns += 1

        if isinstance(event, MessageEvent):
            if getattr(event, "source", None) != "agent":
                # The task prompt (and any other user message) is recorded in
                # the trajectory but is not the agent's answer.
                return
            text = ""
            msg = getattr(event, "message", None) or getattr(event, "llm_message", None)
            if msg is not None and getattr(msg, "content", None):
                for c in msg.content:
                    if isinstance(c, TextContent):
                        text += c.text
            if text:
                self.final_text = text
                logger.debug("assistant message:\n%s", text)
                logger.info("assistant: %s", text.strip()[:500])
        elif isinstance(event, ActionEvent):
            # The agent's closing summary is the finish tool's message, not a
            # MessageEvent.
            if getattr(event, "tool_name", None) == "finish":
                message = getattr(getattr(event, "action", None), "message", None)
                if message:
                    self.final_text = message
            txt = self._action_text(event)
            logger.debug("action:\n%s", txt)
            logger.info("action: %s", txt[:300])
        elif isinstance(event, ObservationEvent):
            txt = self._observation_text(event)
            preview = txt.strip().replace("\n", " ⏎ ")[:500]
            logger.debug("observation:\n%s", txt)
            logger.info("observation: %s", preview)
        elif isinstance(event, AgentErrorEvent):
            # A tool-call error fed back to the model so it can correct
            # itself; not a run failure.
            logger.warning("agent tool error: %s", getattr(event, "error", None) or repr(event))
        elif isinstance(event, ConversationErrorEvent):
            self.error_code = getattr(event, "code", None)
            self.error_text = getattr(event, "detail", None) or repr(event)
            logger.error("conversation error %s: %s", self.error_code, self.error_text)


# ---------- the main loop ----------

async def run_task(
    db: str,
    destination: str,
    credential: str | None,
    database: str | None,
    experiment_id: str,
    output_root: Path,
    inputs_root: Path,
    model: str,
    max_turns: int,
    overwrite: bool,
    image: str = IMAGE_NAME,
    source_database: str | None = None,
    network_access: str = "restricted",
    network_allow: tuple[str, ...] = (),
    warehouse: duckdb_runtime.Runtime | None = None,
) -> None:
    duckdb_runtime.require_task(destination, warehouse, db, experiment_id)
    instance_id = f"{experiment_id}/{db}"
    out_dir = output_root / instance_id
    result_path = out_dir / "openhands" / "result.json"

    if result_path.exists() and not overwrite and not (warehouse and warehouse.resume):
        # Keep attempts the agent itself ended; rerun ones cut short by
        # infrastructure (API errors, crashes), which would otherwise be
        # skipped forever.
        try:
            with open(result_path) as f:
                previous = json.load(f)
        except (OSError, json.JSONDecodeError):
            previous = {}
        require_matching_network_policy(previous, network_access, network_allow)
        status = previous.get("status") or ("success" if previous.get("finished") else None)
        if status in KEEP_STATUSES:
            if warehouse:
                warehouse.verify_previous(inputs_root / db, out_dir, result_path)
            logger.info("Skipping %s (result exists, status=%s)", instance_id, status)
            return
        logger.info("Rerunning %s (previous status=%s)", instance_id, status)
    if not warehouse:
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

    db_ts = datetime.datetime.now().strftime("%Y%m%d@%H%M%S")
    db_log_path = LOG_DIR / f"{experiment_id}-{db}-{db_ts}.log"
    db_handler = logging.FileHandler(db_log_path, encoding="utf-8")
    db_handler.setFormatter(_fmt)
    db_handler.setLevel(logging.DEBUG)
    logger.addHandler(db_handler)

    logger.info("=== Running %s (log: %s) ===", instance_id, db_log_path)

    try:
        with duckdb_runtime.workspace(
            warehouse, inputs_root / db, out_dir, overwrite, result_path, KEEP_STATUSES,
        ) as mount:
            await _run_task_body(
                mount=mount,
                db=db,
                destination=destination,
                credential=credential,
                database=database,
                instance_id=instance_id,
                experiment_id=experiment_id,
                out_dir=out_dir,
                result_path=result_path,
                inputs_root=inputs_root,
                model=model,
                max_turns=max_turns,
                image=image,
                source_database=source_database,
                network_access=network_access,
                network_allow=network_allow,
            )
    finally:
        logger.removeHandler(db_handler)
        db_handler.close()


async def _run_task_body(
    db: str,
    destination: str,
    credential: str | None,
    database: str | None,
    instance_id: str,
    experiment_id: str,
    out_dir: Path,
    result_path: Path,
    inputs_root: Path,
    model: str,
    max_turns: int,
    image: str = IMAGE_NAME,
    source_database: str | None = None,
    network_access: str = "restricted",
    network_allow: tuple[str, ...] = (),
    mount: duckdb_runtime.Mount | None = None,
) -> None:
    task_input_dir = inputs_root / db

    if mount is None:
        # Copy seed files into the mount dir, then point the task at its own
        # schema inside the shared experiment database.
        if source_database:
            copy_transform_inputs(task_input_dir, out_dir, destination)
        else:
            copy_initial_files(task_input_dir, out_dir)
        (out_dir / "elt").mkdir(exist_ok=True)
        set_task_namespace(out_dir / "config.yaml", destination, db, database)

        # Reset the task namespace using the rewritten config. Credentials are not
        # copied into the mount, so resolve them from the task inputs. A failed
        # reset means stale warehouse state: abort this attempt.
        if credential is None:
            generated = task_input_dir / f"{destination}_credential.json"
            credential = str(generated) if generated.is_file() else None
    network_guard = None
    if network_access == "restricted":
        check_offline_dependencies(image, transform_only=bool(source_database))
        # Use the account the agent receives, not host-only reset credentials.
        policy = build_network_policy(
            out_dir / "config.yaml", destination, runner="openhands", model=model,
            extra_endpoints=network_allow, transform_only=bool(source_database),
        )
        network_guard = ContainerNetworkGuard(
            policy, NETWORK_NAME, out_dir / "network_policy.json",
        )
    if mount is None:
        namespace = prepare_destination(destination, out_dir, credential, source_database)
        logger.info("Prepared %s destination namespace %s%s", destination, namespace,
                    f" (cloned from {source_database})" if source_database else "")

    key_env, api_key = resolve_api_key(model)

    # Spin up the container running the openhands-agent-server, on a free
    # host port so several runner processes can work in parallel.
    container_name = mount.container_name if mount else f"{experiment_id}-{db}"
    session_key = secrets.token_urlsafe(24)
    port = free_local_port()
    try:
        ensure_container(
            container_name, out_dir, port, session_key, env_extra={key_env: api_key},
            image=image, network_guard=network_guard, mount=mount,
        )

        template = TRANSFORM_SYSTEM_PROMPT_TEMPLATE if source_database else SYSTEM_PROMPT_TEMPLATE
        system_prompt = adapt_prompt(template, destination).format(
            db=db,
            container=container_name,
            # Name without the tag, so the prompt is the same for every variant.
            image=image.split(":", 1)[0],
            network=NETWORK_NAME,
            container_workdir=CONTAINER_WORKDIR,
        )
        if network_guard is not None:
            system_prompt += "\n\n" + NETWORK_INSTRUCTION

        # The agent and the condenser each register their LLM in the agent-server's
        # LLM registry. Distinct `usage_id`s are required — sharing the default
        # makes the second registration fail with "Usage ID 'default' already
        # exists in registry."
        api_base = selected_model_api_base("openhands", model)
        agent_llm = LLM(model=model, api_key=api_key, base_url=api_base, usage_id="agent")
        condenser_llm = LLM(model=model, api_key=api_key, base_url=api_base, usage_id="condenser")

        # All four tools execute inside the container, sandboxed to /workspace
        # by the bind-mount. There is no host-side execute_bash exposed.
        agent = Agent(
            llm=agent_llm,
            tools=[
                Tool(name="file_editor"),
                Tool(name="terminal"),
                Tool(name="grep"),
                Tool(name="glob"),
            ],
            system_prompt=system_prompt,
            condenser=LLMSummarizingCondenser(llm=condenser_llm, max_size=240, keep_first=4)
        )

        recorder = TrajectoryRecorder()

        def on_event(event: Event) -> None:
            try:
                recorder.record(event)
            except Exception:
                logger.exception("recorder failed for event %r", event)

        workspace = RemoteWorkspace(
            working_dir=CONTAINER_WORKDIR,
            host=f"http://127.0.0.1:{port}",
            api_key=session_key,
        )
        conversation = Conversation(
            agent=agent,
            workspace=workspace,
            callbacks=[on_event],
            max_iteration_per_run=max_turns,
        )

        destination_name = get_destination(destination).display_name
        if source_database:
            prompt = (
                f"Build the data transformation stage of the ELT pipeline for the `{db}` now. "
                f"All configuration values (including the {destination_name} namespace) "
                "must come from /workspace/config.yaml.\n\n"
                f"{adapt_prompt(TRANSFORM_TASK_INSTRUCTION, destination)}"
            )
        else:
            prompt = (
                f"Build the ELT pipeline for the `{db}` now. "
                f"All configuration values (including the {destination_name} namespace) "
                "must come from /workspace/config.yaml.\n\n"
                f"{adapt_prompt(TASK_INSTRUCTION, destination)}"
            )

        run_exc: BaseException | None = None
        execution_status: str | None = None
        try:
            conversation.send_message(
                Message(role="user", content=[TextContent(text=prompt)])
            )
            # `Conversation.run()` is synchronous in the SDK; offload so we don't
            # block the event loop.
            await asyncio.to_thread(conversation.run, timeout=CONVERSATION_TIMEOUT_SEC)
        except Exception as e:
            # The remote run raises ConversationRunError for ERROR/STUCK states
            # too (incl. hitting max iterations); finalize() classifies it.
            logger.warning("OpenHands run ended with %s: %s", type(e).__name__, e)
            run_exc = e
        finally:
            try:
                execution_status = str(conversation.state.execution_status.value)
            except Exception:
                logger.debug("could not read final execution_status", exc_info=True)
            # Pull cost/usage off the conversation stats. Cost lives on each
            # per-usage_id Metrics (we register two: "agent" and "condenser");
            # ConversationStats.get_combined_metrics() sums them.
            try:
                stats = conversation.conversation_stats
                combined = stats.get_combined_metrics()
                recorder.total_cost_usd = combined.accumulated_cost
                recorder.usage = {
                    "combined": combined.get_snapshot().model_dump(mode="json"),
                    "by_usage_id": {
                        uid: m.get_snapshot().model_dump(mode="json")
                        for uid, m in stats.usage_to_metrics.items()
                    },
                }
            except Exception:
                logger.exception("failed to read conversation_stats")
            stop_container(container_name)
        recorder.finalize(execution_status, run_exc)
        logger.info("run status: %s (execution_status=%s)", recorder.status, execution_status)

        # Persist result.
        (out_dir / "openhands").mkdir(parents=True, exist_ok=True)
        result_json = {
            "instance_id": instance_id,
            "db": db,
            "model": model,
            "network_access": policy_identity(network_access, network_allow),
            "finished": not recorder.is_error,
            "status": recorder.status,
            "error": recorder.error_text or None,
            "num_turns": recorder.num_turns,
            "total_cost_usd": recorder.total_cost_usd,
            "usage": recorder.usage,
            "result": recorder.final_text,
            "trajectory": recorder.turns,
        }
        with open(result_path, "w") as f:
            json.dump(result_json, f, indent=2, default=str)
        logger.info("Wrote %s", result_path)

        stats_path = out_dir / "openhands" / "stats.json"
        stats_json = {
            "instance_id": instance_id,
            "db": db,
            "model": model,
            "num_turns": recorder.num_turns,
            "total_cost_usd": recorder.total_cost_usd,
            "usage": recorder.usage,
        }
        with open(stats_path, "w") as f:
            json.dump(stats_json, f, indent=2, default=str)
        logger.info("Wrote %s", stats_path)

    finally:
        try:
            stop_container(container_name)
        finally:
            if network_guard is not None:
                try:
                    network_guard.close()
                except Exception:
                    logger.exception("Failed to finalize the network-policy audit")


async def main_async(args: argparse.Namespace) -> None:
    base_id = f"{args.model.split('/')[-1]}-{args.suffix}" if args.suffix else args.model.split("/")[-1]
    experiment_id = f"openhands-{base_id}-{args.destination}"
    database = args.database or default_database(args.destination, experiment_id)
    output_root = Path(args.output_dir)
    inputs_root = resolve_inputs_path(args.destination, args.test_path)
    elt_bench_root = resolve_benchmark_path(args.destination, args.elt_bench)
    warehouse = duckdb_runtime.plan_for(args, "openhands", experiment_id, inputs_root, elt_bench_root)
    if warehouse:
        if args.dry_run:
            return
        experiment_id = warehouse.run
        logger.info("Retaining DuckDB run %s in %s", warehouse.run, warehouse.root)

    if not inputs_root.is_dir():
        raise SystemExit(f"inputs dir not found: {inputs_root}")
    if not elt_bench_root.is_dir():
        raise SystemExit(f"elt-bench dir not found: {elt_bench_root}")

    if warehouse:
        databases = warehouse.tasks
    else:
        databases = sorted(p.name for p in elt_bench_root.iterdir() if p.is_dir())
        if args.only:
            wanted = set(args.only.split(","))
            databases = [d for d in databases if d in wanted]
        if args.limit and args.limit > 0:
            databases = databases[: args.limit]
        if args.shard:
            # Disjoint slices for running several runner processes in parallel.
            k, n = args.shard
            databases = databases[k::n]
    resolve_api_key(args.model)  # fail fast before touching any task
    if warehouse:
        warehouse.declare()

    logger.info("Experiment %s — %d tasks", experiment_id, len(databases))
    if not warehouse:
        logger.info("Destination namespace: database %s, one schema per task", database)

    for db in databases:
        try:
            await run_task(
                warehouse=warehouse,
                db=db,
                destination=args.destination,
                credential=args.credential,
                database=database,
                experiment_id=experiment_id,
                output_root=output_root,
                inputs_root=inputs_root,
                model=args.model,
                max_turns=args.max_turns,
                image=args.image,
                overwrite=args.overwrite,
                source_database=args.source_database,
                network_access=args.network_access,
                network_allow=tuple(args.network_allow),
            )
        except Exception:
            logger.exception("Task %s failed", db)
            if warehouse:
                raise


def _parse_shard(value: str) -> tuple[int, int]:
    try:
        k, n = (int(x) for x in value.split("/"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected K/N, got {value!r}")
    if not 0 <= k < n:
        raise argparse.ArgumentTypeError(f"need 0 <= K < N, got {value!r}")
    return k, n


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run OpenHands Agent on ELT-Bench.")
    duckdb_runtime.add_warehouse_args(p)
    p.add_argument("--destination", choices=destination_choices(), default="snowflake")
    p.add_argument(
        "--credential",
        help="Optional host-side destination credential JSON override.",
    )
    p.add_argument(
        "--database",
        help="Database/catalog holding one schema per task (default: 'elt' "
             "for snowflake; one database (redshift) or catalog (databricks) "
             "per run, named after the experiment).",
    )
    p.add_argument(
        "--source_database",
        help="Transformation-only run (Snowflake): clone each task schema from "
             "this database of loaded source tables (e.g. GT) and ask only for "
             "the dbt stage.",
    )
    p.add_argument("--model", default="openai/gpt-5.4-2026-03-05",
                   help="LiteLLM-style provider/model id (e.g. anthropic/claude-opus-4-7, openai/gpt-4o).")
    p.add_argument("--suffix", "-s", default="eltbench", help="Experiment id suffix.")
    p.add_argument("--max_turns", type=int, default=100)
    p.add_argument("--test_path", "-t",
                   help="Per-task inputs directory (default: destination-specific).")
    p.add_argument("--elt_bench",
                   help="Task directory (default: elt-bench/<destination>).")
    p.add_argument("--output_dir", default=str(AGENT_DIR / "output"))
    p.add_argument("--only", default="", help="Comma-separated DBs to run (default: all).")
    p.add_argument("--limit", type=int, default=100,
                   help="Run only the first N DBs (after --only filter). "
                        "Default 100; pass 0 for no limit.")
    p.add_argument("--overwrite", action="store_true",
                   help="Rerun tasks even if result.json already exists.")
    p.add_argument("--image", default=None,
                   help="Prepared agent image; defaults to elt-swe-openhands:restricted "
                        "in restricted mode, otherwise elt-swe-openhands. "
                        "For Kimi K3 prepare elt-swe-openhands:kimi-k3-restricted.")
    p.add_argument("--shard", type=_parse_shard, default=None, metavar="K/N",
                   help="Run only every N-th task starting at K (0-based), e.g. "
                        "0/3, 1/3, 2/3 in three parallel processes.")
    add_network_arguments(p)
    args = p.parse_args()
    if args.image is None and args.destination != "duckdb":
        args.image = IMAGE_NAME + (":restricted" if args.network_access == "restricted" else "")
    return args


def main() -> None:
    args = parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
