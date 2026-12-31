"""SQLite dialect implementation.

Renders engine-agnostic query specs into SQLite-specific SQL.
"""

from __future__ import annotations

import re


class SqliteDialect:
    """SQLite SQL dialect.

    SQLite uses:
    * Named placeholders: ``:name``
    * Null-safe equality: ``IS`` (SQLite-specific shorthand)
    * Upsert: ``ON CONFLICT ... DO UPDATE``
    * RETURNING: supported (SQLite 3.35+)
    * Auto-increment ID: ``INTEGER PRIMARY KEY AUTOINCREMENT``
    """

    name = "sqlite"

    def placeholder(self, name: str) -> str:
        """SQLite named parameter: ``:name``."""
        return f":{name}"

    def null_safe_eq(self, left: str, right: str) -> str:
        """SQLite null-safe equality: ``left IS right``.

        SQLite's ``IS`` operator is null-safe (NULL matches NULL), unlike ``=``.
        """
        return f"{left} IS {right}"

    def render_upsert(
        self,
        table: str,
        pk_cols: list[str],
        insert_cols: list[str],
        update_assignments: list[str],
    ) -> str:
        """SQLite upsert: ``INSERT ... ON CONFLICT ... DO UPDATE``.

        SQLite 3.24+ supports ON CONFLICT.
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
        """SQLite RETURNING clause (3.35+)."""
        if not cols:
            return None
        return f"RETURNING {', '.join(cols)}"

    def now_expr(self) -> str:
        """SQLite current date/time: ``date('now')``."""
        return "date('now')"

    def id_column_ddl(self, column: str) -> str:
        """SQLite auto-increment ID: ``INTEGER PRIMARY KEY AUTOINCREMENT``."""
        return f"{column} INTEGER PRIMARY KEY AUTOINCREMENT"

    def map_type(self, abstract_type: str) -> str:
        """SQLite type mapping.

        SQLite has flexible typing (affinity-based), so most abstract types map
        directly. TEXT/INTEGER/REAL/BLOB are the core types.
        """
        type_map = {
            "varchar": "TEXT",
            "integer": "INTEGER",
            "boolean": "INTEGER",  # SQLite has no native boolean
            "timestamp": "TEXT",  # SQLite stores dates as text
            "date": "TEXT",
        }
        return type_map.get(abstract_type.lower(), abstract_type.upper())

    def render_template(self, template: str) -> str:
        """Render a SQL template with SQLite named placeholders.

        Replaces ``{token}`` patterns with ``:token`` syntax.
        """
        return re.sub(r"\{(\w+)\}", r":\1", template)

    def date_expr(self, column: str) -> str:
        """SQLite date coercion: ``date(column)``.

        SQLite's ``date()`` function returns NULL for unparseable strings
        instead of raising an error.
        """
        return f"date({column})"


__all__ = ["SqliteDialect"]