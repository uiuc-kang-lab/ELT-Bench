"""Stage 2 reads fresh warehouse results and compares them with a selected release.

What the refined comparator fixes
---------------------------------
Snowflake returns NUMBER columns as Python `decimal.Decimal`. After
`df.to_csv` they serialize as `0E-9`, `29324.840000000`, `-8.5150`, etc.;
`pd.read_csv` then infers `object`, and the original element-wise comparator
fell into its `a != b` branch (`"0E-9" != "0.0"` -> Unmatched) even though
the values are numerically equal. The refined comparator coerces whole
columns to numeric before comparing and uses `np.isclose` with both relative
and absolute tolerance. It also correctly rejects NaN-vs-value rows, which
the original silently treated as matches (`NaN > x` is always False).

Type-aware numeric comparison (default)
---------------------------------------
A single relative tolerance (1%) also accepts real errors: a count or sum
that is slightly off (a few rows double-counted by a join), money cast to
whole units, or a 16-digit id whose last digit changed. The default rule
("typed") therefore decides per gold column:
  * integer column (every gold value is a whole number): values must be
    equal, allowing float noise only (|gold - out| <= 1e-9 + 1e-9 |out| and
    < 0.5); beyond 2**53 two integer literals are compared digit by digit;
  * fractional column: within the 1% relative tolerance AND within one unit
    of the last decimal place the two columns share (at least one decimal),
    so an output rounded to fewer decimals passes, nothing else does.
Declared sort keys in compare_frames require exact values. Text measures keep
the upstream comparison. Only empty fields represent missing data. `--rule rtol`
restores the previous comparison (1% relative tolerance on every numeric
column).

Usage
-----
    python eva_stage2.py --folder <name> --db_type databricks \
        [--database elt_claude_v5] [--gt_folder gt_v5_databricks] \
        [--credential ./databricks_credential.json]
"""

import csv
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

import numpy as np
import pandas as pd

# db_connectors is imported lazily inside evaluate_stage2 so the
# comparator (check_corretness) can be reused without any warehouse
# driver installed.


def read_json(file_path):
    with open(file_path, "r") as file:
        data = json.load(file)
    return data


# --------------------------------------------------------------------------
# Unique-key lookup (from sort_key.json) + key-aware row sorting
# --------------------------------------------------------------------------
# sort_key.json maps {db: {table: [key columns]}} and is the source of truth
# for each table's unique key. Before comparing, both the ground-truth and
# candidate CSVs are re-sorted by these keys so the comparison no longer
# depends on the (fragile) ORDER BY row order produced by each query.
SORT_KEY_PATH = Path(__file__).resolve().with_name("sort_key.json")


def load_sort_keys(path=None) -> dict:
    """A missing or malformed key map must stop the evaluation."""
    return read_json(path or SORT_KEY_PATH)


# Loaded once at import; sort keys are static for a run.
SORT_KEYS = load_sort_keys()


def table_keys(db: str, table: str) -> list:
    """Unique-key columns for one table, looked up from sort_key.json."""
    return list(SORT_KEYS.get(db, {}).get(table, []))


def _sort_series_key(col: pd.Series) -> pd.Series:
    """Build a type-consistent sort key for one column.

    Numeric-coerce when every non-null value parses cleanly (so `1389` and
    `1389.0000000000` collapse to the same value); otherwise compare as
    trimmed, lower-cased strings. NaNs are preserved so na_position applies.
    """
    num = pd.to_numeric(col, errors="coerce")
    n_non_null = col.notna().sum()
    if n_non_null > 0 and int(num.notna().sum()) == int(n_non_null):
        return num
    return col.astype("string").str.strip().str.lower()


def sort_by_keys(df: pd.DataFrame, keys: list) -> pd.DataFrame:
    """Return df sorted by `keys` (resolved case-insensitively), with every
    remaining column appended as a deterministic tie-breaker. Sort keys are
    type-coerced so format-only differences don't change the ordering."""
    if df is None or df.empty:
        return df.reset_index(drop=True) if df is not None else df

    lower = {c.lower(): c for c in df.columns}
    resolved = []
    for k in keys:
        actual = lower.get(k.lower())
        if actual is not None and actual not in resolved:
            resolved.append(actual)
    # keys first, then everything else as tie-breakers -> fully deterministic
    ordered_cols = resolved + [c for c in df.columns if c not in resolved]
    if not ordered_cols:
        return df.reset_index(drop=True)

    aux = pd.DataFrame({c: _sort_series_key(df[c]) for c in ordered_cols})
    order = aux.sort_values(by=ordered_cols, kind="mergesort", na_position="last").index
    return df.loc[order].reset_index(drop=True)


