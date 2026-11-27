# athena-table-provisioner

Creates the Athena database plus **raw (external)** and **Apache Iceberg** tables from one YAML file per dataset.
Runs from GitHub Actions or your laptop. No Terraform, no ingest pipeline.

## Add a table
1. Copy `pipelines/orders.yaml` to `pipelines/<dataset>.yaml` and edit `owner`, `target_table`, `schema`, `source`.
   (`checks` and `merge_sql` are required by the spec format but are only used by a loader, not by table creation.)
2. `python scripts/lint_pipelines.py --print-ddl` shows the exact DDL.
3. Open a PR -> dry run lists what would be created. Merge -> dev, then prod after approval.

## Rules
`CREATE ... IF NOT EXISTS` and `ADD COLUMNS` only. A dropped/retyped column or changed partitioning fails the run
with a clear message (needs a deliberate migration). Types: see `scripts/ddl.py`.

## Run locally
```bash
pip install -r requirements.txt
export DATABASE=curated_dev DATA_BUCKET=my-data-bucket WORKGROUP=primary AWS_REGION=ap-southeast-2
python scripts/provision_tables.py --dry-run
python scripts/provision_tables.py                       # apply
python scripts/provision_tables.py --pipeline orders     # one dataset
```
Needs permissions: athena:StartQueryExecution/GetQueryExecution, glue:GetDatabase/GetTable/CreateDatabase/CreateTable/UpdateTable,
S3 read/write on the data bucket and the workgroup's result location.

## GitHub Actions setup (`.github/workflows/tables.yml`)
Repo variables: `AWS_REGION`, `AWS_PLAN_ROLE_ARN_DEV` (read-only role, used for PR dry runs),
`DATABASE_DEV`, `DATA_BUCKET_DEV`, `WORKGROUP_DEV`, and the same three with `_PROD`.
Environment variable `AWS_APPLY_ROLE_ARN` on the `dev` and `prod` GitHub Environments (OIDC roles); add required reviewers on `prod`.
Enable branch protection on `main` (require PR review + the `check` job).

Status: unit-tested (27 tests); not yet run against live AWS - try one dataset in dev first.
