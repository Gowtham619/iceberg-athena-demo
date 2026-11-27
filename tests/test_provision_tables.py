import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import provision_tables as pt  # noqa: E402
import ddl  # noqa: E402

SPEC_YAML = """
owner: team
target_table: ${db}.customers_iceberg
schema:
  format: csv
  columns:
    - {name: customer_id, type: bigint, key: true}
    - {name: name, type: string}
source:
  table: ${db}.raw_customers_daily
  partition_column: dt
  s3_prefix: raw/customers_daily/dt={{dt}}/
  ready_marker: _SUCCESS
checks: {min_rows: 1, key_columns: [customer_id], not_null: [customer_id]}
merge_sql: |
  MERGE INTO ${db}.customers_iceberg t USING (SELECT 1) s ON t.customer_id = s.customer_id WHEN MATCHED THEN DELETE
"""


class FakeOps:
    def __init__(self, tables=None, db=False):
        self.tables, self.db, self.ran, self.config = tables or {}, db, [], None

    def get_columns(self, q):
        return self.tables.get(q)

    def run_ddl(self, sql):
        self.ran.append(sql)

    def db_exists(self, name):
        return self.db

    def put_config(self, key, body):
        self.config = (key, body)


def specs():
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, "customers.yaml"), "w").write(SPEC_YAML)
        return pt.load_specs(d, "curated_dev")


class Provision(unittest.TestCase):
    def test_load_substitutes_db_and_name(self):
        s = specs()[0]
        self.assertEqual(s["name"], "customers")
        self.assertEqual(s["target_table"], "curated_dev.customers_iceberg")

    def test_apply_creates_database_and_tables(self):
        ops = FakeOps()
        lines, problems = pt.provision(specs(), "curated_dev", "bkt", ops)
        self.assertEqual(problems, [])
        self.assertEqual(ops.ran[0], "CREATE DATABASE IF NOT EXISTS curated_dev")
        self.assertIn("CREATE EXTERNAL TABLE IF NOT EXISTS curated_dev.raw_customers_daily", ops.ran[1])
        self.assertIn("CREATE TABLE IF NOT EXISTS curated_dev.customers_iceberg", ops.ran[2])
        self.assertEqual(len(ops.ran), 3)

    def test_dry_run_changes_nothing(self):
        ops = FakeOps()
        lines, problems = pt.provision(specs(), "curated_dev", "bkt", ops, dry_run=True, publish_config=True)
        self.assertEqual(ops.ran, [])
        self.assertIsNone(ops.config)
        self.assertTrue(any(l.startswith("would create database") for l in lines))
        self.assertTrue(any("would create table" in l for l in lines))
        self.assertTrue(any("would publish" in l for l in lines))

    def test_up_to_date_and_add_column(self):
        tables = {"curated_dev.raw_customers_daily": [("customer_id", "bigint")],
                  "curated_dev.customers_iceberg": [("customer_id", "bigint"), ("name", "string")]}
        ops = FakeOps(tables, db=True)
        lines, problems = pt.provision(specs(), "curated_dev", "bkt", ops)
        self.assertEqual(ops.ran, ["ALTER TABLE curated_dev.raw_customers_daily ADD COLUMNS (name string)"])
        self.assertEqual(problems, [])

    def test_drift_is_a_problem_and_blocks_publish(self):
        tables = {"curated_dev.raw_customers_daily": [("customer_id", "string"), ("name", "string")],
                  "curated_dev.customers_iceberg": [("customer_id", "bigint"), ("name", "string")]}
        ops = FakeOps(tables, db=True)
        lines, problems = pt.provision(specs(), "curated_dev", "bkt", ops, publish_config=True)
        self.assertEqual(len(problems), 1)
        self.assertIsNone(ops.config)
        self.assertEqual(ops.ran, [])

    def test_invalid_spec_stops_everything(self):
        s = specs()
        del s[0]["owner"]
        ops = FakeOps()
        lines, problems = pt.provision(s, "curated_dev", "bkt", ops)
        self.assertTrue(problems)
        self.assertEqual(ops.ran, [])

    def test_publish_config_after_success(self):
        ops = FakeOps(db=True)
        pt.provision(specs(), "curated_dev", "bkt", ops, publish_config=True)
        key, body = ops.config
        self.assertEqual(key, "_system/config/pipelines.json")
        self.assertEqual(json.loads(body)[0]["name"], "customers")

    def test_only_filters_pipelines(self):
        ops = FakeOps(db=True)
        lines, _ = pt.provision(specs(), "curated_dev", "bkt", ops, only="other")
        self.assertEqual(ops.ran, [])

    def test_repo_specs_provision_cleanly(self):
        repo = pt.load_specs(pt.PIPELINES, "curated_dev")
        lines, problems = pt.provision(repo, "curated_dev", "bkt", FakeOps(), dry_run=True)
        self.assertEqual(problems, [])
        self.assertTrue(lines)


class PlanActions(unittest.TestCase):
    def test_no_schema_is_skipped(self):
        self.assertEqual(ddl.plan_actions({"name": "x"}, "b", lambda q: None), ([], []))


if __name__ == "__main__":
    unittest.main()
