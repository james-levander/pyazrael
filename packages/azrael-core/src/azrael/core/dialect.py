"""SQL dialect abstraction for multi-engine support.

The :class:`Dialect` protocol defines the rendering seam between engine-agnostic
query definitions and engine-specific SQL. Each backend (SQLite, DuckDB, and
future engines like PostgreSQL, SQL Server, Oracle) implements this protocol to
render shared queries in its own dialect.

Design principles:
* Engine-agnostic query specs (like :class:`UpsertSpec`) define the structure.
* Dialect implementations render the specs into engine-specific SQL.
* Adding a new engine means implementing ~7 hook methods, not re-extracting queries.

Current targets: SQLite, DuckDB.
Future targets: PostgreSQL, SQL Server, Oracle (MySQL/MariaDB dropped for simplicity).
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class Dialect(Protocol):
    """Rendering seam for engine-specific SQL.

    Each method renders one category of dialect-specific SQL. Engine-agnostic
    query definitions call these hooks to produce portable SQL.
    """

    name: str
    """Engine identifier (e.g., 'sqlite', 'duckdb', 'postgres')."""

    def placeholder(self, name: str) -> str:
        """Render a named parameter placeholder.

        Examples:
            SQLite: ':name'
            DuckDB: '$name'
            PostgreSQL: '%(name)s' (psycopg) or '$1' (asyncpg)
            SQL Server: '@name'
            Oracle: ':name'
        """
        ...

    def null_safe_eq(self, left: str, right: str) -> str:
        """Render null-safe equality (NULL matches NULL).

        Examples:
            SQLite: '{left} IS {right}'
            DuckDB/PostgreSQL/Oracle: '{left} IS NOT DISTINCT FROM {right}'
            SQL Server: '({left} = {right} OR ({left} IS NULL AND {right} IS NULL))'
        """
        ...

    def render_upsert(
        self,
        table: str,
        pk_cols: list[str],
        insert_cols: list[str],
        update_assignments: list[str],
    ) -> str:
        """Render a full upsert (insert-or-update) statement.

        SQLite/DuckDB/PostgreSQL use ON CONFLICT; SQL Server/Oracle use MERGE.
        The method renders the entire statement, not just the conflict clause,
        because MERGE is structurally different from INSERT ... ON CONFLICT.
        """
        ...

    def returning(self, cols: list[str]) -> str | None:
        """Render a RETURNING clause, or None if the engine doesn't support it.

        SQLite/DuckDB/PostgreSQL/Oracle support RETURNING.
        SQL Server uses OUTPUT clause (structurally different, may need override).
        MySQL/MariaDB don't support RETURNING (dropped from target list).
        """
        ...

    def now_expr(self) -> str:
        """Render the current date/time expression.

        Examples:
            SQLite: "date('now')"
            DuckDB: 'CAST(current_date AS VARCHAR)'
            PostgreSQL: 'CURRENT_DATE' or 'now()'
            SQL Server: 'GETDATE()' or 'SYSDATETIME()'
            Oracle: 'SYSDATE' or 'CURRENT_DATE'
        """
        ...

    def id_column_ddl(self, column: str) -> str:
        """Render an auto-increment ID column DDL.

        Examples:
            SQLite: 'INTEGER PRIMARY KEY AUTOINCREMENT'
            DuckDB: 'INTEGER PRIMARY KEY' (Python-side allocation)
            PostgreSQL: 'INTEGER GENERATED ALWAYS AS IDENTITY' or 'SERIAL'
            SQL Server: 'INTEGER IDENTITY(1,1)'
            Oracle: 'NUMBER GENERATED ALWAYS AS IDENTITY' or sequence + trigger
        """
        ...

    def map_type(self, abstract_type: str) -> str:
        """Map an abstract type to an engine-specific DDL type.

        Examples:
            'varchar' → 'VARCHAR' (SQLite/DuckDB/PostgreSQL), 'VARCHAR2' (Oracle),
                        'NVARCHAR' (SQL Server)
            'integer' → 'INTEGER' (most), 'NUMBER' (Oracle), 'INT' (SQL Server)
            'boolean' → 'BOOLEAN' (PostgreSQL/DuckDB), 'TINYINT(1)' (SQL Server/Oracle)
        """
        ...

    def render_template(self, template: str) -> str:
        """Render a SQL template with engine-specific named placeholders.

        Replaces ``{token}`` patterns with the engine's placeholder syntax.

        Examples:
            SQLite: '{Name}' → ':Name'
            DuckDB: '{Name}' → '$Name'
            PostgreSQL: '{Name}' → '%(Name)s'
            SQL Server: '{Name}' → '@Name'
        """
        ...

    def date_expr(self, column: str) -> str:
        """Render a date coercion expression for the given column.

        Different engines handle date parsing/coercion differently:

        Examples:
            SQLite: 'date({column})'
            DuckDB: 'TRY_CAST({column} AS DATE)'
            PostgreSQL: '{column}::date'
            SQL Server: 'TRY_CAST({column} AS DATE)'
            Oracle: 'TRUNC({column})' or 'TO_DATE({column}, ...)'
        """
        ...


@runtime_checkable
class Connection(Protocol):
    """Minimal connection protocol for shared primitives.

    Both sqlite3.Connection and DuckDB's _ParquetSession support these methods.
    """

    def execute(self, sql: str, params: tuple | list | None = None) -> Any:
        """Execute a SQL statement."""
        ...

    def executemany(self, sql: str, params: list[dict] | list[tuple]) -> Any:
        """Execute a SQL statement for multiple parameter sets."""
        ...


class UpsertSpec:
    """Engine-agnostic upsert definition.

    Describes the table, primary key columns, insert columns, and update
    assignments. The Dialect renders this into engine-specific SQL via
    :meth:`Dialect.render_upsert`.

    Example:
        >>> spec = UpsertSpec(
        ...     table="Target",
        ...     pk_cols=["TargetID"],
        ...     insert_cols=["TargetID", "Name"],
        ...     update_assignments=[
        ...         "Name = CASE WHEN NULLIF(TRIM({Name}), '') IS NOT NULL "
        ...         "THEN {Name} ELSE COALESCE(NULLIF(TRIM(Target.Name), ''), {TargetID}) END"
        ...     ],
        ... )
        >>> sql = dialect.render_upsert(
        ...     spec.table, spec.pk_cols, spec.insert_cols, spec.update_assignments
        ... )
    """

    def __init__(
        self,
        table: str,
        pk_cols: list[str],
        insert_cols: list[str],
        update_assignments: list[str],
    ) -> None:
        self.table = table
        self.pk_cols = pk_cols
        self.insert_cols = insert_cols
        self.update_assignments = update_assignments


__all__ = ["Connection", "Dialect", "UpsertSpec"]