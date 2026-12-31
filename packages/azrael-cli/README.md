# pyazrael-cli

Command-line runner (`azrael`) and CSV report exporters for
[Azrael](https://github.com/james-levander/pyazrael).

## Installation

Requires Python 3.12+.

```bash
pip install pyazrael-cli
# or, for the DuckDB/Parquet backend:
pip install "pyazrael-cli[duckdb]"
```

SQLite is included by default. The optional `duckdb` extra writes state and
audit records as Parquet files for cloud archive workflows (such as Amazon S3,
AWS Glue, and Amazon Athena).

## Quickstart

```bash
# Scaffold the bundled minimal demo template and register its entry points
mkdir demo-project
cd demo-project
python -m venv .venv
source .venv/bin/activate
# Windows: .venv\Scripts\activate (cmd) or .\.venv\Scripts\Activate.ps1 (PowerShell)

pip install pyazrael-cli
# pip install "pyazrael-cli[duckdb]"

azrael init
pip install -e .

# Run staging and treatment
azrael stage --config-dir config --recreate-db
# duckdb: azrael stage --config-dir config --storage duckdb --db-path output/azrael-duckdb --recreate-db

azrael treat --approved-csv output/for_custodian_review.csv --stage-run-id <printed-id> --approve-all
# duckdb: azrael treat --storage duckdb --db-path output/azrael-duckdb --approved-csv output/for_custodian_review.csv --stage-run-id <printed-id> --approve-all
```

See the [root README](https://github.com/james-levander/pyazrael) for full
documentation.
