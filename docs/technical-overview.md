# Azrael Technical Overview

A developer-oriented introduction to the Azrael codebase: how the pieces fit
together, where the extension points are, and what the data model looks like.
For the business context, process, and requirements (BR-01 … BR-18) see
[business-requirements.md](business-requirements.md); for user-facing
instructions see the [README](../README.md).

## 1. What Azrael is, technically

Azrael is a privacy-focused data retention and treatment rule engine. It
ingests minimal event metadata from source systems, evaluates retention rules
to find eligible targets, stages candidate records for custodian review, and
executes approved treatments (purge, de-identify, external handoff) through
pluggable providers — recording an idempotent audit ledger of what was treated.

Design constraints that shape the codebase:

- **Domain-agnostic core.** `pyazrael-core` contains no jurisdiction names,
  event catalogues, or ID heuristics. All domain knowledge lives in plugins
  (rule sets and providers) and config CSVs.
- **Two seams only.** The pipeline talks to the outside world exclusively
  through the `AzraelStore` protocol (persistence) and the provider registries
  (source-system access). It never touches a connection, driver, filesystem,
  or serialisation format itself.
- **Backend-agnostic CLI.** SQLite and DuckDB/Parquet backends expose the same
  store surface and config functions, so `pyazrael-cli` is backend-agnostic
  once a store exists.

## 2. Repository layout

