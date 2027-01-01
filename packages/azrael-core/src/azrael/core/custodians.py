"""Data-custodian registry helpers for the Azrael application config.

The application config CSV records, per collection row, the CIID, the
collection name and the data custodian responsible for approving treatment of
that collection. Collections of one repository may be approved by different
custodians, so the registry is keyed on the ``(CIID, CollectionName)`` pair:
the same CIID may legitimately map to different custodians across its
collections, but each pair must map to exactly one custodian. These helpers
export that key -> custodian mapping to a standalone ``data_custodians.csv``
for human review, and apply an edited version of that file back to the
application config.

Everything here is pure CSV-in/CSV-out: no database connection is touched, so
the logic is reusable by any storage backend and unit-testable without a store.
"""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from azrael.core.config_csv import (
    de_neutralize_formula,
    neutralize_formula,
    normalize_csv_row,
)

logger = logging.getLogger(__name__)

#: Columns of the standalone custodian registry CSV, in export order.
CUSTODIAN_FIELDS = ("CIID", "CollectionName", "DataCustodianID", "DataCustodianName")

#: A registry key: the ``(CIID, CollectionName)`` pair a custodian is assigned to.
CustodianKey = tuple[str, str]


@dataclass
class CustodianChange:
    """One (CIID, CollectionName) whose custodian differs between the two files."""

    ciid: str
    collection_name: str
    old_custodian_id: str
    old_custodian_name: str
    new_custodian_id: str
    new_custodian_name: str


@dataclass
class CustodianUpdateResult:
    """Summary of an :func:`update_custodians` run."""

    changes: list[CustodianChange] = field(default_factory=list)
    unchanged_collections: list[CustodianKey] = field(default_factory=list)
    rows_updated: int = 0
    dryrun: bool = False


def _read_app_config(app_config_path: Path) -> tuple[list[str], list[dict[str, Any]]]:
    """Read the application config, returning ``(fieldnames, normalized rows)``.

    Raises ``ValueError`` on ragged rows, missing registry columns, an empty
    ``CIID`` or ``CollectionName``, or empty ``DataCustodianID``/
    ``DataCustodianName`` — the same mandatory-custodian rule
    :func:`_read_custodian_map` enforces on the exported registry, so the
    export path fails closed instead of producing a file the update path would
    reject. Values are trimmed via :func:`normalize_csv_row` so whitespace-only
    differences never masquerade as custodian changes.
    """
    with app_config_path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        fieldnames = list(reader.fieldnames or [])
        raw_rows = list(reader)

    missing_columns = [col for col in CUSTODIAN_FIELDS if col not in fieldnames]
    if missing_columns:
        raise ValueError(
            f"{app_config_path.name} is missing required column(s): "
            f"{', '.join(missing_columns)}."
        )

    rows: list[dict[str, Any]] = []
    for i, raw in enumerate(raw_rows, start=2):
        if None in raw:
            raise ValueError(
                f"{app_config_path.name} row {i}: Ragged CSV row detected with "
                f"extra columns {raw[None]!r}."
            )
        row = normalize_csv_row(raw)
        if not row.get("CIID"):
            raise ValueError(
                f"{app_config_path.name} row {i}: 'CIID' is missing or empty; "
                "every application config row must carry a CIID to map its "
                "custodian."
            )
        if not row.get("CollectionName"):
            raise ValueError(
                f"{app_config_path.name} row {i}: CIID '{row['CIID']}' has an "
                "empty 'CollectionName'; the custodian registry is keyed on "
                "(CIID, CollectionName), so both are mandatory."
            )
        for column in ("DataCustodianID", "DataCustodianName"):
            if not row.get(column):
                raise ValueError(
                    f"{app_config_path.name} row {i}: {_format_key(row['CIID'], row['CollectionName'])} "
                    f"has an empty {column}; both DataCustodianID and "
                    "DataCustodianName are mandatory in the application config."
                )
        rows.append(row)

    return fieldnames, rows


def _write_csv(
    output_path: Path,
    fieldnames: tuple[str, ...] | list[str],
    rows: list[dict[str, Any]],
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=list(fieldnames))
        writer.writeheader()
        writer.writerows(rows)


def _format_key(ciid: str, collection_name: str) -> str:
    return f"CIID '{ciid}' collection '{collection_name}'"


def _format_custodian(custodian_id: str, custodian_name: str) -> str:
    return f"'{custodian_name}' ({custodian_id})"


