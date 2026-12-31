.PHONY: demo-stage demo-treat demo-dryrun demo-auto-run demo-duckdb demo-init test lint check build

# Public distributions published to PyPI (mirrors .github/workflows/publish.yml).
PUBLISH_PACKAGES := pyazrael-core pyazrael-sqlite pyazrael-duckdb pyazrael-cli

# The minimal demo template is bundled inside pyazrael-cli and scaffolded
# into a working directory via `azrael init`.  The demo targets install the
# scaffolded project into the parent environment (so its entry points are
# registered) and run the pipeline against it.
VENV := $(CURDIR)/.venv
DEMO_DIR := output/demo-project

demo-init:
	rm -rf $(DEMO_DIR)
	mkdir -p $(DEMO_DIR)
	cd $(DEMO_DIR) && $(VENV)/bin/azrael init
	cd $(DEMO_DIR) && VIRTUAL_ENV=$(VENV) $(VENV)/bin/uv pip install -e .

demo-stage: demo-init
	cd $(DEMO_DIR) && $(VENV)/bin/azrael stage --config-dir config --recreate-db

demo-treat: demo-stage
	@stage_run_id="$$(cd $(DEMO_DIR) && $(VENV)/bin/azrael stage --config-dir config --recreate-db | sed -n 's/^stage_run_id=//p')"; \
	cd $(DEMO_DIR) && $(VENV)/bin/azrael treat --approved-csv output/for_custodian_review.csv --stage-run-id "$$stage_run_id" --approve-all

demo-dryrun: demo-init
	cd $(DEMO_DIR) && $(VENV)/bin/azrael stage --config-dir config --dryrun

demo-auto-run: demo-init
	cd $(DEMO_DIR) && $(VENV)/bin/azrael stage --config-dir config --recreate-db
	cd $(DEMO_DIR) && $(VENV)/bin/azrael run --config-dir config --approved-csv output/for_custodian_review.csv --approve-all

demo-duckdb: demo-init
	cd $(DEMO_DIR) && $(VENV)/bin/azrael stage --config-dir config --storage duckdb --db-path output/azrael-duckdb --recreate-db
	cd $(DEMO_DIR) && $(VENV)/bin/azrael run --config-dir config --storage duckdb --db-path output/azrael-duckdb --approved-csv output/for_custodian_review.csv --approve-all

test:
	uv run pytest

lint:
	uv run ruff check .

check: lint test demo-auto-run

# Build sdist + wheel for every public distribution into dist/ (local
# verification of what the publish workflow uploads on a version tag).
build:
	rm -rf dist
	for pkg in $(PUBLISH_PACKAGES); do uv build --package $$pkg --out-dir dist; done