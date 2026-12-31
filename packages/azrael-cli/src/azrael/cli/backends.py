"""Storage-backend selection for the CLI.

The ``--storage`` flag chooses between the SQLite and DuckDB+Parquet backends.
Both expose the same :class:`~azrael.core.storage.AzraelStore` surface and the
same config-module functions (``recreate_database``, ``reload_*``, ``seed_*``),
so the rest of the CLI is backend-agnostic once a store exists.

Backends are imported lazily inside each helper, so an installation that is
missing one backend still runs fine with the other; only a request for the
missing backend raises.  Keeping this dispatch in the CLI (rather than in
``pyazrael-core``) leaves the core package free of any backend import.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

STORAGE_BACKENDS = ("sqlite", "duckdb")
DEFAULT_STORAGE_BACKEND = "sqlite"


def _require_backend(backend: str) -> str:
    """Validate *backend* against :data:`STORAGE_BACKENDS` and return it."""
    if backend not in STORAGE_BACKENDS:
        raise ValueError(
            f"Unknown storage backend {backend!r}; expected one of "
            f"{', '.join(STORAGE_BACKENDS)}."
        )
    return backend


def create_store(backend: str, path: Path) -> Any:
    """Instantiate the store for *backend*, persisting to *path*.

    For ``sqlite`` *path* is the database file; for ``duckdb`` it is the Parquet
    data directory.  The backend package is imported lazily, so requesting a
    backend that is not installed raises :class:`ImportError` rather than
    breaking imports for the other backend.
    """
    _require_backend(backend)
    if backend == "duckdb":
        from azrael.duckdb.store import DuckDbParquetStore

        return DuckDbParquetStore(path)
    from azrael.sqlite.store import SqliteAzraelStore

    return SqliteAzraelStore(db_path=path)


def config_module(backend: str) -> Any:
    """Return the config module for *backend*.

    Both backends expose identically named ``recreate_database``, ``reload_*``
    and ``seed_*`` functions, so callers can use the returned module
    interchangeably.  The module is imported lazily.
    """
    _require_backend(backend)
    if backend == "duckdb":
        from azrael.duckdb import config
    else:
        from azrael.sqlite import config
    return config


__all__ = [
    "DEFAULT_STORAGE_BACKEND",
    "STORAGE_BACKENDS",
    "config_module",
    "create_store",
]