def _find_custodian_conflicts(
    rows: list[dict[str, Any]],
) -> dict[CustodianKey, set[tuple[str, str]]]:
    """Return the keys that map to more than one custodian across *rows*.

    Each value is the set of distinct ``(DataCustodianID, DataCustodianName)``
    pairs seen for that ``(CIID, CollectionName)`` key (always at least two
    entries).  Shared by the export and update paths so both fail closed on
    the same inconsistency.
    """
    custodians_by_key: dict[CustodianKey, tuple[str, str]] = {}
    conflicting: dict[CustodianKey, set[tuple[str, str]]] = {}
    for row in rows:
        key = (row["CIID"], row["CollectionName"])
        custodian = (row.get("DataCustodianID") or "", row.get("DataCustodianName") or "")
        if key not in custodians_by_key:
            custodians_by_key[key] = custodian
        elif custodians_by_key[key] != custodian:
            conflicting.setdefault(key, {custodians_by_key[key]}).add(custodian)
    return conflicting


def _format_conflict_details(
    conflicting: dict[CustodianKey, set[tuple[str, str]]],
) -> str:
    return "; ".join(
        _format_key(ciid, collection_name)
        + " maps to: "
        + ", ".join(
            _format_custodian(cid, cname)
            for cid, cname in sorted(variants)
        )
        for (ciid, collection_name), variants in sorted(conflicting.items())
    )


def export_custodians(app_config_path: Path, output_path: Path) -> list[dict[str, str]]:
    """Export the distinct (CIID, CollectionName) -> custodian mapping.

    One row is written per distinct key, in first-appearance order, carrying
    ``CIID``, ``CollectionName``, ``DataCustodianID`` and ``DataCustodianName``.
    Returns the exported rows with their original values; the written file is
    neutralised against spreadsheet formula injection (see
    :func:`~azrael.core.config_csv.neutralize_formula`).

    Raises ``ValueError`` when a key maps to more than one custodian anywhere
    in the application config, since the export cannot pick a winner: each
    collection must have exactly one responsible custodian.
    """
    _, rows = _read_app_config(app_config_path)

    conflicting = _find_custodian_conflicts(rows)
    if conflicting:
        raise ValueError(
            f"Conflicting custodian(s) in {app_config_path.name}: "
            f"{_format_conflict_details(conflicting)}. "
            "Each (CIID, CollectionName) must have exactly one "
            "DataCustodianID/DataCustodianName; resolve the inconsistency "
            "before exporting."
        )

    custodians_by_key: dict[CustodianKey, tuple[str, str]] = {}
    for row in rows:
        custodians_by_key.setdefault(
            (row["CIID"], row["CollectionName"]),
            (row.get("DataCustodianID") or "", row.get("DataCustodianName") or ""),
        )

    exported = [
        {
            "CIID": ciid,
            "CollectionName": collection_name,
            "DataCustodianID": cid,
            "DataCustodianName": cname,
        }
        for (ciid, collection_name), (cid, cname) in custodians_by_key.items()
    ]

    _write_csv(
        output_path,
        CUSTODIAN_FIELDS,
        [
            {field: neutralize_formula(row[field]) for field in CUSTODIAN_FIELDS}
            for row in exported
        ],
    )
    logger.info(
        "Exported %d collection custodian row(s) to %s.", len(exported), output_path
    )
    return exported


def _read_custodian_map(custodians_path: Path) -> dict[CustodianKey, tuple[str, str]]:
    """Read ``data_custodians.csv`` into a (CIID, CollectionName) -> (id, name) map.

    Validates the required columns and rejects empty key or custodian fields,
    or a key repeated with conflicting values, so the update never writes a
    custodian the application config would consider invalid. Values are
    de-neutralised (see :func:`~azrael.core.config_csv.de_neutralize_formula`)
    so the export's spreadsheet-safety markers never reach the application
    config.
    """
    with custodians_path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        fieldnames = list(reader.fieldnames or [])
        raw_rows = list(reader)

    missing_columns = [col for col in CUSTODIAN_FIELDS if col not in fieldnames]
    if missing_columns:
        raise ValueError(
            f"{custodians_path.name} is missing required column(s): "
            f"{', '.join(missing_columns)}."
        )

    custodian_map: dict[CustodianKey, tuple[str, str]] = {}
    for i, raw in enumerate(raw_rows, start=2):
        if None in raw:
            raise ValueError(
                f"{custodians_path.name} row {i}: Ragged CSV row detected with "
                f"extra columns {raw[None]!r}."
            )
        row = normalize_csv_row(raw)
        ciid = de_neutralize_formula(row.get("CIID") or "")
        collection_name = de_neutralize_formula(row.get("CollectionName") or "")
        custodian_id = de_neutralize_formula(row.get("DataCustodianID") or "")
        custodian_name = de_neutralize_formula(row.get("DataCustodianName") or "")
        if not ciid:
            raise ValueError(f"{custodians_path.name} row {i}: 'CIID' is missing or empty.")
        if not collection_name:
            raise ValueError(
                f"{custodians_path.name} row {i}: CIID '{ciid}' has an empty "
                "'CollectionName'; the registry is keyed on (CIID, CollectionName)."
            )
        if not custodian_id or not custodian_name:
            raise ValueError(
                f"{custodians_path.name} row {i}: {_format_key(ciid, collection_name)} "
                "has an empty DataCustodianID or DataCustodianName; both are "
                "mandatory in the application config."
            )
        key = (ciid, collection_name)
        if key in custodian_map and custodian_map[key] != (custodian_id, custodian_name):
            raise ValueError(
                f"{custodians_path.name} row {i}: duplicate "
                f"{_format_key(ciid, collection_name)} with conflicting custodian values."
            )
        custodian_map[key] = (custodian_id, custodian_name)

    return custodian_map


