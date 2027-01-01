SHELL := /bin/bash

.PHONY: demo-stage demo-treat demo-dryrun demo-auto-run demo-duckdb demo-init test lint check build tags pre-release release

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

# List version tags, most recent first.
tags:
	@git tag -l 'v*' --sort=-creatordate

# Release tagging helpers.  The tag is placed on the current commit; if that
# commit already carries a tag, an empty "Release <tag>" commit is created
# first so every tag is the only one on its commit (setuptools-scm cannot
# disambiguate several tags pointing at the same commit).
#
#   make pre-release TAG=v0.3.0rc1  pre-release tag (publishes to TestPyPI)
#   make release TAG=v0.3.0         final release tag (also publishes to PyPI)
define release_body
	set -euo pipefail; \
	branch=$$(git rev-parse --abbrev-ref HEAD); \
	if [ "$$branch" != "main" ]; then echo "must run on main (current: $$branch)" >&2; exit 1; fi; \
	if ! git diff --quiet || ! git diff --cached --quiet; then echo "commit or stash your changes first" >&2; exit 1; fi; \
	git pull --ff-only origin main >/dev/null; \
	if git rev-parse -q --verify "refs/tags/$(TAG)" >/dev/null || git ls-remote --tags origin | grep -q "refs/tags/$(TAG)$$"; then \
		echo "tag $(TAG) already exists locally or on origin" >&2; exit 1; \
	fi; \
	if [ -n "$$(git tag --points-at HEAD)" ]; then \
		git commit --allow-empty -m "Release $(TAG)"; \
	fi; \
	git tag "$(TAG)"; \
	git push origin main; \
	git push origin "$(TAG)"; \
	echo "pushed $(TAG); the publish workflow will run"
endef

pre-release:
	@if [ -z "$(TAG)" ] || ! [[ "$(TAG)" =~ ^v[0-9]+\.[0-9]+\.[0-9]+rc[0-9]+$$ ]]; then \
		echo "usage: make pre-release TAG=v0.3.0rc1" >&2; exit 1; \
	fi
	@$(release_body)

release:
	@if [ -z "$(TAG)" ]; then echo "usage: make release TAG=v0.3.0" >&2; exit 1; fi; \
	case "$(TAG)" in v*[a-zA-Z]*) echo "release expects a final version like v0.3.0; use 'make pre-release TAG=...' for pre-releases" >&2; exit 1;; v*) ;; *) echo "usage: make release TAG=v0.3.0" >&2; exit 1;; esac
	@$(release_body)