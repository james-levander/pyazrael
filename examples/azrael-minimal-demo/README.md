# Azrael Minimal Demo Plugin

The smallest complete Azrael plugin: two realms, two collections, two event
types, four rules, eight providers, and three mock customers. Its source is
bundled inside `pyazrael-cli` and scaffolded via `azrael init`; read this
README top to bottom in minutes to learn the plugin contract.

**Domain:** two demo realms — an invoice system and a CRM order system. In
each, customers whose most recent activity is older than 7 years are
eligible for purge, after custodian review.

## What a stock run shows

| Target | Last invoice | Outcome |
| --- | --- | --- |
| CUST-001 Acme Corp | 2015-03-10 | Eligible, staged, approved, **treated (purged)** |
| CUST-002 Globex | 2026-06-01 | **Not eligible** — invoice within 7 years, so it never reaches the review CSV |
| CUST-003 Initech | 2012-11-30 | Eligible, staged, approved, but **never treated**: it has no header UDF row, and the evidence gate refuses to purge a target with no audit capture |

## Try it in a fresh project (pip)

The new-user flow: a throwaway directory and a plain virtualenv. You only
need a clone of this repository to build the wheels; nothing else from the
repo is required at runtime.

1. Build the wheels from a clone of the pyazrael repository:

   ```bash
   cd pyazrael
   make build                                      # → dist/ at the repo root
   ```

   (`make build` wipes the root `dist/` first.)

2. Create a throwaway project and install the wheels:

   ```bash
   mkdir ~/azrael-practice && cd ~/azrael-practice
   python -m venv .venv
   source .venv/bin/activate
   pip install \
     /path/to/pyazrael/dist/pyazrael_cli-0.1.0-py3-none-any.whl \
     /path/to/pyazrael/dist/pyazrael_core-0.1.0-py3-none-any.whl \
     /path/to/pyazrael/dist/pyazrael_sqlite-0.1.0-py3-none-any.whl
   ```

   Pass every wheel in one command: the `pyazrael-*` distributions are not
   resolvable by name from PyPI for this exercise, so pip cannot fetch them
   for you. (The DuckDB wheel is optional; SQLite is the default backend.)

3. Scaffold the minimal demo template into your project:

   ```bash
   azrael init
   pip install -e .
   ```

   `azrael init` copies the bundled config CSVs into `config/` and the
   provider/rule Python files into `src/providers/` and `src/rules/`. The
   `pip install -e .` step is required: it registers the project's rules and
   providers as entry points, without which `azrael stage` finds no rule
   sets. Review and adapt the copied files to your project.

4. Run the pipeline:

   ```bash
   # Stage: ingest mock data, evaluate rules, export the review CSV.
   azrael stage --config-dir config --recreate-db

   # Treat: purge the approved rows. The exported review CSV has no approval
   # column, so --approve-all is required here; in real use the custodian
   # adds an Approved (Y/N) column to mark sign-off per row.
   azrael treat --approved-csv output/for_custodian_review.csv \
     --stage-run-id <printed-id> --approve-all
   ```

   `stage` prints the `stage_run_id=...` line that `treat` needs. To do the
   whole cycle in one pass instead, use
   `azrael run --config-dir config --approved-csv output/for_custodian_review.csv --approve-all`
   right after a `stage --recreate-db` pass.

## Try it from a clone of this repository

Use the Makefile demo targets, which scaffold a fresh demo project and run
the pipeline against it:

```bash
make demo-stage    # Scaffold and run stage
make demo-auto-run # Scaffold and run full cycle (stage + treat)
```

The demo project is created in `output/demo-project/` and can be inspected
or re-run manually.

## The four pieces

1. **Rules** — the `src/rules/` package (created by `azrael init`) holds the
   `list[Rule]` built from `azrael.core.rules` primitives, one module per
   realm: `billing.py` (invoice activity) and `sales.py` (order activity),
   combined into `RULES` in `__init__.py`. For each event type, a record
   older than 7 years is `ELIGIBLE`, newer is explicitly `NOT_ELIGIBLE` so
   the run reports a reason instead of falling through to "no rule matched".
2. **Providers** — the `src/providers/` package (created by `azrael init`)
   implements the four protocols from `azrael.core.providers` for each realm:
   `billing.py` (invoice system) and `sales.py` (CRM system). Each realm
   wires event (activity dates), candidate (records belonging to eligible
   targets), header (audit UDFs captured before purge), and treatment (the
   purge itself) adapters. Rows are plain dicts; the pipeline backfills
   surrogate IDs from the resolved config context.
3. **Entry points** — when you build your own plugin package, you register
   the rule set under `azrael.rules` and each provider under its script name
   in `azrael.providers.event` / `.candidate` / `.header` / `.treatment` in
   your `pyproject.toml`. That registration is the only wiring: the CLI
   discovers everything at runtime. Note the script names are identifiers,
   not files on disk — the registry resolves them from entry-point metadata,
   and the provider classes are the implementation. These are the same values
   the `*Script` columns in `application_config.csv` reference.
4. **Config** — the `config/` directory (created by `azrael init`) contains
   the starter CSVs. `application_config.csv` is one row wiring realm →
   repository → collection → event and treatment scripts;
   `user_defined_fields.csv` names the UDF slots the header provider fills;
   `exclusion_config.csv` and `also_known_as_config.csv` are header-only
   here; populate them to model legal holds and alias links.

## Where to go next

- [Business requirements](../../docs/business-requirements.md): the full
  requirement set, domain model, and process overview.