A [uv](https://docs.astral.sh/uv/) workspace monorepo (Python 3.12+):

| Package | PyPI name | Contents |
| :--- | :--- | :--- |
| `packages/azrael-core` | `pyazrael-core` | Domain models, rule engine, pipeline, provider protocols/registries, `AzraelStore` protocol, config CSV helpers, custodian registry |
| `packages/azrael-sqlite` | `pyazrael-sqlite` | SQLite storage backend, `schema.sql`, config loader |
| `packages/azrael-duckdb` | `pyazrael-duckdb` | DuckDB/Parquet storage backend, `schema.sql`, config loader |
| `packages/azrael-cli` | `pyazrael-cli` | `azrael` command, CSV report exporters, bundled minimal-demo template |
| `examples/azrael-minimal-demo` | — | Documentation for the smallest complete plugin (two realms, four rules, eight providers) |

## 3. Architecture at a glance

```mermaid
flowchart TB
    subgraph PLUGIN["Your plugin package (pip / uv installed)"]
        direction LR
        ruleset["Rule sets<br/>entry point: azrael.rules"]
        p_event["Event providers<br/>azrael.providers.event"]
        p_candidate["Candidate providers<br/>azrael.providers.candidate"]
        p_header["Header providers<br/>azrael.providers.header"]
        p_treatment["Treatment providers<br/>azrael.providers.treatment"]
    end

    subgraph CLI["pyazrael-cli — the azrael command"]
        direction LR
        main["main.py<br/>stage / treat / run / custodians / init"]
        exporter["csv_exporter.py<br/>review and treatment reports"]
        backend_pick["backends.py<br/>--storage sqlite or duckdb"]
    end

    subgraph CORE["pyazrael-core — domain engine (backend-agnostic)"]
        direction LR
        pipeline["pipeline.py<br/>AzraelPipeline.stage() / .treat()"]
        rule_engine["rules.py<br/>Rule engine + eligibility resolution"]
        registry["providers.py<br/>protocols, registries, entry-point discovery"]
        store_proto["storage.py<br/>AzraelStore protocol"]
        models["models.py<br/>row shapes, contexts, normalisation"]
    end

    subgraph STORES["Storage backends (one per run)"]
        direction LR
        sqlite_store["pyazrael-sqlite<br/>SQLite store + schema.sql"]
        duckdb_store["pyazrael-duckdb<br/>DuckDB + Parquet store"]
    end

    config_files[("config/*.csv<br/>application_config, exclusions, AKA, UDFs")]
    source_systems["Source systems<br/>databases, APIs, archives"]
    database[("azrael.db or Parquet files<br/>state + audit ledger")]
    reports[("output/*.csv<br/>review and treatment reports")]

    config_files --> main
    main --> pipeline
    main --> exporter
    main --> backend_pick
    backend_pick --> sqlite_store
    backend_pick --> duckdb_store
    pipeline --> rule_engine
    pipeline --> registry
    pipeline --> store_proto
    pipeline --> models
    registry --> models
    store_proto -. "implemented by" .-> sqlite_store
    store_proto -. "implemented by" .-> duckdb_store
    ruleset -. "entry point" .-> rule_engine
    p_event -. "entry point" .-> registry
    p_candidate -. "entry point" .-> registry
    p_header -. "entry point" .-> registry
    p_treatment -. "entry point" .-> registry
    registry <--> source_systems
    sqlite_store --> database
    duckdb_store --> database
    exporter --> reports
```

How the pieces talk:

1. **Discovery.** `discover_all_providers()` (core `providers.py`) populates
   four registries from installed package entry points. The CLI's
   `load_rules()` resolves the `azrael.rules` entry point into a `list[Rule]`.
2. **Orchestration.** `AzraelPipeline` (core `pipeline.py`) owns ordering,
   per-script isolation, and row validation. It receives a store and rules at
   construction time, so a run can be scoped to one realm or a test fake
   without global mutation.
3. **Persistence.** The pipeline holds only the `AzraelStore` protocol. Both
   backends implement it against the same schema, and share config-loading
   logic via core `config_base.py` + `config_csv.py` + a `Dialect`
   abstraction for engine-specific SQL.
4. **Reporting.** The CLI (`csv_exporter.py`) turns pipeline results into the
   custodian review CSV and the treatment evidence CSVs.

## 4. Anatomy of a run

### Stage (`azrael stage`)

1. `store.clear_stage(realm_id)` — truncate the staging tables
   (`EventStage`, `CandidateStage`, `HeaderStage`) for the realm.
2. `_sync_events` — for every configured event script: call the event
   provider, validate rows, `store.save_events(...)`. One failing script never
   aborts the run; its name is reported in `failed_sync_scripts`.
3. Generate a `stage_run_id` (uuid4 hex) — printed by the CLI and stamped on
   every staged candidate row.
4. `_resolve_eligibility` — `determine_eligibility(...)` evaluates the rule
   table against all persisted events, applies exclusions and `TargetAka`
   linkage, and returns an `EligibilityResult` per target.
5. `_stage_candidates` — for every candidate script in the realm: call the
   candidate provider with the eligible target list, then
   `store.stage_candidates(...)` in one batch.
6. The CLI exports `output/for_custodian_review.csv` and prints the
   `stage_run_id`.

### Treat (`azrael treat --approved-csv <file> --stage-run-id <id>`)

1. The CLI reads the approved CSV into `(TargetID, CollectionID)` pairs
   (`--approve-all` bypasses the pair filter; a CSV without an `Approved`
   column is rejected unless `--approve-all` is given).
2. `store.get_staged_target_ids(realm_id, stage_run_id)` — only rows stamped
   with the current evaluation are eligible for treatment; a stale
   `stage_run_id` can never purge a previous run's candidates.
3. Filter staged targets down to the approved pairs.
4. `_fetch_header_rows` — the realm's header provider returns UDF rows.
   Targets with no header data are **never treated** (the evidence gate) and
   are reported as `not_treated_target_ids`.
5. `store.save_header_rows(...)` — persist `HeaderStage` **before** any
   treatment script runs, so the audit capture survives a later failure. A
   persistence failure here aborts treatment before anything is purged.
6. `_run_treatments` — run each collection's treatment script against its
   approved candidates, then `store.record_treatment_batch(...)` writes
   `TreatedTarget` + `TreatmentSummary` in a single transaction. Candidates
   with `TreatmentScript = None` (external/vendor purges) are recorded as
   treated without execution.
7. The CLI exports `treatment_header.csv` and `treatment_summary.csv`.

`azrael run` performs stage + treat in one pass (the CLI still requires an
approval CSV; direct library callers of `pipeline.run()` bypass that gate).

## 5. Data model (table level)

Both backends share the same schema
(`packages/azrael-sqlite/src/azrael/sqlite/sql/schema.sql` and
`packages/azrael-duckdb/src/azrael/duckdb/sql/schema.sql`).

```mermaid
erDiagram
    Realm |o--o{ Realm : "parent realm"
    Realm ||--o{ UserDefinedField : "defines UDF slots"
    Realm ||--o{ Repository : "groups"
    Realm ||--o{ TreatedTarget : "scopes evidence"
    Realm ||--o{ HeaderStage : "scopes header capture"
    RepositoryType ||--o{ Repository : "classifies"
    Repository |o--o{ Repository : "parent repository"
    Repository ||--o{ Collection : "contains"
    Repository ||--o{ CandidateStage : "stages records"
    CollectionType ||--o{ Collection : "classifies"
    Jurisdiction ||--o{ Collection : "regulates"
    Jurisdiction ||--o{ CandidateStage : "scopes"
    TreatmentType ||--o{ Collection : "prescribes treatment"
    Collection ||--o{ EventType : "defines event types"
    Collection ||--o{ CandidateStage : "stages records"
    Collection ||--o{ TreatmentSummary : "outcome per collection"
    EventType |o--o{ Target : "latest event type"
    EventType ||--o{ EventStage : "activity rows"
    Target ||--o{ EventStage : "activity"
    Target ||--o{ TargetAka : "alias (TargetID1)"
    Target ||--o{ TargetAka : "alias (TargetID2)"
    Target ||--o{ ExcludedTargets : "exclusion"
    Target ||--o{ TreatedTarget : "treated evidence"
    Target ||--o{ CandidateStage : "staged candidates"
    TreatedTarget ||--o{ TreatmentSummary : "outcomes"
```

Notes:

- **Configuration hierarchy:** `Realm → Repository → Collection`, with
  `Jurisdiction`, `CollectionType`, `TreatmentType`, and `RepositoryType` as
  lookup tables. `EventType` hangs off `Collection` and carries the event
  script name.
- **Identity:** `Target` is the subject (e.g. customer/account). `TargetAka` links
  related IDs (both directions are stored); `ExcludedTargets` bars a target
  for a cycle (e.g. Legal Hold).
- **Transient vs durable:** `EventStage`, `CandidateStage`, and `HeaderStage`
  are truncated every cycle. `Target`, `TreatedTarget`, `TargetAka`,
  `TreatmentSummary`, and `ConfigEntryHistory` persist.
- **Idempotency keys:** `TreatmentSummary` is `UNIQUE (TreatedTargetID,
  CollectionID)` and `TreatedTarget` is `UNIQUE (TargetID, RealmID)` — the
  ledger that guarantees destructive actions never run twice.
- `ConfigEntryHistory` is deliberately standalone (no foreign keys): it stores
  the loaded config row as JSON plus a SHA-256 hash (`EntryRowHash`) for
  duplicate detection and configuration audit (BR-15).
- `HeaderStage` intentionally has no FK to `Target`: it captures raw provider
  output, and durability outranks referential strictness there.

## 6. Extension points: providers and rules

Everything domain-specific plugs in through **entry points**. A plugin is any
installed Python package that advertises them in its `pyproject.toml`:

| Entry-point group | Interface (core `providers.py`) | Method | When it runs |
| :--- | :--- | :--- | :--- |
| `azrael.rules` | `list[Rule]` (core `rules.py`) | — | Stage: eligibility evaluation |
| `azrael.providers.event` | `EventProvider` | `fetch(script_name, context=None) -> list[EventRow]` | Stage: event sync |
| `azrael.providers.candidate` | `CandidateProvider` | `fetch(script_name, eligible_targets, context=None) -> list[CandidateRow]` | Stage: candidate discovery |
| `azrael.providers.header` | `HeaderProvider` | `fetch(script_name, treated_targets) -> list[HeaderRow]` | Treat: pre-purge evidence capture |
| `azrael.providers.treatment` | `TreatmentProvider` | `execute(script_name, candidates) -> list[TreatmentResult]` | Treat: the destructive action |

An entry point may resolve to a provider class directly, or to a module
exposing a `Provider` attribute. The registry validates that the class
implements the protocol's methods at registration time, and rejects duplicate
script names.

**Script names are the join key.** Config CSV columns (`RealmHeaderScript`,
`TargetEventScript`, `TreatmentCandidateScript`, `TreatmentScript`) name the
entry point the pipeline should resolve. If a config row references
`purge_invoices`, your plugin must register a treatment provider under
exactly that name.

### Provider example

From the bundled minimal template
(`packages/azrael-cli/src/azrael/templates/minimal/providers/billing.py`):

```python
class LastInvoiceDateProvider:
    def fetch(
        self, script_name: str, context: EventContext | None = None
    ) -> list[EventRow]:
        return [
            {
                "TargetID": target_id,
                "Name": name,
                "SourceOfCollection": "invoicing.last_invoice",
                "SourceCollectionKey": f"{target_id}-last-invoice",
                "SourceCollectionDate": last_invoice,
                "QueryDate": QUERY_DATE,
            }
            ...
        ]
```

Registered in `pyproject.toml`:

```toml
[project.entry-points."azrael.providers.event"]
"find_last_invoice_date" = "src.providers.billing:LastInvoiceDateProvider"
```

### Rule example

From `packages/azrael-cli/src/azrael/templates/minimal/rules/billing.py`:

```python
Rule(
    name="invoice_older_than_7_years",
    outcome="ELIGIBLE",
    reason="Invoice record is older than 7 years",
    matches=lambda event: (
        event.EventTypeName == "last_invoice_date"
        and has_valid_dates(event)
        and is_more_than_years_ago(event, RETENTION_YEARS)
    ),
)
```

Rules receive only the fixed `TargetEvent` fields (`TargetID`, `Name`,
`JurisdictionID`, `EventTypeID`, `SourceOfCollection`,
`SourceCollectionKey`, `SourceCollectionDate`, `QueryDate`,
`JurisdictionName`, `EventTypeName`). **Data-minimisation contract:** any
extra fields a provider supplies are discarded before persistence, so
sensitive attributes never reach the rule engine unless you explicitly map
them into a `TargetEvent` field.

Outcome semantics (core `rules.py`):

- Only two outcomes exist: `ELIGIBLE` and `NOT_ELIGIBLE`.
- `NOT_ELIGIBLE` has priority 1 and `ELIGIBLE` priority 2 — the lowest
  priority number wins, so any matching `NOT_ELIGIBLE` rule blocks the target
  (fail-closed).
- Malformed dates, a rule that raises, an exclusion, or "no rule matched"
  all resolve to `NOT_ELIGIBLE` with an audit reason.
- `TargetAka` groups are evaluated transitively: if any member of a linked-ID
  group is excluded or not eligible, every eligible member of the group is
  downgraded to `NOT_ELIGIBLE`.

Multiple rule sets can be installed; select one with `--rule-set` (a single
installed rule set is auto-selected).

### Where to start

- Run `azrael init` in a fresh directory to scaffold the minimal demo plugin,
  then `pip install -e .` so its entry points register.
- Read [`examples/azrael-minimal-demo/README.md`](../examples/azrael-minimal-demo/README.md)
  for the full plugin contract walkthrough.

## 7. Storage backends

| | SQLite | DuckDB |
| :--- | :--- | :--- |
| Install | included by default | `pip install "pyazrael-cli[duckdb]"` |
| CLI flag | `--storage sqlite` (default) | `--storage duckdb` |
| Output | single database file (`output/azrael.db`) | Parquet files (`--db-path output/azrael-duckdb`) |
| Use case | local / single-node runs | cloud archive workflows (e.g. S3 + Glue crawler + Athena) |

Backends are imported lazily (`cli/backends.py`), so a missing backend only
fails when requested. Each backend provides:

- a `Store` implementing the `AzraelStore` protocol (core `storage.py`),
- a config module with `recreate_database`, `reload_*`, and `seed_*`
  functions (the CLI dispatches through `config_module(backend)`),
- the shared `schema.sql` and `seed_ref_data.sql`.

Engine-specific SQL differences are abstracted by the `Dialect`
(`core/dialect.py`); shared config reconciliation/versioning logic lives in
`core/config_base.py`.

## 8. Configuration CSVs

Loaded from `--config-dir` (default `config/`) during `sync_configuration`:

| File | Purpose |
| :--- | :--- |
| `application_config.csv` | The Realm → Repository → Collection hierarchy: types, CIID, custodian per (CIID, CollectionName), jurisdictions, treatment types, and the script names (`RealmHeaderScript`, `TargetEventScript`, `TreatmentCandidateScript`, `TreatmentScript`) |
| `user_defined_fields.csv` | Maps `UDF_01`–`UDF_10` to business field names per realm (header evidence) |
| `exclusion_config.csv` | Targets excluded from treatment (e.g. Legal Hold) with reason and responsible custodian |
| `also_known_as_config.csv` | `TargetID` alias pairs for identity linkage |
| `data_custodians.csv` | Derived custodian registry keyed on (CIID, CollectionName), exported/updated via `azrael custodians` |

`azrael init-config` writes starter templates for customization. Script names
in the templates are placeholders that match no plugin — edit them to match
your registered entry-point names.

## 9. Invariants to know before changing code

1. **`stage_run_id` gates treatment.** `treat()` requires the ID produced by
   the most recent `stage()`; staged rows are stamped with it, and only
   matching rows are ever treated. Never relax this — it is what stops a run
   from purging a stale evaluation's candidates.
2. **The ledger is idempotent.** `record_treatment_batch` writes header UDFs
   and `(TargetID, CollectionID)` ledger rows in one transaction; re-runs
   report `skipped_target_ids` instead of re-executing destructive actions.
3. **Evidence before destruction.** Header UDFs are captured to `HeaderStage`
   before any treatment script runs, and a target with no header data is never
   treated. A missing `RealmHeaderScript` aborts treatment outright.
4. **Fail closed.** Invalid dates, rule exceptions, exclusions, and missing
   rule matches all resolve to `NOT_ELIGIBLE`. Changes to rule evaluation
   must preserve this direction.
5. **Per-script isolation.** A failing provider script is reported
   (`failed_sync_scripts`, `failed_candidate_scripts`,
   `failed_treatment_scripts`) but never aborts the rest of the run.
6. **Staging is transient.** `clear_stage` truncates staging tables at the
   start of every cycle; `azrael flush-stage` clears residue before archiving
   or sharing a backup.
7. **The core stays domain-agnostic.** No jurisdiction names, event
   catalogues, or ID-shape heuristics in `pyazrael-core` — those belong in
   plugins and config.
8. **The pipeline knows only two seams.** New side effects go through
   `AzraelStore` or a provider protocol; do not add drivers, filesystem, or
   serialisation code to `pipeline.py`.

## 10. Development workflow

```bash
uv sync               # create the environment and install all workspace packages
make lint             # ruff check .
make test             # pytest
make check            # lint + test + demo
make demo-auto-run    # full stage/treat demo against a freshly scaffolded project
make build            # build wheels into dist/ for local testing
```

Quick loop for plugin work:

```bash
mkdir demo-project && cd demo-project
azrael init                 # scaffold the minimal demo template
pip install -e .            # register the template's entry points
azrael stage --config-dir config --recreate-db
azrael treat --approved-csv output/for_custodian_review.csv --stage-run-id <id> --approve-all
```

## 11. Where to look

| I want to… | Look at |
| :--- | :--- |
| Change eligibility semantics | `packages/azrael-core/src/azrael/core/rules.py` |
| Change stage/treat ordering or gating | `packages/azrael-core/src/azrael/core/pipeline.py` |
| Add or change a provider protocol | `packages/azrael-core/src/azrael/core/providers.py` |
| Add a storage operation | `packages/azrael-core/src/azrael/core/storage.py` (protocol), then both backends' `store.py` |
| Change the schema | `packages/azrael-sqlite/src/azrael/sqlite/sql/schema.sql` **and** `packages/azrael-duckdb/src/azrael/duckdb/sql/schema.sql` (keep them in sync) |
| Change CSV reports | `packages/azrael-cli/src/azrael/cli/csv_exporter.py` |
| Change CLI commands or flags | `packages/azrael-cli/src/azrael/cli/main.py` |
| Change config loading/validation | `packages/azrael-core/src/azrael/core/config_csv.py`, `config_base.py`, and each backend's `config.py` |
| Change the custodian registry | `packages/azrael-core/src/azrael/core/custodians.py` |
| See a complete working plugin | `packages/azrael-cli/src/azrael/templates/minimal/` (scaffolded via `azrael init`) |
| Understand the data model | `schema.sql` (both backends) and `packages/azrael-core/src/azrael/core/models.py` |