# --------------------------------------------------------------------------
# Refined column comparator (from eva_stage2_sf_refined.py)
# --------------------------------------------------------------------------
def _to_numeric_if_possible(s: pd.Series) -> pd.Series:
    """Try numeric coercion; return original Series if any non-null fails."""
    coerced = pd.to_numeric(s, errors="coerce")
    # accept only if every original non-null value parsed successfully
    if coerced.isna().sum() == s.isna().sum():
        return coerced
    return s


def _vectors_match(v1: pd.Series, v2: pd.Series, rtol: float = 1e-2, atol: float = 1e-9) -> bool:
    if len(v1) != len(v2):
        return False

    # Best-effort: if BOTH sides parse cleanly as numeric, compare numerically.
    n1 = _to_numeric_if_possible(v1.reset_index(drop=True))
    n2 = _to_numeric_if_possible(v2.reset_index(drop=True))
    both_numeric = pd.api.types.is_numeric_dtype(n1) and pd.api.types.is_numeric_dtype(n2)

    if both_numeric:
        a = n1.to_numpy(dtype=float)
        b = n2.to_numpy(dtype=float)
        # element-wise: NaN==NaN ok; else within relative + absolute tolerance.
        nan_match = np.isnan(a) & np.isnan(b)
        close = np.isclose(a, b, rtol=rtol, atol=atol, equal_nan=False)
        return bool(np.all(nan_match | close))

    # Mixed / non-numeric: case-insensitive string compare with NaN tolerance.
    for a, b in zip(v1, v2):
        if pd.isna(a) and pd.isna(b):
            continue
        if pd.isna(a) or pd.isna(b):
            return False
        if isinstance(a, str) and isinstance(b, str):
            if a.strip().lower() != b.strip().lower():
                return False
        else:
            if a != b:
                return False
    return True


# --------------------------------------------------------------------------
# Type-aware column comparator (default rule, see the module docstring)
# --------------------------------------------------------------------------
_INT_LITERAL = re.compile(r"[-+]?\d+(\.0*)?")


def _decimals(v: str) -> int:
    """Decimal places of one value once trailing zeros are dropped."""
    try:
        e = Decimal(v.strip()).normalize().as_tuple().exponent
    except (InvalidOperation, ValueError):
        return 0
    return max(0, -e) if isinstance(e, int) else 0


def _column_decimals(s: pd.Series) -> int:
    """Most decimal places any value of the column carries (0 = integer column)."""
    s = s.dropna().astype(str).str.strip()
    if s.empty:
        return 0
    plain = s.str.fullmatch(r"[-+]?\d*\.?\d*")
    frac = s[plain].str.split(".", n=1).str[1].fillna("").str.rstrip("0").str.len()
    m = int(frac.max()) if len(frac) else 0
    for v in s[~plain].unique():  # scientific notation, 'inf', ...
        m = max(m, _decimals(v))
    return m


def _vectors_match_typed(
    gold: pd.Series,
    out: pd.Series,
    rtol: float = 1e-2,
    atol: float = 1e-9,
    noise: float = 1e-9,
    min_decimals: int = 1,
) -> bool:
    if len(gold) != len(out):
        return False
    gold = gold.reset_index(drop=True)
    out = out.reset_index(drop=True)
    n1, n2 = _to_numeric_if_possible(gold), _to_numeric_if_possible(out)
    if not (pd.api.types.is_numeric_dtype(n1) and pd.api.types.is_numeric_dtype(n2)):
        return _vectors_match(gold, out, rtol, atol)  # text: unchanged

    a, b = n1.to_numpy(dtype=float), n2.to_numpy(dtype=float)
    nan_a, nan_b = np.isnan(a), np.isnan(b)
    if np.any(nan_a != nan_b):
        return False
    keep = ~nan_a
    a, b = a[keep], b[keep]
    if not np.all(np.isclose(a, b, rtol=rtol, atol=atol)):
        return False
    diff = np.abs(a - b)

    gold_decimals = _column_decimals(gold)
    if gold_decimals == 0:
        ok = (diff <= atol + noise * np.abs(b)) & (diff < 0.5)
        gs = gold[keep].astype(str).str.strip().to_numpy()
        os_ = out[keep].astype(str).str.strip().to_numpy()
        for i in np.where((np.abs(a) >= 2**53) | (np.abs(b) >= 2**53))[0]:
            if _INT_LITERAL.fullmatch(gs[i]) and _INT_LITERAL.fullmatch(os_[i]):
                ok[i] = Decimal(gs[i]) == Decimal(os_[i])
            elif _INT_LITERAL.fullmatch(gs[i]):
                # exact gold, output written as a double: must be the nearest double
                ok[i] = a[i] == b[i]
            else:
                # the gold value is itself a double: float noise only
                ok[i] = diff[i] <= atol + noise * abs(b[i])
        return bool(np.all(ok))

    places = max(min(gold_decimals, _column_decimals(out)), min_decimals)
    return bool(np.all(diff <= 10.0**-places * 1.000001 + atol + noise * np.abs(b)))


