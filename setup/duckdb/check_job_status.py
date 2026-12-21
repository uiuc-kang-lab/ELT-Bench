"""Wait for the latest Airbyte sync of each applied ELT-Bench connection."""

from __future__ import annotations

import argparse
import base64
import json
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent
MAX_BODY = 1 << 20


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # Keep Basic credentials at the configured Airbyte server.
        return None


def connection_ids(state: dict) -> set[str]:
    ids = set()
    for resource in state["resources"]:
        if resource["type"] != "airbyte_connection" or resource.get("mode", "managed") != "managed":
            continue
        for instance in resource["instances"]:
            if instance.get("deposed"):
                continue
            cid = instance["attributes"]["connection_id"]
            if not isinstance(cid, str) or not cid.strip():
                raise ValueError("connection ID missing")
            ids.add(cid)
    if not ids:
        raise ValueError("no applied connections")
    return ids


def api(server: str, username: str, password: str) -> tuple[str, dict]:
    """Accept both the legacy host:port argument and the full Terraform server_url."""
    if not all(isinstance(v, str) and v.strip() for v in (server, username, password)):
        raise ValueError("missing Airbyte settings")
    if "://" not in server:
        server = "http://" + server
    url = urlsplit(server)
    _ = url.port
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
    ):
        raise ValueError("invalid server URL")
    base = server.rstrip("/")
    if not url.path.strip("/"):
        base += "/api/public/v1"
    auth = base64.b64encode(f"{username}:{password}".encode()).decode()
    return base + "/jobs", {"Authorization": f"Basic {auth}", "Accept": "application/json"}


def latest(opener, endpoint, headers, connection, remaining):
    query = urlencode(
        {"connectionId": connection, "jobType": "sync", "limit": 1, "orderBy": "createdAt|DESC"}
    )
    request = Request(endpoint + "?" + query, headers=headers)
    with opener.open(request, timeout=min(10, remaining)) as response:
        raw = response.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise ValueError("oversized job response")
    jobs = json.loads(raw)["data"]
    if not isinstance(jobs, list):
        raise TypeError("expected a job list")
    if not jobs:
        return "unstarted"
    job = jobs[0]
    if len(jobs) != 1 or job["connectionId"] != connection or job.get("jobType", "sync") != "sync":
        raise ValueError("unexpected sync")
    return job["status"].lower()


def wait(ids, endpoint, headers, timeout, *, opener=None):
    opener = opener or build_opener(ProxyHandler({}), NoRedirect)
    pending = set(ids)
    if not pending:
        raise ValueError("no applied connections")
    deadline = time.monotonic() + timeout
    while pending:
        for cid in sorted(pending):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                status = latest(opener, endpoint, headers, cid, remaining)
            except HTTPError as error:
                error.close()
                if error.code in {429, 500, 502, 503, 504}:
                    continue
                print(f"Airbyte returned HTTP {error.code}. Check API settings.")
                return 1
            except OSError:
                continue
            if status == "succeeded":
                pending.remove(cid)
            elif status in {"failed", "cancelled", "canceled"}:
                print(f"Latest sync {status} for connection {cid}. Check it before retrying.")
                return 1
            elif status not in {
                "pending",
                "running",
                "unstarted",
                "incomplete",
                "queued",
                "waiting",
                "retrying",
            }:
                raise ValueError("unrecognized status")
        if pending:
            remaining = deadline - time.monotonic()
            if remaining <= 1:
                print(
                    f"Unconfirmed connections: {', '.join(sorted(pending))}. Check again before resubmitting."
                )
                return 2
            time.sleep(min(10, remaining - 1))
    print(f"All {len(ids)} connections succeeded.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=ROOT / "elt/terraform.tfstate")
    parser.add_argument("--timeout", type=int, default=90, help="Maximum wait in seconds")
    parser.add_argument("--connection-id", help="Check one applied connection after triggering it")
    parser.add_argument("--server", help="Airbyte API base or host:port")
    parser.add_argument("--username")
    parser.add_argument("--password")
    args = parser.parse_args(argv)
    explicit = (args.server, args.username, args.password)
    if args.timeout < 1:
        parser.error("use a positive timeout")
    if any(v is not None for v in explicit) and not all(explicit):
        parser.error("supply all three Airbyte options or use the installed config.yaml")
    try:
        ids = connection_ids(json.loads(args.state.read_bytes()))
        if args.connection_id is not None:
            if args.connection_id not in ids:
                raise ValueError("Connection not found in the applied state")
            ids = {args.connection_id}
        if all(explicit):
            endpoint, headers = api(*explicit)
        else:
            import yaml

            try:
                config = yaml.safe_load((ROOT / "config.yaml").read_bytes())["Airbyte"]["config"]
            except yaml.YAMLError:
                raise ValueError("invalid configuration") from None
            endpoint, headers = api(config["server_url"], config["username"], config["password"])
        return wait(ids, endpoint, headers, args.timeout)
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        print(
            "Could not verify all syncs. Check the applied Terraform state, Airbyte settings and job response."
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
