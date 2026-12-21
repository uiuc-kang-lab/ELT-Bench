"""Register DuckDB or the optional bounded PostgreSQL source in a dedicated workspace."""

import argparse
import json
from base64 import b64encode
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


def authorization(origin, credentials, opener):
    """Keep application secrets and short-lived tokens out of the generated settings."""
    application = {"client_id", "client_secret"}
    basic = {"username", "password"}
    if bool(application & credentials.keys()) == bool(basic & credentials.keys()):
        raise ValueError("Provide one set of Airbyte operator credentials")
    fields = application if application & credentials.keys() else basic
    for key in fields:
        value = credentials.get(key)
        if not isinstance(value, str) or not value.strip() or value.strip().startswith("<"):
            raise ValueError("Expected Airbyte operator credentials")
    if fields == basic:
        pair = f"{credentials['username']}:{credentials['password']}"
        return "Basic " + b64encode(pair.encode()).decode()
    request = Request(
        origin + "/api/public/v1/applications/token",
        data=json.dumps(
            {
                "client_id": credentials["client_id"],
                "client_secret": credentials["client_secret"],
                "grant-type": "client_credentials",
            }
        ).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with opener.open(request, timeout=30) as response:
        body = json.load(response)
    token = body.get("access_token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ValueError("Missing or invalid Airbyte application token")
    return "Bearer " + token


def register(args, opener):
    server = urlsplit(args.server)
    if (
        server.scheme not in {"http", "https"}
        or not server.hostname
        or server.username is not None
        or server.password is not None
        or server.query
        or server.fragment
        or server.path.strip("/")
    ):
        raise ValueError("Specify the Airbyte origin, for example http://localhost:8000")
    postgres = getattr(args, "kind", "duckdb") == "postgres"
    role = "source" if postgres else "destination"
    image = args.image or (
        "local/elt-bench-postgres:3.8.5-bounded" if postgres else "local/elt-bench-duckdb:0.1"
    )
    url = args.server.rstrip("/") + f"/api/v1/{role}_definitions/create_custom"
    credentials = json.loads(args.airbyte_credential.read_bytes())
    workspace = identifier(credentials["workspace_id"])
    repo, separator, tag = image.rpartition(":")
    if not repo or not separator or not tag or "/" in tag:
        raise ValueError("Use a connector image with an explicit tag")
    payload = {
        "workspaceId": workspace,
        role + "Definition": {
            "name": "ELT-Bench PostgreSQL" if postgres else "ELT-Bench DuckDB",
            "dockerRepository": repo,
            "dockerImageTag": tag,
            "documentationUrl": "https://docs.airbyte.com/integrations/"
            + ("sources/postgres" if postgres else "destinations/duckdb"),
        },
    }
    if not args.apply:
        print(f"Would register {image} in {workspace} on {server.netloc}")
        return
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError("Reuse the existing definition or select an unused --output")
    auth = authorization(args.server.rstrip("/"), credentials, opener)
    request = Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": auth,
        },
    )
    args.output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with opener.open(request, timeout=120) as response:
        definition = identifier(json.load(response)[role + "DefinitionId"])
    print(f"Registered definition {definition} in {workspace}")
    with args.output.open("x", encoding="utf-8") as f:
        key = "postgres_definition_id" if postgres else "definition_id"
        json.dump({key: definition}, f)
        f.write("\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, help="Airbyte operator origin, without /api")
    parser.add_argument("--airbyte-credential", type=Path, required=True)
    parser.add_argument("--kind", choices=["duckdb", "postgres"], default="duckdb")
    parser.add_argument("--image", help="Explicit image and tag for the selected connector")
    parser.add_argument("--output", type=Path, required=True, help="New connector settings JSON")
    parser.add_argument("--apply", action="store_true", help="Create the definition in Airbyte")
    register(parser.parse_args(argv), build_opener(NoRedirect()))


if __name__ == "__main__":
    main()
