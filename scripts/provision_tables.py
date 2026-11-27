#!/usr/bin/env python3
"""Create the database and the raw + Iceberg tables described by pipelines/*.yaml. No Terraform involved.

Runs from GitHub Actions (see .github/workflows/tables.yml) or from your laptop with AWS credentials:

  python scripts/provision_tables.py --dry-run                    # show what would be created / added (read-only)
  python scripts/provision_tables.py                              # create database + tables, ADD new columns
  python scripts/provision_tables.py --pipeline customers         # one dataset
  python scripts/provision_tables.py --publish-config             # also upload pipelines.json so the daily loads know the dataset

Settings (flags or environment): --db/DATABASE  --bucket/DATA_BUCKET  --workgroup/WORKGROUP  --region/AWS_REGION
Rules (scripts/ddl.py): CREATE ... IF NOT EXISTS and
ADD COLUMNS only. A removed or retyped column is reported as a problem and the run exits 1 (needs a deliberate migration).
Needs: pip install boto3 pyyaml
"""
import argparse
import json
import os
import sys
import time

import yaml

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import ddl  # noqa: E402

PIPELINES = os.path.join(ROOT, "pipelines")


def load_specs(directory, db):
    out = []
    for f in sorted(os.listdir(directory)):
        if f.endswith(".yaml"):
            text = open(os.path.join(directory, f)).read().replace("${db}", db)  # Terraform would fill ${db}
            spec = yaml.safe_load(text)
            spec["name"] = f[: -len(".yaml")]
            out.append(spec)
    return out


class AwsOps:
    """The few AWS calls needed (Athena for DDL, Glue to read existing columns, S3 only for --publish-config)."""

    def __init__(self, bucket, workgroup, region):
        import boto3
        self.bucket, self.workgroup = bucket, workgroup
        self.athena = boto3.client("athena", region_name=region)
        self.glue = boto3.client("glue", region_name=region)
        self.s3 = boto3.client("s3", region_name=region)

    def get_columns(self, qualified):
        from botocore.exceptions import ClientError
        db, table = ddl.split_table(qualified)
        try:
            t = self.glue.get_table(DatabaseName=db, Name=table)["Table"]
        except ClientError as e:
            if e.response["Error"]["Code"] == "EntityNotFoundException":
                return None
            raise
        return [(c["Name"], c["Type"]) for c in t.get("StorageDescriptor", {}).get("Columns", [])]

    def run_ddl(self, sql):
        qid = self.athena.start_query_execution(QueryString=sql, WorkGroup=self.workgroup)["QueryExecutionId"]
        while True:
            status = self.athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
            if status["State"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
                break
            time.sleep(1.5)
        if status["State"] != "SUCCEEDED":
            raise RuntimeError(f"Athena {status['State']}: {status.get('StateChangeReason', '')} | {sql[:200]}")

    def db_exists(self, db):
        from botocore.exceptions import ClientError
        try:
            self.glue.get_database(Name=db)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "EntityNotFoundException":
                return False
            raise

    def put_config(self, key, body):
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=body.encode(), ContentType="application/json")


def provision(specs, db, bucket, ops, dry_run=False, only=None, publish_config=False,
              config_key="_system/config/pipelines.json"):
    """Returns (report_lines, problems). Executes DDL unless dry_run."""
    lines, problems = [], []
    errors = ddl.validate_pipelines({s["name"]: s for s in specs})
    if errors:
        return [], errors

    verb = "would " if dry_run else ""
    if not ops.db_exists(db):
        lines.append(f"{verb}create database `{db}`")
        if not dry_run:
            ops.run_ddl(f"CREATE DATABASE IF NOT EXISTS {db}")
    for p in specs:
        if only and p["name"] != only:
            continue
        actions, drift = ddl.plan_actions(p, bucket, ops.get_columns)
        problems += [f"[{p['name']}] {m}" for m in drift]
        for a in actions:
            what = "create table" if a["op"] == "create" else f"add columns {a['columns']} to"
            lines.append(f"[{p['name']}] {verb}{what} `{a['table']}`")
            if not dry_run:
                ops.run_ddl(a["sql"])
        if not actions and not drift:
            lines.append(f"[{p['name']}] up to date")
    if publish_config and not problems:
        lines.append(f"{verb}publish {len(specs)} pipeline spec(s) to s3://{bucket}/{config_key}")
        if not dry_run:
            ops.put_config(config_key, json.dumps(specs, separators=(",", ":"), sort_keys=True))
    return lines, problems


def main(argv=None, ops=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default=PIPELINES)
    ap.add_argument("--db", default=os.environ.get("DATABASE"))
    ap.add_argument("--bucket", default=os.environ.get("DATA_BUCKET"))
    ap.add_argument("--workgroup", default=os.environ.get("WORKGROUP"))
    ap.add_argument("--region", default=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1")
    ap.add_argument("--pipeline")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--publish-config", action="store_true")
    args = ap.parse_args(argv)
    missing = [n for n in ("db", "bucket", "workgroup") if not getattr(args, n)]
    if missing:
        ap.error("missing " + ", ".join(missing) + " (flags or DATABASE / DATA_BUCKET / WORKGROUP)")

    specs = load_specs(args.dir, args.db)
    ops = ops or AwsOps(args.bucket, args.workgroup, args.region)
    lines, problems = provision(specs, args.db, args.bucket, ops, args.dry_run, args.pipeline, args.publish_config)

    title = "Dry run: planned changes" if args.dry_run else "Applied changes"
    out = [f"### {title} (database `{args.db}`)"] + [f"- {l}" for l in lines] + [f"- **PROBLEM** {m}" for m in problems]
    print("\n".join(out))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write("\n".join(out) + "\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
