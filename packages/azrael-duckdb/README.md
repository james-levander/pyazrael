# pyazrael-duckdb

DuckDB + Parquet storage backend and CSV config loader for
[Azrael](https://github.com/james-levander/pyazrael).

This backend runs an in-memory DuckDB query engine and persists every table as
an individual Parquet file (`<table>.parquet` plus a `manifest.json`) in the
target directory.

## Installation

```bash
pip install "pyazrael-cli[duckdb]"
# or standalone:
pip install pyazrael-duckdb
```

## Usage

Pass `--storage duckdb` and point `--db-path` to an output directory:

```bash
azrael stage --config-dir config --storage duckdb --db-path output/azrael-duckdb --recreate-db
azrael treat --approved-csv output/for_custodian_review.csv --stage-run-id <printed-id> --storage duckdb --db-path output/azrael-duckdb --approve-all
```

## Cloud Archive Workflow (S3 + AWS Glue + Athena)

Because `pyazrael-duckdb` writes standard Parquet files (`TreatedTarget.parquet`,
`TreatmentSummary.parquet`, `ConfigEntryHistory.parquet`, etc.), you can sync
the output directory to Amazon S3 for serverless auditing and compliance
reporting:

```bash
# 1. Sync the Parquet store to Amazon S3 after a run
aws s3 sync output/azrael-duckdb s3://my-retention-audit-bucket/azrael/

# 2. Catalog the Parquet files with an AWS Glue Crawler
aws glue start-crawler --name azrael-retention-crawler
```

Once crawled, you can query your treatment ledger and audit trail directly in
**Amazon Athena** (or convert the tables to Apache Iceberg downstream):

```sql
SELECT
    tt.RealmID,
    tt.TargetID,
    tt.TargetName,
    ts.CollectionID,
    ts.TreatmentDate,
    ts.NumberOfRecords
FROM azrael_audit.treatedtarget tt
JOIN azrael_audit.treatmentsummary ts
    ON tt.TreatedTargetID = ts.TreatedTargetID
ORDER BY ts.TreatmentDate DESC;
```

*(Tip: Organize each table into its own prefix—e.g., `s3://bucket/azrael/TreatedTarget/TreatedTarget.parquet`—if you want an AWS Glue Crawler to automatically infer separate Athena tables per Parquet file.)*

See the [root README](https://github.com/james-levander/pyazrael) for full
documentation.
