"""Base configuration logic shared across database backends.

This module contains the engine-agnostic configuration seeding and
reconciliation logic. Backend-specific implementations (SQLite, DuckDB, etc.)
should use the Dialect abstraction to render engine-specific SQL.

Key abstractions:
- Null-safe equality: Dialect.null_safe_eq()
- Transaction management: Backend-specific (SAVEPOINTs vs session transactions)
- ID allocation: Backend-specific (AUTOINCREMENT vs Python-side allocation)
"""

from __future__ import annotations

import logging
from pathlib import Path

from azrael.core.config_csv import validate_app_config_file
from azrael.core.dialect import Connection, Dialect
from azrael.core.sql_primitives import (
    get_by_lookup,
    null_if_blank,
)

logger = logging.getLogger(__name__)

ConfigHistoryKey = tuple[str | None, str | None, str | None, str | None]


def validate_app_config(conn: Connection, file_path: Path) -> None:
    """Eagerly validate the application configuration CSV.

    Raises ``ValueError`` with row-scoped messages for any integrity issue.

    Script file presence is deliberately *not* checked here: script names are
    resolved by the pipeline's provider registry, which may live in a different
    distribution (or be remote) from the config CSV, so a filesystem probe in
    this layer would both duplicate that registry and reject valid configs.
    """
    valid_repo_types = {
        row[0] for row in conn.execute("SELECT RepositoryTypeName FROM RepositoryType").fetchall()
    }
    valid_coll_types = {
        row[0]
        for row in conn.execute("SELECT CollectionTypeName FROM CollectionType").fetchall()
    }
    valid_treat_types = {
        row[0] for row in conn.execute("SELECT TreatmentTypeName FROM TreatmentType").fetchall()
    }
    valid_jurisdictions = {
        row[0] for row in conn.execute("SELECT JurisdictionName FROM Jurisdiction").fetchall()
    }

    validate_app_config_file(
        file_path,
        valid_repo_types,
        valid_coll_types,
        valid_treat_types,
        valid_jurisdictions,
    )


def get_repository_type(
    conn: Connection,
    dialect: Dialect,
    repository_type_name: str,
) -> int | None:
    """Get RepositoryTypeID by name, or None if not found."""
    return get_by_lookup(
        conn,
        dialect,
        "RepositoryType",
        ("RepositoryTypeID",),
        ("RepositoryTypeName",),
        (null_if_blank(repository_type_name),),
    )


def get_collection_type(
    conn: Connection,
    dialect: Dialect,
    collection_type_name: str,
) -> int | None:
    """Get CollectionTypeID by name, or None if not found."""
    return get_by_lookup(
        conn,
        dialect,
        "CollectionType",
        ("CollectionTypeID",),
        ("CollectionTypeName",),
        (null_if_blank(collection_type_name),),
    )


def get_treatment_type(
    conn: Connection,
    dialect: Dialect,
    treatment_type_name: str,
) -> int | None:
    """Get TreatmentTypeID by name, or None if not found."""
    return get_by_lookup(
        conn,
        dialect,
        "TreatmentType",
        ("TreatmentTypeID",),
        ("TreatmentTypeName",),
        (null_if_blank(treatment_type_name),),
    )


def get_jurisdiction(
    conn: Connection,
    dialect: Dialect,
    jurisdiction_name: str,
) -> int | None:
    """Get JurisdictionID by name, or None if not found."""
    return get_by_lookup(
        conn,
        dialect,
        "Jurisdiction",
        ("JurisdictionID",),
        ("JurisdictionName",),
        (null_if_blank(jurisdiction_name),),
    )


def get_or_create_realm(
    conn: Connection,
    dialect: Dialect,
    realm_name: str,
    realm_header_script: str | None,
    create_fn,
) -> int:
    """Get or create a Realm entity.
    
    Args:
        conn: Database connection
        dialect: SQL dialect for rendering engine-specific SQL
        realm_name: Name of the realm
        realm_header_script: Optional script for realm header
        create_fn: Function to create and get key (backend-specific)
    
    Returns:
        RealmID
    """
    
    lookup_name = null_if_blank(realm_name)
    script = null_if_blank(realm_header_script)

    # Use dialect's null-safe equality
    where_clause = dialect.null_safe_eq("RealmName", "?")
    
    row = conn.execute(
        f"SELECT RealmID FROM Realm WHERE {where_clause}",
        (lookup_name,),
    ).fetchone()

    if row:
        realm_id = row["RealmID"]
        # Config reload semantics: refresh the mutable script so CSV edits take
        # effect without rebuilding the database.
        conn.execute(
            "UPDATE Realm SET RealmHeaderScript = ? WHERE RealmID = ?",
            (script, realm_id),
        )
        return realm_id

    return create_fn(
        conn=conn,
        table="Realm",
        columns=("RealmName", "RealmHeaderScript"),
        values=(lookup_name, script),
        key_columns=("RealmID",),
    )


__all__ = [
    "ConfigHistoryKey",
    "get_collection_type",
    "get_jurisdiction",
    "get_or_create_realm",
    "get_repository_type",
    "get_treatment_type",
    "validate_app_config",
]