"""Register the custom destination once in a dedicated Airbyte workspace."""

import argparse
from base64 import b64encode
import json
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def identifier(value):
    parsed = UUID(str(value))
    if not parsed.int:
        raise ValueError("Expected a nonzero Airbyte UUID")
    return str(parsed)


def register(args, opener):
    server = urlsplit(args.server)
    if (
        server.scheme not in {"http", "https"}
        or not server.hostname
        or server.username is not None
        or server.query
        or server.fragment
        or server.path.strip("/")
    ):
        raise ValueError("Specify the Airbyte origin, for example http://localhost:8000")
    url = args.server.rstrip("/") + "/api/v1/destination_definitions/create_custom"
    credentials = json.loads(args.airbyte_credential.read_bytes())
    workspace = identifier(credentials["workspace_id"])
    repo, separator, tag = args.image.rpartition(":")
    if not repo or not separator or not tag or "/" in tag:
        raise ValueError("Use a connector image with an explicit tag")
    payload = {
        "workspaceId": workspace,
        "destinationDefinition": {
            "name": "ELT-Bench DuckDB",
            "dockerRepository": repo,
            "dockerImageTag": tag,
            "documentationUrl": "https://docs.airbyte.com/integrations/destinations/duckdb",
        },
    }
    if not args.apply:
        print(f"Would register {args.image} in {workspace} on {server.netloc}")
        return
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError("Reuse the existing definition or select an unused --output")
    user, password = credentials["username"], credentials["password"]
    if any(not v or not v.strip() or v.strip().startswith("<") for v in (user, password)):
        raise ValueError("Expected Airbyte operator credentials")
    token = b64encode(f"{user}:{password}".encode()).decode()
    request = Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Basic " + token,
        },
    )
    args.output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with opener.open(request, timeout=120) as response:
        definition = identifier(json.load(response)["destinationDefinitionId"])
    print(f"Registered definition {definition} in {workspace}")
    with args.output.open("x", encoding="utf-8") as f:
        json.dump({"definition_id": definition}, f)
        f.write("\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, help="Airbyte operator origin, without /api")
    parser.add_argument("--airbyte-credential", type=Path, required=True)
    parser.add_argument("--image", default="local/elt-bench-duckdb:0.1")
    parser.add_argument("--output", type=Path, required=True, help="New destination settings JSON")
    parser.add_argument("--apply", action="store_true", help="Create the definition in Airbyte")
    register(parser.parse_args(argv), build_opener(NoRedirect()))


if __name__ == "__main__":
    main()
