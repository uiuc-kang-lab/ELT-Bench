"""Stage operator-owned ELT-Bench source extracts for independent DuckDB rebuilds.

Input is the benchmark data distribution, never an agent workspace or a scored
output. Keep CSV fields as text until the reviewed model casts them. In particular
keep identifiers and decimals intact. Match the MongoDB loader’s missing fields.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import tempfile
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import duckdb
import yaml

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
READERS = {
    ".csv": "read_csv(?, header=true, all_varchar=true, delim=',', quote='\"', escape='\"', "
    "parallel=false, strict_mode=true, nullstr='', max_line_size=4194304, buffer_size=8388608)",
    ".jsonl": "read_json(?, format='newline_delimited', maximum_object_size=33554432, "
    "sample_size=-1, convert_strings_to_integers=false)",
    ".parquet": "read_parquet(?)",
}


# setup/mongo.py uses pandas.read_csv with its default missing-value markers.
# Keep this explicit and tested. No other input type uses this list.
MONGO_NULLS = (
    "",
    "#N/A",
    "#N/A N/A",
    "#NA",
    "-1.#IND",
    "-1.#QNAN",
    "-NaN",
    "-nan",
    "1.#IND",
    "1.#QNAN",
    "<NA>",
    "N/A",
    "NA",
    "NULL",
    "NaN",
    "None",
    "n/a",
    "nan",
    "null",
)


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def selected(only, counts):
    names = [t.strip() for t in only.split(",")] if only is not None else sorted(counts)
    if (
        not names
        or len(set(names)) != len(names)
        or any(not re.fullmatch(r"[A-Za-z0-9_]+", t) or t not in counts for t in names)
    ):
        raise ValueError("Select a nonempty list of distinct benchmark tasks")
    return names


def private_root(path):
    """Prevent materializing operator data under launchable task directories."""
    root = Path(path).resolve()
    if root.is_relative_to(PROJECT) and not root.is_relative_to(PROJECT / ".state"):
        raise ValueError("Keep operator material outside the checkout or in its private .state")
    return root


def sources(config, task, counts):
    """Map every expected name to exactly one source. No credential fields leave here."""
    result = {}

    def add(table, family, archive, member):
        key = table.casefold()
        if key in result or not re.fullmatch(r"[A-Za-z0-9_]+", key):
            raise ValueError(f"Ambiguous or invalid stream {task}.{table}")
        if Path(member).suffix.lower() not in READERS:
            raise ValueError(f"Unsupported input format for {task}.{table}")
        result[key] = (family, archive, member)

    for family in ("postgres", "mongodb", "custom_api"):
        for table in config.get(family, {}).get("config", {}).get("tables", []):
            archive = "api" if family == "custom_api" else "db"
            add(table, family, archive, f"data/{task}/{table}.csv")
    for obj in config.get("aws_s3", {}).get("data", []):
        add(obj["table"], "aws_s3", "db", f"data/{task}/{Path(obj['path']).name}")
    for obj in config.get("flat_files", []):
        ids = parse_qs(urlparse(obj["path"]).query).get("id", [])
        if (
            len(ids) != 1
            or not re.fullmatch(r"[\w-]+", ids[0])
            or obj["format"] not in ("csv", "jsonl", "parquet")
        ):
            raise ValueError(f"Invalid flat file assignment in {task}")
        add(obj["table"], "flat_files", None, f"{ids[0]}.{obj['format']}")
    expected = {name.casefold() for name in counts}
    if not expected or expected != result.keys() or len(expected) != len(counts):
        raise ValueError(
            f"Unexpected source inventory in {task}: {sorted(expected ^ result.keys())}"
        )
    return result


class Assets:
    def __init__(self, directory, stack, supplement=None):
        self.supplement = supplement.resolve(strict=True) if supplement else None
        self.root = directory.resolve(strict=True)
        self.archives = {}
        self.members = {}
        for kind in ("api", "db"):
            z = stack.enter_context(zipfile.ZipFile(self.root / f"data_{kind}.zip"))
            self.archives[kind] = z
            self.members[kind] = {}
            for item in z.infolist():
                if item.is_dir():
                    continue
                key = item.filename.casefold()
                if key in self.members[kind]:
                    raise ValueError("Duplicate source archive member")
                self.members[kind][key] = item

    def _extra(self, relative):
        path = self.supplement / relative
        if path.resolve() != path or (path.exists() and not path.is_file()):
            raise ValueError(f"Unexpected supplemental asset {relative}")
        return path

    @contextmanager
    def extract(self, spec, work):
        family, archive, member = spec
        suffix = Path(member).suffix.lower()
        if not archive:
            source = self.root / "flat_files" / member
            extra = {}
            if not source.is_symlink() and not source.exists() and self.supplement:
                source = self._extra(Path("flat_files", member))
                extra["origin"] = "supplement"
            if source.is_symlink() or not source.is_file():
                raise ValueError(f"Missing flat file {member}")
            yield source, sha256(source), extra
            return
        info = self.members[archive].get(member.casefold())
        if info is None:
            raise ValueError(f"Missing {family} source {member}")
        local = work / ("stream" + suffix)
        h = hashlib.sha256()
        with self.archives[archive].open(info) as src, local.open("xb") as dest:
            while block := src.read(4 * 1024 * 1024):
                h.update(block)
                dest.write(block)
        try:
            if self.supplement and family in {"postgres", "custom_api"}:
                # Use a separately captured source export only for its assigned family.
                task, name = Path(member).parts[1:]
                if family == "custom_api":
                    name = name.casefold()
                normalized = self._extra(Path(family, task, name))
                if normalized.exists():
                    with (
                        local.open(encoding="utf-8-sig", newline="") as a,
                        normalized.open(encoding="utf-8-sig", newline="") as b,
                    ):
                        if next(csv.reader(a), None) != next(csv.reader(b), None):
                            raise ValueError(f"{family} header does not match {member}")
                    yield (
                        normalized,
                        sha256(normalized),
                        {"origin": family + "_export", "archive_sha256": h.hexdigest()},
                    )
                    return
            yield local, h.hexdigest(), {}
        finally:
            local.unlink()


def stage_task(assets, root, task, counts, *, config_file=None):
    config_file = config_file or PROJECT / "elt-bench/snowflake" / task / "config.yaml"
    config_bytes = config_file.read_bytes()
    spec = sources(yaml.safe_load(config_bytes), task, counts)
    dest = root / task
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(dest)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=root, prefix=".load-") as tmp:
        staging = Path(tmp) / task
        staging.mkdir(mode=0o700)
        dbfile = staging / "sources.duckdb"
        receipt = {
            "format": 1,
            "task": task,
            "duckdb": duckdb.__version__,
            "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
            "streams": {},
        }
        settings = {
            "threads": 1,
            "memory_limit": "640MB",
            "preserve_insertion_order": False,
            "temp_directory": str(Path(tmp) / "spill"),
        }
        with duckdb.connect(str(dbfile), config=settings) as db:
            for name, expected in sorted(counts.items()):
                key = name.casefold()
                with assets.extract(spec[key], Path(tmp)) as (file, digest, provenance):
                    reader = READERS[file.suffix.lower()]
                    params = [str(file)]
                    if spec[key][0] == "mongodb":
                        reader = reader.replace("nullstr=''", "nullstr=?")
                        params.append(list(MONGO_NULLS))
                        provenance["missing_fields"] = "mongo-pandas-v1"
                    table = identifier(key)
                    db.execute(f"CREATE TABLE main.{table} AS SELECT * FROM {reader}", params)
                    actual = db.execute(f"SELECT count(*) FROM main.{table}").fetchone()[0]
                    if actual != expected:
                        raise ValueError(f"{task}.{name}: expected {expected}, loaded {actual}")
                    columns = [
                        d[0] for d in db.execute(f"SELECT * FROM main.{table} LIMIT 0").description
                    ]
                    receipt["streams"][key] = {
                        **provenance,
                        "family": spec[key][0],
                        "rows": actual,
                        "sha256": digest,
                        "columns": columns,
                        "format": file.suffix.lower(),
                    }
            db.execute("CHECKPOINT")
        receipt["sha256"] = sha256(dbfile)
        (staging / "inputs.json").write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n")
        for p in staging.iterdir():
            p.chmod(0o400)
        staging.rename(dest)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument(
        "--supplement",
        type=Path,
        help="Optional missing flat files or captured source CSVs at {postgres,custom_api}/<task>/<stream>.csv",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--only", help="Comma-separated task list. Defaults to the whole release.")
    args = parser.parse_args(argv)
    counts = json.loads((HERE / "table.json").read_bytes())
    root = private_root(args.output)
    tasks = selected(args.only, counts)
    with ExitStack() as stack:
        assets = Assets(args.assets, stack, args.supplement)
        for task in tasks:
            receipt = stage_task(assets, root, task, counts[task])
            print(
                task,
                len(receipt["streams"]),
                "streams,",
                sum(counts[task].values()),
                "rows",
                flush=True,
            )


if __name__ == "__main__":
    main()