def update_custodians(
    app_config_path: Path,
    custodians_path: Path,
    *,
    dryrun: bool = False,
) -> CustodianUpdateResult:
    """Apply an edited ``data_custodians.csv`` back to the application config.

    Updates the ``DataCustodianID``/``DataCustodianName`` of every application
    config row from the ``(CIID, CollectionName)`` -> custodian mapping in
    ``custodians_path``, preserving all other columns and their order.

    Fails closed with ``ValueError`` when any ``(CIID, CollectionName)``
    present in the application config is absent from the custodians CSV, since
    leaving a collection without a custodian would produce an invalid config,
    and when a key maps to more than one custodian in the application config,
    mirroring the export path's check (the change log cannot report a
    consistent "old" custodian while the config disagrees with itself). Keys
    in the custodians CSV that do not appear in the application config are
    ignored.

    With ``dryrun=True`` the changes are computed and logged but the file is
    not written. Returns a :class:`CustodianUpdateResult` summary.
    """
    custodian_map = _read_custodian_map(custodians_path)
    fieldnames, rows = _read_app_config(app_config_path)

    app_keys = {(row["CIID"], row["CollectionName"]) for row in rows}
    missing = sorted(app_keys - set(custodian_map))
    if missing:
        raise ValueError(
            f"The custodians CSV {custodians_path.name} is missing CIID/Collection "
            f"pair(s) that appear in {app_config_path.name}: "
            + ", ".join(_format_key(ciid, collection_name) for ciid, collection_name in missing)
            + ". Add them before updating so every collection keeps a custodian."
        )

    conflicting = _find_custodian_conflicts(rows)
    if conflicting:
        raise ValueError(
            f"Conflicting custodian(s) in {app_config_path.name}: "
            f"{_format_conflict_details(conflicting)}. "
            "Each (CIID, CollectionName) must have exactly one "
            "DataCustodianID/DataCustodianName; resolve the inconsistency "
            "before updating."
        )

    first_seen_old: dict[CustodianKey, tuple[str, str]] = {}
    for row in rows:
        key = (row["CIID"], row["CollectionName"])
        if key not in first_seen_old:
            first_seen_old[key] = (
                row.get("DataCustodianID") or "",
                row.get("DataCustodianName") or "",
            )

    result = CustodianUpdateResult(dryrun=dryrun)
    changed_keys: set[CustodianKey] = set()

    for row in rows:
        key = (row["CIID"], row["CollectionName"])
        new_id, new_name = custodian_map[key]
        old_id = row.get("DataCustodianID") or ""
        old_name = row.get("DataCustodianName") or ""
        if (old_id, old_name) != (new_id, new_name):
            result.rows_updated += 1
            changed_keys.add(key)
        row["DataCustodianID"] = new_id
        row["DataCustodianName"] = new_name

    for key in sorted(changed_keys):
        ciid, collection_name = key
        old_id, old_name = first_seen_old[key]
        new_id, new_name = custodian_map[key]
        result.changes.append(
            CustodianChange(
                ciid=ciid,
                collection_name=collection_name,
                old_custodian_id=old_id,
                old_custodian_name=old_name,
                new_custodian_id=new_id,
                new_custodian_name=new_name,
            )
        )
    result.unchanged_collections = sorted(app_keys - changed_keys)

    for change in result.changes:
        logger.info(
            "%s: custodian %s -> %s",
            _format_key(change.ciid, change.collection_name),
            _format_custodian(change.old_custodian_id, change.old_custodian_name),
            _format_custodian(change.new_custodian_id, change.new_custodian_name),
        )

    verb = "Would update" if dryrun else "Updated"
    logger.info(
        "%s custodian for %d collection(s) across %d application config row(s); "
        "%d collection(s) unchanged.",
        verb,
        len(result.changes),
        result.rows_updated,
        len(result.unchanged_collections),
    )

    if not dryrun:
        _write_csv(app_config_path, fieldnames, rows)
        logger.info("Wrote updated application config to %s.", app_config_path)

    return result


__all__ = [
    "CUSTODIAN_FIELDS",
    "CustodianChange",
    "CustodianKey",
    "CustodianUpdateResult",
    "export_custodians",
    "update_custodians",
]