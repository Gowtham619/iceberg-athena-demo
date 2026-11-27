#!/usr/bin/env python3
"""Lint pipelines/*.yaml and (optionally) print the DDL the platform will generate from them.

  python scripts/lint_pipelines.py                 # validate; exit 1 on problems
  python scripts/lint_pipelines.py --print-ddl     # also print CREATE statements (use in PR review / CI summary)

Needs: pip install pyyaml
"""
import argparse
import os
import sys

import yaml

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import ddl  # noqa: E402

PIPELINES = os.path.join(ROOT, "pipelines")


def load(directory=PIPELINES, db="curated_db"):
    out = {}
    for f in sorted(os.listdir(directory)):
        if not f.endswith(".yaml"):
            continue
        text = open(os.path.join(directory, f)).read().replace("${db}", db)  # Terraform fills ${db}
        out[f[: -len(".yaml")]] = yaml.safe_load(text)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=PIPELINES)
    ap.add_argument("--print-ddl", action="store_true")
    ap.add_argument("--bucket", default="<data-bucket>")
    args = ap.parse_args(argv)

    pipelines = load(args.dir)
    errors = ddl.validate_pipelines(pipelines)
    for e in errors:
        print(f"ERROR {e}")
    if args.print_ddl:
        for name, p in pipelines.items():
            if ddl.validate_pipeline(name, p):
                continue
            print(f"\n-- ===== {name} (owner: {p.get('owner')}) =====")
            print(ddl.raw_ddl(p, args.bucket) + ";\n")
            print(ddl.iceberg_ddl(p, args.bucket) + ";")
    print(f"\n{len(pipelines)} pipeline(s) checked, {len(errors)} problem(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
