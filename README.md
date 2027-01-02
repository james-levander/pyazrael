# Azrael

Azrael is a privacy-focused data retention and treatment rule engine. Instead of
copying full source records, it ingests only the minimum metadata needed to
drive your retention rules—determining when key events occurred and identifying
which records are candidates for treatment. It then stages candidates for
human (custodian) review, executes approved treatments via pluggable providers,
and persists only the audit evidence you choose to retain to record what was
treated and when.

See the [Business Requirements](docs/business-requirements.md) document for the
full requirement set, domain model, and process overview — Section 5 maps the
domain hierarchy onto a physical-archive analogy (locked rooms, filing cabinets,
drawers) if a mental model helps — and the [Technical Overview](docs/technical-overview.md)
for the architecture, repository layout, and data model.

The tool, its CLI (`azrael`), and its documentation are called Azrael; the
repository and PyPI distributions use the `pyazrael-*` name prefix.

[![CI](https://github.com/james-levander/pyazrael/actions/workflows/ci.yml/badge.svg)](https://github.com/james-levander/pyazrael/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/pyazrael-core)](https://pypi.org/project/pyazrael-core/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

## How Azrael works

**Prerequisites**

Before Azrael can run, the Data Owner must map the data landscape and make the key decisions:

- A **Realm** is a broad business area (e.g. Billing, Sales), so identify which Realms your data relates to.
- Each Realm contains one or more **Repositories** — the systems that hold the data — so identify the Repositories in scope for each Realm.
- Each Repository contains one or more **Collections** — groups of like records that share one retention rule — so identify the Collections within each Repository. Since each Collection can have only one **Data Custodian** acting on behalf of the Data Owner, you may want to model Collections around each Data Owner's scope.
- Each Collection holds data about one or more **Targets** — the customers, accounts, or entities the records belong to — so identify the Targets each Collection covers.
- Determine the **Rules** that decide eligibility for treatment — the retention period and jurisdiction applied to each Collection.
- Identify the authoritative **Event** sources that supply the activity data the Rules need (e.g. last order date, account closure date).
- Name the **Data Custodian** accountable for reviewing candidates and executing treatment in each Collection.
- Decide the **Treatment** applied to each Collection — purge or de-identify based on the approved method.

**How data gets selected for treatment**

- Targets generate **Events** — notable activity such as a last order, last invoice, or account closure.
- Approved **Rules** examine that activity to decide which Targets are **Candidates** — their records have passed their retention period.
- Candidates are listed in a review report for a person to check; only those signed off by the Data Owner proceed.
- Approved Candidates are **Treated** — their records are purged or de-identified based on the approved method.

**What gets recorded**

- Every treatment leaves a permanent **TreatmentHeader** — the key facts captured before the data is removed.
- Each header carries a permanent **TreatmentSummary** — the detail of what was treated, how much, and when.
- Together they form the enduring audit trail: proof of what was done, and when.

## Why Azrael?

Azrael addresses data retention and disposal in the awkward gap between simple scripting and heavyweight enterprise governance platforms:

- **Provides the core framework:** Orchestrates the end-to-end process
  and captures an enduring audit record of each treatment. Just configure
  and implement the required event, candidate, treatment, and header logic for each of the repositories that you need to manage.
- **Not just for database assets:** The logic in the pluggable providers
  can apply to structured or unstructured data. You can easily implement
  logic to look at file metadata and treat files in file systems.
- **Helps manage retention in vendor systems:** Send requests to external
  vendors to treat data and then record the treatment summary.
- **Flexible approval gates (manual or automated):** Separating `stage`
  (exporting `for_custodian_review.csv`) from `treat` (requiring explicit
  custodian sign-off before running destructive scripts) mirrors real
  compliance workflows—while `azrael run --approve-all` lets you automate
  both stages in a single pass when a data owner has pre-approved standing
  rules (such as automatically purging routine monthly batches once they
  pass a set age).
- **Idempotent audit ledger:** Every treated `(TargetID, CollectionID)` pair
  is recorded in a durable ledger (`TreatmentSummary`), guaranteeing that
  re-runs never execute destructive actions twice.
- **Zero-infrastructure portability:** Runs anywhere Python runs using SQLite
  or DuckDB/Parquet—no database servers, SaaS vendor lock-in, or bespoke glue
  frameworks required.

## Packages

This repository is a [uv](https://docs.astral.sh/uv/) workspace monorepo:

| Package | PyPI | Description |
| --- | --- | --- |
| `pyazrael-core` | [![PyPI](https://img.shields.io/pypi/v/pyazrael-core)](https://pypi.org/project/pyazrael-core/) | Core domain models, rule engine, and pipeline |
| `pyazrael-sqlite` | [![PyPI](https://img.shields.io/pypi/v/pyazrael-sqlite)](https://pypi.org/project/pyazrael-sqlite/) | SQLite storage backend and CSV config loader |
| `pyazrael-duckdb` | [![PyPI](https://img.shields.io/pypi/v/pyazrael-duckdb)](https://pypi.org/project/pyazrael-duckdb/) | DuckDB + Parquet storage backend and CSV config loader |
| `pyazrael-cli` | [![PyPI](https://img.shields.io/pypi/v/pyazrael-cli)](https://pypi.org/project/pyazrael-cli/) | Command-line runner (`azrael`) and CSV report exporters |

An example plugin is documented under `examples/` (not published to PyPI):

- [`examples/azrael-minimal-demo`](examples/azrael-minimal-demo/README.md) — documentation for the smallest complete
  plugin (two realms, four rules, eight providers); start here to learn the
  plugin contract. The template files are bundled inside `pyazrael-cli` and
  scaffolded via `azrael init`.

## Installation

Requires Python 3.12+.

```bash
pip install pyazrael-cli
# or, for the DuckDB/Parquet backend:
pip install "pyazrael-cli[duckdb]"
```

SQLite is included by default for local or single-node runs. The optional
`duckdb` extra (`--storage duckdb`) writes state and audit records as Parquet
files—designed for cloud archive workflows (such as Amazon S3) where an AWS
Glue Crawler can catalog the Parquet output for viewing in Amazon Athena.

## Quickstart

The minimal demo template is bundled inside `pyazrael-cli` and scaffolded
into a working directory via `azrael init`:

```bash
# 1. Create a project directory and activate a virtual environment
mkdir demo-project
cd demo-project
python -m venv .venv
source .venv/bin/activate
# Windows: .venv\Scripts\activate (cmd) or .\.venv\Scripts\Activate.ps1 (PowerShell)

# 2. Install the Azrael CLI
pip install pyazrael-cli
# duckdb: pip install "pyazrael-cli[duckdb]"

# 3. Scaffold the bundled minimal demo template and register its entry points
azrael init
pip install -e .

# 4. Ingest mock data, evaluate rules, and export the custodian review CSV
azrael stage --config-dir config --recreate-db
# duckdb: azrael stage --config-dir config --storage duckdb --db-path output/azrael-duckdb --recreate-db

# 5. Execute treatments for custodian-approved rows. The exported review CSV has
# no approval column, so --approve-all is required to treat every row; in real
# use the custodian adds an Approved column (Y/N) to mark sign-off per row.
azrael treat --approved-csv output/for_custodian_review.csv --stage-run-id <printed-id> --approve-all
# duckdb: azrael treat --storage duckdb --db-path output/azrael-duckdb --approved-csv output/for_custodian_review.csv --stage-run-id <printed-id> --approve-all
```

Or run the full cycle in one pass:

```bash
azrael run --config-dir config --approved-csv output/for_custodian_review.csv --approve-all
# duckdb: azrael run --storage duckdb --db-path output/azrael-duckdb --config-dir config --approved-csv output/for_custodian_review.csv --approve-all
```

### Starting from blank config CSVs

If you already have your own plugin registered and only need starter CSV
templates in `./config`:

```bash
azrael init-config
```

The `init-config` template uses placeholder script names (e.g.
`find_last_activity_date`) that match no plugin. Edit them to match the script
names your plugin registers under the `azrael.providers.*` entry points.

## CLI

- `azrael stage` — ingest events, evaluate rules, stage candidates, export the custodian review CSV
- `azrael treat` — execute treatment for staged, custodian-approved candidates
- `azrael run` — stage + treat in a single automated pass
- `azrael flush-stage` — truncate the staging tables (`EventStage`, `CandidateStage`, `HeaderStage`) for a realm
- `azrael custodians` — export or update the data custodian registry (`data_custodians.csv`)
- `azrael init` — copy the minimal demo template files into the current directory
- `azrael init-config` — write starter config CSVs into a directory for customization

Running `azrael` with no subcommand defaults to `run`. Run `azrael --help`
(or `azrael <command> --help`) for all options.

`stage`, `treat`, `run`, and `custodians update` also accept `--dryrun`:
validate the configuration CSVs, provider wiring, and rules without
executing treatments or modifying the database.

## Extending Azrael

Plugins are discovered via entry points:

- `azrael.rules` — rule sets (eligibility logic)
- `azrael.providers.header` / `.event` / `.candidate` / `.treatment` — data providers

Multiple rule sets can be installed side by side; select one per run with
`--rule-set` on `stage` or `run` (a single installed rule set is
auto-selected).

**Data-minimization contract:** rules receive only the fixed `TargetEvent`
fields (`TargetID`, `Name`, `JurisdictionID`, `EventTypeID`,
`SourceOfCollection`, `SourceCollectionKey`, `SourceCollectionDate`,
`QueryDate`, `JurisdictionName`, `EventTypeName`). Any extra fields a provider
supplies are discarded before persistence, so sensitive attributes (e.g. date
of birth) never reach the rule engine or the database unless you explicitly
map them into a `TargetEvent` field.

Start with the minimal demo template (run `azrael init` in a fresh directory),
see [`examples/azrael-minimal-demo`](examples/azrael-minimal-demo/README.md)
for documentation on the plugin contract, or read the
[Technical Overview](docs/technical-overview.md) for the architecture and
extension points.

## Development

```bash
uv sync             # create the environment and install all workspace packages
make build          # build wheels into dist/ for local testing
make test           # run the test suite
make lint           # run ruff
make check          # lint + test + demo
make demo-auto-run  # full stage/treat demo (scaffolds a fresh demo project)
```

## Security & Data Safety

Because Azrael executes custom treatment providers that permanently purge or de-identify records, follow safe rollout practices when configuring new rules:

- **Dry-run with `stage` first:** Always run `azrael stage` and inspect the generated `output/for_custodian_review.csv` before running `azrael treat` or enabling `--approve-all` in production.
- **Validate with `--dryrun`:** `azrael stage --dryrun` (also on `treat`, `run`, and `custodians update`) checks the configuration CSVs, provider wiring, and rules without executing treatments or writing rows—safe to run against production configuration.
- **Ledger protection on `run --recreate-db`:** Azrael refuses `--recreate-db` with `run` unless you also pass `--yes`: that combination drops the treatment ledger (`TreatedTarget`/`TreatmentSummary`) and re-executes destructive treatments in the same invocation. Use `azrael stage --recreate-db` followed by `azrael treat` to keep the ledger intact.
- **Verify treatment scripts:** Custom `azrael.providers.treatment` entry points execute with the permissions of the calling user—validate inputs and test against non-production data before automating schedules.
- **Protect audit state:** Keep your SQLite database or DuckDB/Parquet output directory backed up and access-controlled, as `TreatmentSummary` acts as the idempotency ledger preventing duplicate treatments. Note that the same directory also holds transient staging rows (`EventStage`, `CandidateStage`, `HeaderStage`) from the most recent run and persistent identity/audit tables (`Target`, `TreatedTarget`, `TargetAka`) beyond the ledger; use `azrael flush-stage` to clear staging residue before archiving or sharing a backup.

## Maintenance & Scope

- **Support & Response Times:** Issues are reviewed periodically when time permits. There is no SLA or dedicated support.
- **Project Scope:** The goal is to stay small, fast, and dependency-light. Requests for heavy cloud integrations, enterprise database connectors, or custom pipeline orchestration are generally out of scope—feel free to fork the repository if you need custom extensions.
- **Pull Requests & Contributions:** This repository is not accepting external pull requests, and unsolicited PRs will be closed without review. Bug reports with minimal, reproducible examples are welcome via GitHub Issues.

## License

Apache License 2.0 — see [LICENSE](LICENSE).