def check_corretness(df_gt: pd.DataFrame, df: pd.DataFrame, rule: str = "typed") -> dict:
    """Compare each gold column against its (case-insensitively matched)
    actual column with the given rule ("typed", the default, or "rtol" for
    the previous 1% relative tolerance). Returns a structured result dict:

        {
          "status": "ok",
          "match": <bool>,          # True iff nothing unmatched/missed
          "matched": [...],
          "unmatched": [...],
          "missed": [...],
          "rule": "typed" | "rtol",
        }
    """
    if rule not in ("typed", "rtol"):
        raise ValueError(f"unknown comparison rule: {rule}")
    vectors_match = _vectors_match_typed if rule == "typed" else _vectors_match
    matched_cols, unmatched_cols, missed_cols = [], [], []
    df_cols_lower = {c.lower(): c for c in df.columns}

    for gold_col in df_gt.columns:
        actual_col = df_cols_lower.get(gold_col.lower())
        if actual_col is None:
            missed_cols.append(gold_col)
            continue
        if vectors_match(df_gt[gold_col], df[actual_col]):
            matched_cols.append(gold_col)
        else:
            unmatched_cols.append(gold_col)

    return {
        "status": "ok",
        "match": not unmatched_cols and not missed_cols,
        "matched": matched_cols,
        "unmatched": unmatched_cols,
        "missed": missed_cols,
        "rule": rule,
    }


# --------------------------------------------------------------------------

COMPARISON_VERSION = "typed-keys-v1"


def read_comparison_csv(path):
    """Only an empty CSV field denotes missing data in a warehouse export."""
    with open(path, newline="", encoding="utf-8-sig") as handle:
        header = next(csv.reader(handle), [])
    if not header or len({name.casefold() for name in header}) != len(header):
        raise ValueError("Empty or ambiguous result header")
    result = pd.read_csv(
        path, dtype=str, keep_default_na=False, na_values=[""], skip_blank_lines=False
    )
    if not result.index.equals(pd.RangeIndex(len(result))):
        raise ValueError("Result records have more columns than their header")
    return result


_NUMBER_KEY = re.compile(r"[-+]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?")


def _key_value(value):
    """Preserve text including padded IDs. Decimal comparison uses all digits."""
    if _NUMBER_KEY.fullmatch(value):
        try:
            return (0, Decimal(value))
        except InvalidOperation:
            pass
    return (1, value)


def _key_fields(left, right, names):
    # Most identifiers need no conversion. Avoid floats even when keys exceed
    # the largest exactly representable integer in a double.
    a, b = left[names].astype("string"), right[names].astype("string")
    for name in names:

        def needs_decimal(series):
            variant = series.str.contains(r"[.eE+]|^-0$", regex=True, na=False)
            return variant.any() and series[variant].str.fullmatch(_NUMBER_KEY.pattern).any()

        if needs_decimal(a[name]) or needs_decimal(b[name]):
            a[name] = a[name].map(_key_value, na_action="ignore")
            b[name] = b[name].map(_key_value, na_action="ignore")
    return a, b


def _ordered(frame, keys, measures):
    # Only non-unique keys need a secondary order. Choose it from the gold
    # column order so spelling, column permutations and extra fields cannot
    # change the pairing of otherwise equivalent rows.
    by = keys.copy(deep=False)
    if by.duplicated().any():
        for name in measures:
            by[name] = _sort_series_key(frame[name])
    order = by.sort_values(list(by), kind="mergesort", na_position="last").index
    return frame.loc[order].reset_index(drop=True), keys.loc[order].reset_index(drop=True)


