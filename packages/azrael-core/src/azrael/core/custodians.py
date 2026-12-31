"""Data-custodian registry helpers for the Azrael application config.

The application config CSV records, per collection row, the CIID and the data
custodian responsible for approving treatment. CIID is a repository-level
attribute, so the same CIID repeats across a repository's collection rows and
must map to exactly one custodian. These helpers export that CIID -> custodian
mapping to a standalone ``data_custodians.csv`` for human review, and apply an
edited version of that file back to the application config.

Everything here is pure CSV-in/CSV-out: no database connection is touched, so
the logic is reusable by any storage backend and unit-testable without a store.
"""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from azrael.core.config_csv import normalize_csv_row

logger = logging.getLogger(__name__)

#: Columns of the standalone custodian registry CSV, in export order.
CUSTODIAN_FIELDS = ("CIID", "DataCustodianID", "DataCustodianName")


@dataclass
class CustodianChange:
    """One CIID whose custodian differs between the app config and the CSV."""

    ciid: str
    old_custodian_id: str
    old_custodian_name: str
    new_custodian_id: str
    new_custodian_name: str


@dataclass
class CustodianUpdateResult:
    """Summary of an :func:`update_custodians` run."""

    changes: list[CustodianChange] = field(default_factory=list)
    unchanged_ciids: list[str] = field(default_factory=list)
    rows_updated: int = 0
    dryrun: bool = False


def _read_app_config(app_config_path: Path) -> tuple[list[str], list[dict[str, Any]]]:
    """Read the application config, returning ``(fieldnames, normalized rows)``.

    Raises ``ValueError`` on ragged rows, missing custodian columns, an empty
    ``CIID``, or empty ``DataCustodianID``/``DataCustodianName`` — the same
    mandatory-custodian rule :func:`_read_custodian_map` enforces on the
    exported registry, so the export path fails closed instead of producing a
    file the update path would reject. Values are trimmed via
    :func:`normalize_csv_row` so whitespace-only differences never masquerade
    as custodian changes.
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
        for column in ("DataCustodianID", "DataCustodianName"):
            if not row.get(column):
                raise ValueError(
                    f"{app_config_path.name} row {i}: CIID '{row['CIID']}' has an "
                    f"empty {column}; both DataCustodianID and DataCustodianName "
                    "are mandatory in the application config."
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


def _format_custodian(custodian_id: str, custodian_name: str) -> str:
    return f"'{custodian_name}' ({custodian_id})"


def _find_custodian_conflicts(
    rows: list[dict[str, Any]],
) -> dict[str, set[tuple[str, str]]]:
    """Return the CIIDs that map to more than one custodian across *rows*.

    Each value is the set of distinct ``(DataCustodianID, DataCustodianName)``
    pairs seen for that CIID (always at least two entries).  Shared by the
    export and update paths so both fail closed on the same inconsistency.
    """
    custodians_by_ciid: dict[str, tuple[str, str]] = {}
    conflicting: dict[str, set[tuple[str, str]]] = {}
    for row in rows:
        ciid = row["CIID"]
        custodian = (row.get("DataCustodianID") or "", row.get("DataCustodianName") or "")
        if ciid not in custodians_by_ciid:
            custodians_by_ciid[ciid] = custodian
        elif custodians_by_ciid[ciid] != custodian:
            conflicting.setdefault(ciid, {custodians_by_ciid[ciid]}).add(custodian)
    return conflicting


def _format_conflict_details(conflicting: dict[str, set[tuple[str, str]]]) -> str:
    return "; ".join(
        f"CIID {ciid} maps to: "
        + ", ".join(
            _format_custodian(cid, cname)
            for cid, cname in sorted(variants)
        )
        for ciid, variants in sorted(conflicting.items())
    )


def export_custodians(app_config_path: Path, output_path: Path) -> list[dict[str, str]]:
    """Export the distinct CIID -> custodian mapping to ``output_path``.

    One row is written per distinct CIID, in first-appearance order, carrying
    ``CIID``, ``DataCustodianID`` and ``DataCustodianName``. Returns the
    exported rows.

    Raises ``ValueError`` when a CIID maps to more than one custodian anywhere
    in the application config, since the export cannot pick a winner: each CIID
    must have exactly one responsible custodian.
    """
    _, rows = _read_app_config(app_config_path)

    conflicting = _find_custodian_conflicts(rows)
    if conflicting:
        raise ValueError(
            f"Conflicting custodian(s) in {app_config_path.name}: "
            f"{_format_conflict_details(conflicting)}. "
            "Each CIID must have exactly one DataCustodianID/DataCustodianName; "
            "resolve the inconsistency before exporting."
        )

    custodians_by_ciid: dict[str, tuple[str, str]] = {}
    for row in rows:
        custodians_by_ciid.setdefault(
            row["CIID"],
            (row.get("DataCustodianID") or "", row.get("DataCustodianName") or ""),
        )

    exported = [
        {"CIID": ciid, "DataCustodianID": cid, "DataCustodianName": cname}
        for ciid, (cid, cname) in custodians_by_ciid.items()
    ]

    _write_csv(output_path, CUSTODIAN_FIELDS, exported)
    logger.info("Exported %d CIID custodian row(s) to %s.", len(exported), output_path)
    return exported


def _read_custodian_map(custodians_path: Path) -> dict[str, tuple[str, str]]:
    """Read ``data_custodians.csv`` into a CIID -> (id, name) map.

    Validates the required columns and rejects empty custodian fields or a CIID
    repeated with conflicting values, so the update never writes a custodian
    the application config would consider invalid.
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

    custodian_map: dict[str, tuple[str, str]] = {}
    for i, raw in enumerate(raw_rows, start=2):
        if None in raw:
            raise ValueError(
                f"{custodians_path.name} row {i}: Ragged CSV row detected with "
                f"extra columns {raw[None]!r}."
            )
        row = normalize_csv_row(raw)
        ciid = row.get("CIID") or ""
        custodian_id = row.get("DataCustodianID") or ""
        custodian_name = row.get("DataCustodianName") or ""
        if not ciid:
            raise ValueError(f"{custodians_path.name} row {i}: 'CIID' is missing or empty.")
        if not custodian_id or not custodian_name:
            raise ValueError(
                f"{custodians_path.name} row {i}: CIID '{ciid}' has an empty "
                "DataCustodianID or DataCustodianName; both are mandatory in "
                "the application config."
            )
        if ciid in custodian_map and custodian_map[ciid] != (custodian_id, custodian_name):
            raise ValueError(
                f"{custodians_path.name} row {i}: duplicate CIID '{ciid}' with "
                "conflicting custodian values."
            )
        custodian_map[ciid] = (custodian_id, custodian_name)

    return custodian_map


