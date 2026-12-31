"""Shared SQL primitives used by all backend stores.

These primitives are engine-agnostic logic that operates on SQL queries. They
take a :class:`~azrael.core.dialect.Dialect` parameter for rendering
engine-specific SQL (placeholder style, null-safe equality, etc.).

Extracted from azrael-sqlite/store.py and azrael-duckdb/store.py to eliminate
duplication. The per-backend stores import from here and provide their own
Dialect implementation.
"""

from __future__ import annotations

import re
from typing import Any

from azrael.core.dialect import Connection, Dialect

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def null_if_blank(value: str | None) -> str | None:
    """Trim a string, collapsing empty/whitespace-only values to ``None``.

    Pure Python, no SQL. Identical across all backends.
    """
    if value is None:
        return None

    trimmed = value.strip()
    return trimmed or None


def validate_identifiers(table: str, columns: tuple[str, ...]) -> None:
    """Reject anything that is not a plain SQL identifier.

    Table and column names are interpolated into SQL text, so every dynamic
    identifier must pass this allow-list check before it reaches a query.

    Pure Python, no SQL. Identical across all backends.
    """
    if not _IDENTIFIER_RE.fullmatch(table) or not all(
        _IDENTIFIER_RE.fullmatch(column) for column in columns
    ):
        raise ValueError("Invalid characters detected in database identifiers.")


def _candidate_dedup_value(value: Any) -> Any:
    """Collapse int-equivalent ID values so in-batch dedup matches the PK.

    ``CandidateStage``'s integer IDs carry numeric affinity, so ``1``, ``1.0``
    and ``"1"`` are the same key to the database; the batch dedup must agree
    or an affinity-equivalent duplicate would still abort the whole batch.
    Only plain ASCII digit strings are collapsed, mirroring the database's
    own text-to-number conversion.

    Pure Python, no SQL. Identical across all backends.
    """
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isascii() and stripped.isdigit():
            return int(stripped)
    return value


def get_key(
    conn: Connection,
    dialect: Dialect,
    table: str,
    key_columns: tuple[str, ...],
    where_columns: tuple[str, ...],
    where_values: tuple[Any, ...],
) -> tuple[Any, ...] | None:
    """Look up a key by nullable columns using null-safe equality.

    Uses :meth:`Dialect.null_safe_eq` to render engine-specific null-safe
    equality (SQLite: ``IS``, DuckDB/PostgreSQL/Oracle: ``IS NOT DISTINCT FROM``,
    SQL Server: OR-NULL form).

    Shared across all backends. The only dialect-specific part is the
    null-safe equality operator, which the Dialect renders.
    """
    validate_identifiers(table, key_columns + where_columns)

    select_list = ", ".join(key_columns)
    where_clause = " AND ".join(
        dialect.null_safe_eq(column, "?") for column in where_columns
    )

    row = conn.execute(
        f"""
        SELECT {select_list}
        FROM {table}
        WHERE {where_clause}
        """,
        where_values,
    ).fetchone()

    if not row:
        return None

    return tuple(row[index] for index in range(len(key_columns)))


def get_by_lookup(
    conn: Connection,
    dialect: Dialect,
    table: str,
    key_columns: tuple[str, ...],
    lookup_columns: tuple[str, ...],
    lookup_values: tuple[Any, ...],
) -> Any:
    """Look up a single key or composite key by lookup columns.

    Wrapper around :func:`get_key` that returns a scalar for single-column keys
    or a tuple for composite keys.

    Shared across all backends.
    """
    existing_key = get_key(conn, dialect, table, key_columns, lookup_columns, lookup_values)

    if existing_key is None:
        return None

    return existing_key[0] if len(existing_key) == 1 else existing_key


__all__ = [
    "_candidate_dedup_value",
    "get_by_lookup",
    "get_key",
    "null_if_blank",
    "validate_identifiers",
]