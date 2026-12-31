"""DuckDB dialect implementation.

Renders engine-agnostic query specs into DuckDB-specific SQL.
"""

from __future__ import annotations

import re


class DuckDbDialect:
    """DuckDB SQL dialect.

    DuckDB uses:
    * Named placeholders: ``$name``
    * Null-safe equality: ``IS NOT DISTINCT FROM`` (standard SQL)
    * Upsert: ``ON CONFLICT ... DO UPDATE``
    * RETURNING: supported
    * Auto-increment ID: Python-side allocation (no rowid/lastrowid)
    """

    name = "duckdb"

    def placeholder(self, name: str) -> str:
        """DuckDB named parameter: ``$name``."""
        return f"${name}"

    def null_safe_eq(self, left: str, right: str) -> str:
        """DuckDB null-safe equality: ``left IS NOT DISTINCT FROM right``.

        Standard SQL null-safe equality (NULL matches NULL).
        """
        return f"{left} IS NOT DISTINCT FROM {right}"

    def render_upsert(
        self,
        table: str,
        pk_cols: list[str],
        insert_cols: list[str],
        update_assignments: list[str],
    ) -> str:
        """DuckDB upsert: ``INSERT ... ON CONFLICT ... DO UPDATE``.

        DuckDB supports ON CONFLICT (same structure as SQLite/PostgreSQL).
        """
        cols = ", ".join(insert_cols)
        vals = ", ".join(self.placeholder(c) for c in insert_cols)
        conflicts = ", ".join(pk_cols)
        updates = ", ".join(update_assignments)
        return (
            f"INSERT INTO {table} ({cols}) VALUES ({vals}) "
            f"ON CONFLICT({conflicts}) DO UPDATE SET {updates}"
        )

    def returning(self, cols: list[str]) -> str | None:
        """DuckDB RETURNING clause."""
        if not cols:
            return None
        return f"RETURNING {', '.join(cols)}"

    def now_expr(self) -> str:
        """DuckDB current date/time: ``CAST(current_date AS VARCHAR)``.

        DuckDB's current_date is a DATE type; casting to VARCHAR matches the
        text-based date storage in the schema.
        """
        return "CAST(current_date AS VARCHAR)"

    def id_column_ddl(self, column: str) -> str:
        """DuckDB auto-increment ID: ``INTEGER PRIMARY KEY``.

        DuckDB has no AUTOINCREMENT/rowid. IDs are allocated in Python via
        ``AUTO_INCREMENT_ID_COLUMNS`` mapping and ``conn.allocate(table)``.
        """
        return f"{column} INTEGER PRIMARY KEY"

    def map_type(self, abstract_type: str) -> str:
        """DuckDB type mapping.

        DuckDB has rich type support (VARCHAR, INTEGER, BOOLEAN, TIMESTAMP, etc.).
        """
        type_map = {
            "varchar": "VARCHAR",
            "integer": "INTEGER",
            "boolean": "BOOLEAN",
            "timestamp": "TIMESTAMP",
            "date": "DATE",
        }
        return type_map.get(abstract_type.lower(), abstract_type.upper())

    def render_template(self, template: str) -> str:
        """Render a SQL template with DuckDB named placeholders.

        Replaces ``{token}`` patterns with ``$token`` syntax.
        """
        return re.sub(r"\{(\w+)\}", r"$\1", template)

    def date_expr(self, column: str) -> str:
        """DuckDB date coercion: ``TRY_CAST(column AS DATE)``.

        DuckDB's ``TRY_CAST`` returns NULL for unparseable strings instead of
        raising an error, matching SQLite's ``date()`` semantics.
        """
        return f"TRY_CAST({column} AS DATE)"


__all__ = ["DuckDbDialect"]