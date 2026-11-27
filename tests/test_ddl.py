import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import ddl  # noqa: E402
import lint_pipelines  # noqa: E402

GOOD = {
    "owner": "data-platform",
    "target_table": "db.orders_iceberg",
    "schema": {
        "format": "csv", "partition_start": "2026-01-01",
        "columns": [
            {"name": "order_id", "type": "bigint", "key": True},
            {"name": "order_date", "type": "date"},
            {"name": "amount", "type": "decimal(10,2)"},
        ],
        "partition_by": ["month(order_date)"],
    },
    "source": {"table": "db.raw_orders_daily", "partition_column": "dt", "s3_prefix": "raw/orders_daily/dt={{dt}}/",
               "ready_marker": "_SUCCESS"},
    "checks": {"min_rows": 1, "key_columns": ["order_id"], "not_null": ["order_id"]},
    "merge_sql": "MERGE INTO db.orders_iceberg t USING (SELECT 1) s ON t.order_id = s.order_id WHEN MATCHED THEN DELETE",
}


def variant(**changes):
    p = copy.deepcopy(GOOD)
    for k, v in changes.items():
        p[k] = v
    return p


class Validation(unittest.TestCase):
    def test_good_spec_is_valid(self):
        self.assertEqual(ddl.validate_pipeline("orders", GOOD), [])

    def test_schema_required(self):
        p = variant()
        del p["schema"]
        self.assertTrue(any("'schema' block is required" in e for e in ddl.validate_pipeline("orders", p)))

    def test_owner_required(self):
        p = variant()
        del p["owner"]
        self.assertTrue(any("owner" in e for e in ddl.validate_pipeline("orders", p)))

    def test_bad_names_and_types(self):
        p = variant()
        p["schema"]["columns"] = [{"name": "Order-Id", "type": "bigint", "key": True}, {"name": "x", "type": "varchar"}]
        errs = " ".join(ddl.validate_pipeline("orders", p))
        self.assertIn("lower_snake_case", errs)
        self.assertIn("unsupported type", errs)

    def test_requires_key_and_known_columns(self):
        p = variant()
        p["schema"]["columns"][0]["key"] = False
        self.assertTrue(any("key: true" in e for e in ddl.validate_pipeline("orders", p)))
        p = variant()
        p["checks"] = {"key_columns": ["nope"]}
        self.assertTrue(any("unknown column 'nope'" in e for e in ddl.validate_pipeline("orders", p)))
        p = variant()
        p["schema"]["partition_by"] = ["month(missing)"]
        self.assertTrue(any("not in schema.columns" in e for e in ddl.validate_pipeline("orders", p)))

    def test_bad_partition_transform(self):
        p = variant()
        p["schema"]["partition_by"] = ["weekday(order_date)"]
        self.assertTrue(any("invalid partition transform" in e for e in ddl.validate_pipeline("orders", p)))

    def test_prefix_and_merge_rules(self):
        p = variant()
        p["source"] = {**GOOD["source"], "s3_prefix": "other/x/"}
        self.assertTrue(any("s3_prefix" in e for e in ddl.validate_pipeline("orders", p)))
        p = variant(merge_sql="MERGE INTO a t USING b s ON 1=1 WHEN MATCHED THEN DELETE;\nDROP TABLE a")
        self.assertTrue(any("exactly one MERGE" in e for e in ddl.validate_pipeline("orders", p)))
        p = variant(merge_sql="DELETE FROM a")
        self.assertTrue(any("exactly one MERGE" in e for e in ddl.validate_pipeline("orders", p)))

    def test_uniqueness_across_pipelines(self):
        errs = ddl.validate_pipelines({"a": GOOD, "b": copy.deepcopy(GOOD)})
        self.assertTrue(any("target_table" in e and "already used" in e for e in errs))
        self.assertTrue(any("source.s3_prefix" in e for e in errs))

    def test_complex_types(self):
        for t in ("array<struct<sku:string,qty:int>>", "map<string,string>", "struct<a:int,b:array<string>>"):
            self.assertTrue(ddl.valid_type(t), t)
        for t in ("array<", "struct<a:int", "decimal(1)", "string; drop", "varchar"):
            self.assertFalse(ddl.valid_type(t), t)


class Generation(unittest.TestCase):
    def test_raw_csv_keeps_dates_as_strings(self):
        sql = ddl.raw_ddl(GOOD, "bkt")
        self.assertIn("CREATE EXTERNAL TABLE IF NOT EXISTS db.raw_orders_daily", sql)
        self.assertIn("order_date string", sql)
        self.assertIn("amount decimal(10,2)", sql)
        self.assertIn("'skip.header.line.count'='1'", sql)
        self.assertIn("LOCATION 's3://bkt/raw/orders_daily/'", sql)
        self.assertIn("'storage.location.template'='s3://bkt/raw/orders_daily/dt=${dt}/'", sql)
        self.assertIn("'projection.dt.range'='2026-01-01,NOW'", sql)

    def test_raw_json_and_parquet(self):
        p = variant()
        p["schema"] = {**GOOD["schema"], "format": "json"}
        sql = ddl.raw_ddl(p, "bkt")
        self.assertIn("JsonSerDe", sql)
        self.assertNotIn("skip.header", sql)
        p["schema"] = {**GOOD["schema"], "format": "parquet"}
        sql = ddl.raw_ddl(p, "bkt")
        self.assertIn("STORED AS PARQUET", sql)
        self.assertIn("order_date date", sql)  # parquet keeps real types

    def test_iceberg(self):
        sql = ddl.iceberg_ddl(GOOD, "bkt")
        self.assertIn("CREATE TABLE IF NOT EXISTS db.orders_iceberg", sql)
        self.assertIn("order_date date", sql)
        self.assertIn("PARTITIONED BY (month(order_date))", sql)
        self.assertIn("LOCATION 's3://bkt/iceberg/orders_iceberg/'", sql)
        self.assertIn("'table_type'='ICEBERG'", sql)

    def test_no_partition_clause_when_unset(self):
        p = variant()
        p["schema"] = {**GOOD["schema"], "partition_by": []}
        self.assertNotIn("PARTITIONED BY (month", ddl.iceberg_ddl(p, "bkt"))

    def test_repo_pipelines_are_valid(self):
        pipelines = lint_pipelines.load()
        self.assertEqual(ddl.validate_pipelines(pipelines), [])
        for name, p in pipelines.items():
            self.assertIn("CREATE", ddl.raw_ddl(p, "b"), name)


class Drift(unittest.TestCase):
    def test_add_only(self):
        desired = [("a", "bigint"), ("b", "string"), ("c", "double")]
        existing = [("a", "bigint"), ("b", "string")]
        to_add, problems = ddl.diff_columns(desired, existing)
        self.assertEqual(to_add, [("c", "double")])
        self.assertEqual(problems, [])
        self.assertEqual(ddl.add_columns_sql("db.t", to_add), "ALTER TABLE db.t ADD COLUMNS (c double)")

    def test_removed_and_retyped_are_problems(self):
        to_add, problems = ddl.diff_columns([("a", "string")], [("a", "bigint"), ("gone", "string")])
        self.assertEqual(to_add, [])
        self.assertEqual(len(problems), 2)

    def test_type_normalisation(self):
        to_add, problems = ddl.diff_columns([("a", "int"), ("d", "decimal(10, 2)")], [("A", "integer"), ("d", "decimal(10,2)")])
        self.assertEqual((to_add, problems), ([], []))


if __name__ == "__main__":
    unittest.main()