def compare_frames(gold, actual, keys, rule="typed"):
    """Apply a single column order and exact key policy across destinations."""
    if rule not in ("typed", "rtol"):
        raise ValueError(f"unknown comparison rule: {rule}")
    expected = {c.casefold(): c for c in gold}
    given = {c.casefold(): c for c in actual}
    if len(expected) != len(gold.columns) or len(given) != len(actual.columns):
        raise ValueError("Ambiguous result columns")
    if not keys or any(k.casefold() not in expected for k in keys):
        raise ValueError("Missing or unknown reference sort key")
    if not given.keys() >= expected.keys() or len(actual) != len(gold):
        missing = [name for k, name in expected.items() if k not in given]
        return {
            "status": "ok",
            "rule": rule,
            "match": False,
            "matched": [],
            "missed": missing,
            "unmatched": [name for name in gold if name not in missing],
        }
    a = gold.reset_index(drop=True)
    b = actual.loc[:, [given[k] for k in expected]].reset_index(drop=True)
    b.columns = a.columns
    if a.equals(b):
        return {
            "status": "ok",
            "rule": rule,
            "match": True,
            "matched": list(a),
            "missed": [],
            "unmatched": [],
        }
    if rule == "rtol":
        return check_corretness(sort_by_keys(a, keys), sort_by_keys(b, keys), rule)
    names = [expected[k.casefold()] for k in keys]
    measures = [c for c in a if c not in names]
    ak, bk = _key_fields(a, b, names)
    a, ak = _ordered(a, ak, measures)
    b, bk = _ordered(b, bk, measures)
    matched = []
    unmatched = []
    for name in a:
        if name in names:
            ok = ak[name].equals(bk[name])
        else:
            ok = a[name].equals(b[name]) or _vectors_match_typed(a[name], b[name])
        (matched if ok else unmatched).append(name)
    return {
        "status": "ok",
        "rule": rule,
        "match": not unmatched,
        "matched": matched,
        "missed": [],
        "unmatched": unmatched,
    }


def evaluate_stage2(
    folder, connector, database="elt", gt_folder="gt_snowflake", rule="typed", *, only=None
):
    """Read the current warehouse for every successful Stage 1 task."""
    # ELT-Environment also loads just the comparison functions by file path.
    if __package__:
        from .evaluation_io import atomic_output, result_directory
    else:
        from evaluation_io import atomic_output, result_directory

    directory = result_directory(folder)
    gt_root = (Path("agent_results") / gt_folder).resolve()
    if directory == gt_root or directory in gt_root.parents or gt_root in directory.parents:
        raise ValueError("Keep ground truth and results in separate directories")
    out_path = directory / "stage2.json"
    (directory / "report.json").unlink(missing_ok=True)
    results = {}

    def flush():
        with atomic_output(out_path) as pending:
            pending.write_text(json.dumps(results), encoding="utf-8")

    # A repeat evaluation with no passing tasks must not report prior successes.
    flush()
    with (directory / "results.log").open() as log:
        schemas = [line.split()[1] for line in log if line.startswith("Success: ")]

    for schema in schemas:
        if only is not None and schema not in only:
            continue
        if Path(schema).name != schema or schema in (".", ".."):
            raise ValueError("Invalid task in Stage 1 log")
        gt_dir = gt_root / schema
        tables = sorted(p for p in gt_dir.glob("*.csv") if p.is_file())
        if not tables:
            raise FileNotFoundError(f"No reference CSVs for {schema}")
        target = directory / schema
        if target.is_symlink():
            raise ValueError("Unexpected link in results directory")
        target.mkdir(exist_ok=True)
        results[schema] = {}
        for reference in tables:
            table = reference.stem
            output = target / reference.name
            output.unlink(missing_ok=True)
            try:
                sql = Path("sql") / schema / f"{table}.sql"
                with atomic_output(output) as pending:
                    connector.export_mart(
                        database,
                        schema,
                        table,
                        sql.read_text() if sql.is_file() else None,
                        pending,
                    )
                # Compare both CSVs as text, regardless of the driver types.
                df = read_comparison_csv(output)
                df_gt = read_comparison_csv(reference)
                keys = table_keys(schema, table)
                res = compare_frames(df_gt, df, keys, rule)
                res["sort_keys"] = keys
                res["comparison_version"] = COMPARISON_VERSION
                results[schema][table] = res
            except Exception as exc:  # noqa: BLE001 - report any driver failure per table
                results[schema][table] = {"status": "error", "error": str(exc)}
            finally:
                df_gt = df = None
            flush()

    return results


if __name__ == "__main__":
    if __package__:
        from .eva import main
    else:
        from eva import main
    main(stage="2")
