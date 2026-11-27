"""Spec -> DDL for the raw (Athena external) table and the Iceberg table of a pipeline.

Pure functions, no AWS calls, so they run in the Lambda, in CI (scripts/lint_pipelines.py) and in unit tests.

A pipeline file that declares tables carries a `schema` block:

    owner: data-platform
    schema:
      format: csv                  # csv | json | parquet
      partition_start: 2026-01-01  # first dt for partition projection (default 2020-01-01)
      columns:
        - {name: order_id,   type: bigint, key: true}
        - {name: order_date, type: date}          # csv/json raw tables hold date/timestamp as string
      partition_by: [month(order_date)]           # Iceberg partition transforms (optional)

Rules enforced (validate_pipelines):
  * lower_snake_case names, a known type list, key/partition/check columns must exist
  * one owner per pipeline, unique target/source tables and landing prefixes
  * merge_sql is a single MERGE statement
Schema evolution: only ADD COLUMNS is applied automatically. Dropped or retyped columns are reported as
problems and need an explicit migration (never applied silently).
"""
import re

NAME = re.compile(r"^[a-z_][a-z0-9_]*$")
QUALIFIED = re.compile(r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$")
SIMPLE_TYPES = {"string", "int", "bigint", "double", "float", "boolean", "date", "timestamp", "binary"}
DECIMAL = re.compile(r"^decimal\(\d{1,2},\d{1,2}\)$")
COMPLEX = re.compile(r"^(struct|array|map)<[a-z0-9_,:<>()\s]+>$")
FORMATS = {"csv", "json", "parquet"}
TRANSFORM = re.compile(r"^(?:(?P<ident>[a-z_][a-z0-9_]*)"
                       r"|(?P<fn>year|month|day|hour)\((?P<c1>[a-z_][a-z0-9_]*)\)"
                       r"|(?P<fn2>bucket|truncate)\((?P<n>\d+),\s*(?P<c2>[a-z_][a-z0-9_]*)\))$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PREFIX_TAIL = "dt={{dt}}/"
STRING_IN_TEXT_RAW = {"date", "timestamp"}  # kept as string in csv/json raw tables, cast in the MERGE


# ------------------------------------------------------------------ types
def norm_type(t):
    t = re.sub(r"\s+", "", str(t).lower())
    return {"integer": "int", "long": "bigint", "short": "smallint"}.get(t, t)


def valid_type(t):
    t = norm_type(t)
    if balanced(t) is False:
        return False
    return t in SIMPLE_TYPES or bool(DECIMAL.match(t)) or bool(COMPLEX.match(t))


def balanced(t):
    depth = 0
    for ch in t:
        depth += (ch in "<(") - (ch in ">)")
        if depth < 0:
            return False
    return depth == 0


def raw_type(col, fmt):
    """Type of the column in the raw table. csv/json keep dates and timestamps as strings."""
    if col.get("raw_type"):
        return norm_type(col["raw_type"])
    t = norm_type(col["type"])
    return "string" if fmt in ("csv", "json") and t in STRING_IN_TEXT_RAW else t


def columns_of(p):
    return (p.get("schema") or {}).get("columns") or []


def fmt_of(p):
    return (p.get("schema") or {}).get("format") or (p.get("source") or {}).get("format", "csv")


# ------------------------------------------------------------------ validation
def _statements(sql):
    return [s for s in re.split(r";\s*(?:\n|$)", sql.strip()) if s.strip()]


def validate_pipeline(name, p):
    """Return a list of human-readable problems (empty = valid)."""
    e = []
    add = e.append
    if not NAME.match(name):
        add(f"{name}: file name must be lower_snake_case")
    if not p.get("owner"):
        add(f"{name}: 'owner' is required (team or email that answers for this dataset)")
    if p.get("engine", "athena") not in ("athena", "glue"):
        add(f"{name}: engine must be athena or glue")
    if not QUALIFIED.match(str(p.get("target_table", ""))):
        add(f"{name}: target_table must look like <db>.<table> in lower_snake_case")
    src = p.get("source") or {}
    if not QUALIFIED.match(str(src.get("table", ""))):
        add(f"{name}: source.table must look like <db>.<table> in lower_snake_case")
    prefix = src.get("s3_prefix", "")
    if not prefix.startswith("raw/") or not prefix.endswith(PREFIX_TAIL):
        add(f"{name}: source.s3_prefix must be raw/<dataset>/{PREFIX_TAIL} (got {prefix!r})")
    if src.get("partition_column", "dt") != "dt":
        add(f"{name}: source.partition_column must be dt (tables are generated with a dt projection)")

    merge = p.get("merge_sql", "")
    if len(_statements(merge)) != 1 or not re.match(r"^\s*MERGE\s+INTO\b", merge, re.I):
        add(f"{name}: merge_sql must be exactly one MERGE INTO statement")

    schema = p.get("schema")
    if not schema:
        add(f"{name}: 'schema' block is required so the tables can be created automatically")
        return e
    fmt = schema.get("format", "csv")
    if fmt not in FORMATS:
        add(f"{name}: schema.format must be one of {sorted(FORMATS)}")
    start = str(schema.get("partition_start", "2020-01-01"))
    if not DATE.match(start):
        add(f"{name}: schema.partition_start must be YYYY-MM-DD")
    cols = schema.get("columns") or []
    if not cols:
        add(f"{name}: schema.columns is empty")
    names = []
    for c in cols:
        cn = str(c.get("name", ""))
        if not NAME.match(cn):
            add(f"{name}: column name {cn!r} must be lower_snake_case")
        if cn == "dt":
            add(f"{name}: column 'dt' is reserved for the partition")
        if not valid_type(c.get("type", "")):
            add(f"{name}: column {cn!r} has unsupported type {c.get('type')!r}")
        if c.get("raw_type") and not valid_type(c["raw_type"]):
            add(f"{name}: column {cn!r} has unsupported raw_type {c['raw_type']!r}")
        names.append(cn)
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        add(f"{name}: duplicate column names {sorted(dupes)}")
    keys = [c["name"] for c in cols if c.get("key")]
    if not keys:
        add(f"{name}: mark at least one column as key: true (the MERGE needs a business key)")
    for t in schema.get("partition_by") or []:
        m = TRANSFORM.match(str(t))
        if not m:
            add(f"{name}: invalid partition transform {t!r}")
            continue
        col = m.group("ident") or m.group("c1") or m.group("c2")
        if col not in names:
            add(f"{name}: partition column {col!r} is not in schema.columns")
    checks = p.get("checks") or {}
    for field in ("key_columns", "not_null"):
        for col in checks.get(field, []):
            if col not in names:
                add(f"{name}: checks.{field} refers to unknown column {col!r}")
    return e


def validate_pipelines(pipelines):
    """pipelines: dict name -> spec. Also checks uniqueness across pipelines."""
    errors = []
    for name, p in pipelines.items():
        errors += validate_pipeline(name, p)
    for label, getter in (("target_table", lambda p: p.get("target_table")),
                          ("source.table", lambda p: (p.get("source") or {}).get("table")),
                          ("source.s3_prefix", lambda p: (p.get("source") or {}).get("s3_prefix"))):
        seen = {}
        for name, p in pipelines.items():
            v = getter(p)
            if v in seen:
                errors.append(f"{name}: {label} {v!r} is already used by {seen[v]}")
            elif v:
                seen[v] = name
    return errors


# ------------------------------------------------------------------ DDL
def split_table(qualified):
    db, table = qualified.split(".", 1)
    return db, table


def raw_ddl(p, bucket):
    fmt = fmt_of(p)
    src = p["source"]
    db_table = src["table"]
    base = src["s3_prefix"][: -len(PREFIX_TAIL)]  # raw/<dataset>/
    cols = ",\n  ".join(f"{c['name']} {raw_type(c, fmt)}" for c in columns_of(p))
    start = str((p.get("schema") or {}).get("partition_start", "2020-01-01"))
    props = [
        "'projection.enabled'='true'",
        "'projection.dt.type'='date'",
        "'projection.dt.format'='yyyy-MM-dd'",
        f"'projection.dt.range'='{start},NOW'",
        f"'storage.location.template'='s3://{bucket}/{base}dt=${{dt}}/'",
    ]
    if fmt == "csv":
        fmt_sql = "ROW FORMAT DELIMITED FIELDS TERMINATED BY ','\nSTORED AS TEXTFILE"
        props.insert(0, "'skip.header.line.count'='1'")
    elif fmt == "json":
        fmt_sql = "ROW FORMAT SERDE 'org.openx.data.jsonserde.JsonSerDe'\nSTORED AS TEXTFILE"
    else:
        fmt_sql = "STORED AS PARQUET"
    return (f"CREATE EXTERNAL TABLE IF NOT EXISTS {db_table} (\n  {cols}\n)\n"
            f"PARTITIONED BY (dt string)\n{fmt_sql}\nLOCATION 's3://{bucket}/{base}'\n"
            f"TBLPROPERTIES (\n  " + ",\n  ".join(props) + "\n)")


def iceberg_ddl(p, bucket):
    _, table = split_table(p["target_table"])
    cols = ",\n  ".join(f"{c['name']} {norm_type(c['type'])}" for c in columns_of(p))
    parts = (p.get("schema") or {}).get("partition_by") or []
    part_sql = f"\nPARTITIONED BY ({', '.join(parts)})" if parts else ""
    return (f"CREATE TABLE IF NOT EXISTS {p['target_table']} (\n  {cols}\n){part_sql}\n"
            f"LOCATION 's3://{bucket}/iceberg/{table}/'\n"
            "TBLPROPERTIES (\n  'table_type'='ICEBERG',\n  'format'='parquet'\n)")


# ------------------------------------------------------------------ drift
def diff_columns(desired, existing):
    """desired / existing: list of (name, type). Returns (to_add, problems).

    to_add   : columns missing in the table, safe to ADD COLUMNS
    problems : removed or retyped columns - need an explicit migration
    """
    have = {n.lower(): norm_type(t) for n, t in existing}
    want = {n.lower(): norm_type(t) for n, t in desired}
    to_add = [(n, t) for n, t in desired if n.lower() not in have]
    problems = []
    for n, t in want.items():
        if n in have and have[n] != t:
            problems.append(f"column {n}: table has {have[n]}, spec says {t}")
    for n in have:
        if n not in want:
            problems.append(f"column {n} exists in the table but not in the spec (drop needs a migration)")
    return to_add, problems


def add_columns_sql(qualified, to_add):
    cols = ", ".join(f"{n} {norm_type(t)}" for n, t in to_add)
    return f"ALTER TABLE {qualified} ADD COLUMNS ({cols})"


def desired_raw_columns(p):
    fmt = fmt_of(p)
    return [(c["name"], raw_type(c, fmt)) for c in columns_of(p)]


def desired_iceberg_columns(p):
    return [(c["name"], norm_type(c["type"])) for c in columns_of(p)]


# ------------------------------------------------------------------ planning
def plan_actions(p, bucket, get_columns):
    """Decide what is needed to make the tables match the spec. No side effects.

    get_columns(qualified_name) -> [(name, type)] or None if the table does not exist.
    Returns (actions, problems); each action is {"op": "create" | "add_columns", "table", "sql", "columns"?}.
    """
    if not p.get("schema"):
        return [], []
    errors = validate_pipeline(p["name"], p)
    if errors:
        return [], errors
    actions, problems = [], []
    targets = (
        (p["source"]["table"], raw_ddl(p, bucket), desired_raw_columns(p)),
        (p["target_table"], iceberg_ddl(p, bucket), desired_iceberg_columns(p)),
    )
    for qualified, create_sql, desired in targets:
        existing = get_columns(qualified)
        if existing is None:
            actions.append({"op": "create", "table": qualified, "sql": create_sql})
            continue
        to_add, drift = diff_columns(desired, existing)
        problems += [f"{qualified}: {m}" for m in drift]
        if to_add:
            actions.append({"op": "add_columns", "table": qualified, "sql": add_columns_sql(qualified, to_add),
                            "columns": [n for n, _ in to_add]})
    return actions, problems