def update_custodians(
    app_config_path: Path,
    custodians_path: Path,
    *,
    dryrun: bool = False,
) -> CustodianUpdateResult:
    """Apply an edited ``data_custodians.csv`` back to the application config.

    Updates the ``DataCustodianID``/``DataCustodianName`` of every application
    config row from the CIID -> custodian mapping in ``custodians_path``,
    preserving all other columns and their order.

    Fails closed with ``ValueError`` when any CIID present in the application
    config is absent from the custodians CSV, since leaving a CIID without a
    custodian would produce an invalid config, and when a CIID maps to more
    than one custodian in the application config, mirroring the export path's
    check (the change log cannot report a consistent "old" custodian while the
    config disagrees with itself). CIIDs in the custodians CSV that do not
    appear in the application config are ignored.

    With ``dryrun=True`` the changes are computed and logged but the file is
    not written. Returns a :class:`CustodianUpdateResult` summary.
    """
    custodian_map = _read_custodian_map(custodians_path)
    fieldnames, rows = _read_app_config(app_config_path)

    app_ciids = {row["CIID"] for row in rows}
    missing = sorted(app_ciids - set(custodian_map))
    if missing:
        raise ValueError(
            f"The custodians CSV {custodians_path.name} is missing CIID(s) that "
            f"appear in {app_config_path.name}: {', '.join(missing)}. Add them "
            "before updating so every CIID keeps a custodian."
        )

    conflicting = _find_custodian_conflicts(rows)
    if conflicting:
        raise ValueError(
            f"Conflicting custodian(s) in {app_config_path.name}: "
            f"{_format_conflict_details(conflicting)}. "
            "Each CIID must have exactly one DataCustodianID/DataCustodianName; "
            "resolve the inconsistency before updating."
        )

    first_seen_old: dict[str, tuple[str, str]] = {}
    for row in rows:
        ciid = row["CIID"]
        if ciid not in first_seen_old:
            first_seen_old[ciid] = (
                row.get("DataCustodianID") or "",
                row.get("DataCustodianName") or "",
            )

    result = CustodianUpdateResult(dryrun=dryrun)
    changed_ciids: set[str] = set()

    for row in rows:
        ciid = row["CIID"]
        new_id, new_name = custodian_map[ciid]
        old_id = row.get("DataCustodianID") or ""
        old_name = row.get("DataCustodianName") or ""
        if (old_id, old_name) != (new_id, new_name):
            result.rows_updated += 1
            changed_ciids.add(ciid)
        row["DataCustodianID"] = new_id
        row["DataCustodianName"] = new_name

    for ciid in sorted(changed_ciids):
        old_id, old_name = first_seen_old[ciid]
        new_id, new_name = custodian_map[ciid]
        result.changes.append(
            CustodianChange(
                ciid=ciid,
                old_custodian_id=old_id,
                old_custodian_name=old_name,
                new_custodian_id=new_id,
                new_custodian_name=new_name,
            )
        )
    result.unchanged_ciids = sorted(app_ciids - changed_ciids)

    for change in result.changes:
        logger.info(
            "CIID %s: custodian %s -> %s",
            change.ciid,
            _format_custodian(change.old_custodian_id, change.old_custodian_name),
            _format_custodian(change.new_custodian_id, change.new_custodian_name),
        )

    verb = "Would update" if dryrun else "Updated"
    logger.info(
        "%s custodian for %d CIID(s) across %d application config row(s); "
        "%d CIID(s) unchanged.",
        verb,
        len(result.changes),
        result.rows_updated,
        len(result.unchanged_ciids),
    )

    if not dryrun:
        _write_csv(app_config_path, fieldnames, rows)
        logger.info("Wrote updated application config to %s.", app_config_path)

    return result


__all__ = [
    "CUSTODIAN_FIELDS",
    "CustodianChange",
    "CustodianUpdateResult",
    "export_custodians",
    "update_custodians",
]