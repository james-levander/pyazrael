"""Shared fixtures and helpers for the Azrael test suite.

The store owns its connection factory, so tests can no longer share one module
level connection. These fixtures provide an initialised store plus a small entity
factory that builds FK-satisfying Realm/Repository/Collection/EventType chains
without making every test manage connections or hardcode seed IDs.

Alongside the fixtures this module also owns the pieces every test module used to
redefine: the reference config paths, the store builders that
seed config-driven tables from CSVs, and the candidate-row builder.

Both the SQLite and DuckDB+Parquet backends are supported: pass a
``config`` module and ``upsert_fn`` to :class:`EntityFactory` (or use the
``duckdb_store`` / ``duckdb_entities`` fixtures) to exercise the DuckDB
backend through the same helper surface.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from azrael.core.providers import (
    candidate_registry,
    event_registry,
    header_registry,
    treatment_registry,
)
from azrael.sqlite import config as _sqlite_config
from azrael.sqlite.config import (
    recreate_database,
)
from azrael.sqlite.store import SqliteAzraelStore, upsert_target_id_name
from fixtures.synthetic_providers import (
    FIND_CANDIDATE_SYNTH_ACTIVITY,
    FIND_CANDIDATE_SYNTH_REFERENCE,
    FIND_LAST_EVENT_SYNTH,
    FIND_SYNTH_HEADER,
    PURGE_SYNTH_ACTIVITY,
    SyntheticCandidateProvider,
    SyntheticEventProvider,
    SyntheticHeaderProvider,
    SyntheticTreatmentProvider,
)
from fixtures.synthetic_rules import SAMPLE_RULES

# ----------------------------------------------------------------------
# Reference config
# ----------------------------------------------------------------------

REFERENCE_CONFIG_DIR = Path(__file__).resolve().parent / "fixtures" / "reference_config"

APP_CONFIG_CSV = REFERENCE_CONFIG_DIR / "application_config.csv"
UDF_CSV = REFERENCE_CONFIG_DIR / "user_defined_fields.csv"
EXCLUDES_CSV = REFERENCE_CONFIG_DIR / "exclusion_config.csv"
AKA_CSV = REFERENCE_CONFIG_DIR / "also_known_as_config.csv"

REFERENCE_ROWS = (
    ("repository_type", "RepositoryType", "RepositoryTypeID", "RepositoryTypeName", "SOR"),
    (
        "collection_type",
        "CollectionType",
        "CollectionTypeID",
        "CollectionTypeName",
        "Master Data",
    ),
    ("jurisdiction", "Jurisdiction", "JurisdictionID", "JurisdictionName", "AU"),
    ("treatment_type", "TreatmentType", "TreatmentTypeID", "TreatmentTypeName", "Purge"),
)


@dataclass(frozen=True)
class EventChain:
    """IDs of one Realm/Repository/Collection/EventType chain."""

    realm_id: int
    repository_id: int
    collection_id: int
    event_type_id: int
    jurisdiction_id: int


@dataclass(frozen=True)
class ReferenceIds:
    """IDs of the packaged reference rows, resolved by name."""

    repository_type: int
    collection_type: int
    jurisdiction: int
    treatment_type: int


# ----------------------------------------------------------------------
# Store builders
# ----------------------------------------------------------------------


def build_store(tmp_path: Path, name: str = "azrael.sqlite3") -> SqliteAzraelStore:
    """A store bound to ``tmp_path``; the caller decides whether to initialise."""
    return SqliteAzraelStore(tmp_path / name)


def synced_store(
    tmp_path: Path,
    name: str = "synced.sqlite3",
    app_config_csv: Path = APP_CONFIG_CSV,
    udf_csv: Path = UDF_CSV,
    excludes_csv: Path | None = None,
    aka_csv: Path | None = None,
) -> SqliteAzraelStore:
    """A store whose schema and config-driven tables are populated from the CSVs."""
    store = build_store(tmp_path, name)
    recreate_database(
        store,
        app_config_csv=app_config_csv,
        udf_csv=udf_csv,
        excludes_csv=EXCLUDES_CSV if excludes_csv is None else excludes_csv,
        aka_csv=AKA_CSV if aka_csv is None else aka_csv,
    )
    return store


def build_duckdb_store(tmp_path: Path, name: str = "azrael.duckdb") -> Any:
    """A DuckDB+Parquet store bound to ``tmp_path``; caller decides whether to initialise."""
    from azrael.duckdb.store import DuckDbParquetStore

    return DuckDbParquetStore(tmp_path / name)


def synced_duckdb_store(
    tmp_path: Path,
    name: str = "synced.duckdb",
    app_config_csv: Path = APP_CONFIG_CSV,
    udf_csv: Path = UDF_CSV,
    excludes_csv: Path | None = None,
    aka_csv: Path | None = None,
) -> Any:
    """A DuckDB store whose schema and config-driven tables are populated from CSVs."""
    from azrael.duckdb.config import recreate_database as duckdb_recreate_database

    store = build_duckdb_store(tmp_path, name)
    duckdb_recreate_database(
        store,
        app_config_csv=app_config_csv,
        udf_csv=udf_csv,
        excludes_csv=EXCLUDES_CSV if excludes_csv is None else excludes_csv,
        aka_csv=AKA_CSV if aka_csv is None else aka_csv,
    )
    return store


@pytest.fixture
def store(tmp_path: Path) -> SqliteAzraelStore:
    """An initialised store over a temporary database file."""
    store = build_store(tmp_path)
    store.initialise()
    return store


@pytest.fixture
def duckdb_store(tmp_path: Path) -> Any:
    """An initialised DuckDB+Parquet store over a temporary data directory."""
    store = build_duckdb_store(tmp_path)
    store.initialise()
    return store


class EntityFactory:
    """Build FK-satisfying entities through the package's own helpers."""

    def __init__(
        self,
        store: Any,
        config: Any = None,
        upsert_fn: Callable[..., None] | None = None,
    ) -> None:
        self.store = store
        self._config = config if config is not None else _sqlite_config
        self._upsert = (
            upsert_fn if upsert_fn is not None else upsert_target_id_name
        )

    # ------------------------------------------------------------------
    # Reference data
    # ------------------------------------------------------------------

    def reference_ids(self) -> ReferenceIds:
        """Resolve the packaged reference rows by their seeded names."""
        with self.store.connect() as conn:
            values = {
                key: _require_one(conn, table, id_column, name_column, name)
                for key, table, id_column, name_column, name in REFERENCE_ROWS
            }
        return ReferenceIds(**values)

    def reference_id(self, key: str) -> int:
        """Resolve a single packaged reference row ID."""
        with self.store.connect() as conn:
            for ref_key, table, id_column, name_column, name in REFERENCE_ROWS:
                if ref_key == key:
                    return _require_one(conn, table, id_column, name_column, name)
        raise KeyError(f"unknown reference key {key!r}")

    # ------------------------------------------------------------------
    # Entities
    # ------------------------------------------------------------------

    def realm(
        self,
        name: str = "SALES",
        header_script: str | None = "find_sales_header",
    ) -> int:
        """Create (or return) a realm."""
        return self._create(lambda conn: self._config.get_or_create_realm(conn, name, header_script))

    def repository(
        self,
        name: str = "Sales Repository",
        realm_id: int | None = None,
        ciid: str = "2001",
        repository_type_id: int | None = None,
        description: str | None = "Test repository",
        data_custodian_id: str = "CUST-201",
        data_custodian_name: str = "Taylor Custodian",
    ) -> int:
        """Create a repository. ``ciid`` is a string: the helper trims it."""
        realm = self.realm() if realm_id is None else realm_id
        repo_type = (
            self.reference_id("repository_type")
            if repository_type_id is None
            else repository_type_id
        )
        return self._create(
            lambda conn: self._config.get_or_create_repository(
                conn,
                name,
                description,
                realm,
                repo_type,
                ciid,
                data_custodian_id,
                data_custodian_name,
            )
        )

    def collection(
        self,
        repository_id: int | None = None,
        name: str = "Sales Collection",
        candidate_script: str | None = "sales_candidate",
        treatment_script: str | None = None,
        collection_type_id: int | None = None,
        treatment_type_id: int | None = None,
        jurisdiction_id: int | None = None,
    ) -> int:
        """Create a collection, defaulting its type/reference columns from seed."""
        repo = self.repository() if repository_id is None else repository_id
        refs = self.reference_ids()
        return self._create(
            lambda conn: self._config.get_or_create_collection(
                conn,
                repo,
                name,
                refs.collection_type
                if collection_type_id is None
                else collection_type_id,
                refs.treatment_type
                if treatment_type_id is None
                else treatment_type_id,
                refs.jurisdiction if jurisdiction_id is None else jurisdiction_id,
                candidate_script,
                treatment_script,
            )
        )

    def event_type(
        self,
        collection_id: int | None = None,
        name: str = "last_order_date",
        script: str | None = "sales_last_order",
    ) -> int:
        """Create an event type under a collection."""
        collection = self.collection() if collection_id is None else collection_id
        return self._create(
            lambda conn: self._config.get_or_create_event_type(conn, collection, name, None, script)
        )

    def target(self, target_id: str, name: str | None = None) -> None:
        """Ensure a Target row exists; CandidateStage has an FK to it."""
        with self.store.connect() as conn:
            self._upsert(conn, [{"TargetID": target_id, "Name": name}])
            conn.commit()

    def event_context(
        self, event_type_name: str = "last_order_date", script: str = "sales_last_order"
    ) -> EventChain:
        """Build one complete chain, returned as a record for readable tests."""
        realm_id = self.realm()
        repository_id = self.repository(realm_id=realm_id)
        collection_id = self.collection(repository_id=repository_id)
        event_type_id = self.event_type(
            collection_id=collection_id, name=event_type_name, script=script
        )
        return EventChain(
            realm_id=realm_id,
            repository_id=repository_id,
            collection_id=collection_id,
            event_type_id=event_type_id,
            jurisdiction_id=self.reference_id("jurisdiction"),
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _create(self, operation: Callable[[Any], int]) -> int:
        with self.store.connect() as conn:
            new_id = operation(conn)
            conn.commit()
        return new_id


@pytest.fixture
def entities(store: SqliteAzraelStore) -> EntityFactory:
    """Entity factory bound to the initialised store."""
    return EntityFactory(store)


@pytest.fixture
def duckdb_entities(duckdb_store: Any) -> EntityFactory:
    """Entity factory bound to the initialised DuckDB store."""
    from azrael.duckdb import config as duckdb_config
    from azrael.duckdb.store import upsert_target_id_name as duckdb_upsert

    return EntityFactory(duckdb_store, config=duckdb_config, upsert_fn=duckdb_upsert)


# ----------------------------------------------------------------------
# Synthetic CLI environment
# ----------------------------------------------------------------------


def _register_synthetic_providers() -> None:
    """Register the synthetic provider stubs into the four module registries."""
    for registry in (
        event_registry,
        candidate_registry,
        header_registry,
        treatment_registry,
    ):
        registry.clear()

    event_registry.register_class(FIND_LAST_EVENT_SYNTH, SyntheticEventProvider)
    candidate_registry.register_class(
        FIND_CANDIDATE_SYNTH_ACTIVITY, SyntheticCandidateProvider
    )
    candidate_registry.register_class(
        FIND_CANDIDATE_SYNTH_REFERENCE, SyntheticCandidateProvider
    )
    header_registry.register_class(FIND_SYNTH_HEADER, SyntheticHeaderProvider)
    treatment_registry.register_class(PURGE_SYNTH_ACTIVITY, SyntheticTreatmentProvider)


@pytest.fixture
def synthetic_cli_env() -> Iterator[None]:
    """Run the CLI phases against the synthetic fixtures, not installed plugins."""
    with (
        patch(
            "azrael.cli.main.discover_all_providers",
            side_effect=_register_synthetic_providers,
        ),
        patch("azrael.cli.main.load_rules", return_value=SAMPLE_RULES),
        patch(
            "azrael.cli.dryrun.discover_all_providers",
            side_effect=_register_synthetic_providers,
        ),
    ):
        try:
            yield
        finally:
            for registry in (
                event_registry,
                candidate_registry,
                header_registry,
                treatment_registry,
            ):
                registry.clear()


def write_csv(directory: Path, name: str, header: str, body: str = "") -> Path:
    """Write a config CSV to ``directory`` and return its path."""
    csv_path = directory / name
    csv_path.write_text(f"{header}{body}", encoding="utf-8")
    return csv_path


# ----------------------------------------------------------------------
# Candidate rows
# ----------------------------------------------------------------------

CANDIDATE_ROW_FIELDS: dict[str, Any] = {
    "TargetID": "ACC-123456",
    "RepositoryID": 1,
    "CollectionID": 1,
    "JurisdictionID": 1,
    "SourceOfCollection": "crm.sales_order",
    "SourceQueryKey": "ACC-123456",
    "SourceQueryStartDate": "1950-01-01",
    "SourceQueryEndDate": "2100-12-31",
    "NumberOfRecords": 5,
    "QueryDate": "2026-01-01",
}

_CANDIDATE_ROW_ALIASES: dict[str, str] = {
    "target_id": "TargetID",
    "repository_id": "RepositoryID",
    "collection_id": "CollectionID",
    "jurisdiction_id": "JurisdictionID",
    "source_of_collection": "SourceOfCollection",
    "source_query_key": "SourceQueryKey",
    "source_query_start_date": "SourceQueryStartDate",
    "source_query_end_date": "SourceQueryEndDate",
    "number_of_records": "NumberOfRecords",
    "query_date": "QueryDate",
}


def candidate_row(target_id: str | None = None, **overrides: Any) -> dict[str, Any]:
    """A candidate row with every CandidateStage NOT NULL field populated."""
    row = dict(CANDIDATE_ROW_FIELDS)
    row.update(
        (_CANDIDATE_ROW_ALIASES.get(key, key), value)
        for key, value in overrides.items()
    )
    if target_id is not None:
        row["TargetID"] = target_id
    return row


def _require_one(
    conn: sqlite3.Connection, table: str, id_column: str, name_column: str, name: str
) -> int:
    row = conn.execute(
        f"SELECT {id_column} FROM {table} WHERE {name_column} = ?", (name,)
    ).fetchone()
    assert row is not None, f"packaged seed data has no {table} row named {name!r}"
    return row[0]


__all__ = [
    "AKA_CSV",
    "APP_CONFIG_CSV",
    "CANDIDATE_ROW_FIELDS",
    "EXCLUDES_CSV",
    "REFERENCE_CONFIG_DIR",
    "REFERENCE_ROWS",
    "UDF_CSV",
    "EntityFactory",
    "EventChain",
    "ReferenceIds",
    "build_duckdb_store",
    "build_store",
    "candidate_row",
    "duckdb_entities",
    "duckdb_store",
    "entities",
    "store",
    "synced_duckdb_store",
    "synced_store",
    "synthetic_cli_env",
    "write_csv",
]
