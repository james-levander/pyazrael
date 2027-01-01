"""Pure-Python CSV helpers shared by the config modules, CLI reports and the
custodian registry.

None of these functions touch a database connection: they read and validate
CSV files so that both storage backends can reuse identical parsing,
mandatory-field checks and duplicate detection without duplicating the logic.
The formula-injection helpers protect every CSV written for human review in
spreadsheet applications.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from azrael.core.models import normalize_target_id

APP_CONFIG_MANDATORY_FIELDS = (
    "RealmName",
    "RealmHeaderScript",
    "RepositoryTypeName",
    "RepositoryName",
    "CIID",
    "DataCustodianID",
    "DataCustodianName",
    "CollectionName",
    "CollectionTypeName",
    "TreatmentTypeName",
    "JurisdictionName",
)

EXCLUSION_MANDATORY_FIELDS = (
    "TargetID",
    "Name",
    "Reason",
    "DataCustodianID",
    "DataCustodianName",
    "CreatedDate",
)

AKA_MANDATORY_FIELDS = (
    "TargetID1",
    "TargetName1",
    "TargetID2",
    "TargetName2",
    "DataCustodianID",
    "DataCustodianName",
    "CreatedDate",
)


def normalize_csv_row(row: dict[str, Any]) -> dict[str, Any]:
    if None in row:
        raise ValueError(f"Ragged CSV row detected with unexpected extra columns: {row[None]!r}")
    return {
        key: (value.strip() if isinstance(value, str) else value)
        for key, value in row.items()
    }


#: Characters that spreadsheet applications interpret as the start of a
#: formula when a CSV cell is opened.  Values beginning with one of these
#: are exported with a leading apostrophe so the spreadsheet treats the cell
#: as text instead of executing it (CSV/formula-injection defence).
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def neutralize_formula(value: Any) -> Any:
    """Prefix formula-like string values with a leading apostrophe.

    Non-string values (ints, None, ...) pass through untouched; the csv
    writer serialises them without any formula interpretation.
    """
    if isinstance(value, str) and value[:1] in _FORMULA_PREFIXES:
        return f"'{value}"
    return value


def de_neutralize_formula(value: str) -> str:
    """Reverse :func:`neutralize_formula` for values read back from CSV.

    A leading apostrophe is only stripped when the following character is a
    formula prefix, so values that legitimately start with an apostrophe
    (e.g. ``"'O'Brien"``) survive the round trip untouched.

    Known limitation: a legitimate value that itself starts with an
    apostrophe followed by a formula prefix (``"'=foo"``) is
    indistinguishable from a neutralised one and is stripped to ``"=foo"``.
    """
    if value[:1] == "'" and value[1:2] in _FORMULA_PREFIXES:
        return value[1:]
    return value


def read_config_csv(path: Path) -> list[dict[str, Any]]:
    """Materialise CSV rows up front, so a truncated or unreadable file raises
    before any reconciliation delete can run."""
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))

    for i, row in enumerate(rows, start=2):
        if None in row:
            raise ValueError(
                f"{path.name} row {i}: Ragged CSV row detected with extra columns {row[None]!r}."
            )

    return rows


def validate_app_config_file(
    file_path: Path,
    valid_repo_types: set[str],
    valid_coll_types: set[str],
    valid_treat_types: set[str],
    valid_jurisdictions: set[str],
) -> None:
    """Validate the application configuration CSV against reference data.

    Raises ``ValueError`` with row-scoped messages for any integrity issue.

    Script file presence is deliberately *not* checked here: script names are
    resolved by the pipeline's provider registry, which may live in a different
    distribution (or be remote) from the config CSV, so a filesystem probe in
    this layer would both duplicate that registry and reject valid configs.
    """
    seen_collections: set[tuple[str, str, str]] = set()

    with file_path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        for i, raw_row in enumerate(reader, start=2):
            if None in raw_row:
                raise ValueError(
                    f"{file_path.name} row {i}: Ragged CSV row detected "
                    f"with extra columns {raw_row[None]!r}."
                )
            row = normalize_csv_row(raw_row)

            for field in APP_CONFIG_MANDATORY_FIELDS:
                if not row.get(field):
                    raise ValueError(
                        f"Row {i}: Mandatory field '{field}' is missing or empty."
                    )

            if row["RepositoryTypeName"] not in valid_repo_types:
                raise ValueError(
                    f"Row {i}: RepositoryTypeName '{row['RepositoryTypeName']}' "
                    "does not exist in reference data."
                )
            if row["CollectionTypeName"] not in valid_coll_types:
                raise ValueError(
                    f"Row {i}: CollectionTypeName '{row['CollectionTypeName']}' "
                    "does not exist in reference data."
                )
            if row["TreatmentTypeName"] not in valid_treat_types:
                raise ValueError(
                    f"Row {i}: TreatmentTypeName '{row['TreatmentTypeName']}' "
                    "does not exist in reference data."
                )
            if row["JurisdictionName"] not in valid_jurisdictions:
                raise ValueError(
                    f"Row {i}: JurisdictionName '{row['JurisdictionName']}' "
                    "does not exist in reference data."
                )

            event_script = row.get("TargetEventScript") or ""
            event_type_name = row.get("EventTypeName") or ""
            if event_script and not event_type_name:
                raise ValueError(
                    f"Row {i}: 'TargetEventScript' '{event_script}' is set but "
                    "'EventTypeName' is missing, so the event type would not be "
                    "created and the script ignored."
                )

            coll_key = (
                row["RealmName"],
                row["RepositoryName"],
                row["CollectionName"],
            )
            if coll_key in seen_collections:
                raise ValueError(
                    f"Row {i}: duplicate Realm/Repository/Collection {coll_key!r}."
                )
            seen_collections.add(coll_key)


def validate_exclusion_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_target_ids: set[str] = set()
    validated: list[dict[str, Any]] = []
    for i, row in enumerate(rows, start=2):
        for field in EXCLUSION_MANDATORY_FIELDS:
            if not (row.get(field) or "").strip():
                raise ValueError(
                    f"Exclusion CSV row {i}: Mandatory field '{field}' is missing or empty."
                )
        target_id = normalize_target_id(row["TargetID"])
        if target_id in seen_target_ids:
            raise ValueError(f"Exclusion CSV row {i}: duplicate TargetID '{target_id}'.")
        seen_target_ids.add(target_id)
        validated.append({**row, "TargetID": target_id})
    return validated


def validate_aka_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_pairs: set[tuple[str, str]] = set()
    validated: list[dict[str, Any]] = []
    for i, row in enumerate(rows, start=2):
        for field in AKA_MANDATORY_FIELDS:
            if not (row.get(field) or "").strip():
                raise ValueError(
                    f"AKA CSV row {i}: Mandatory field '{field}' is missing or empty."
                )
        target_id_1 = normalize_target_id(row["TargetID1"])
        target_id_2 = normalize_target_id(row["TargetID2"])
        canonical_pair = (min(target_id_1, target_id_2), max(target_id_1, target_id_2))
        if canonical_pair in seen_pairs:
            raise ValueError(
                f"AKA CSV row {i}: duplicate TargetID pair {(target_id_1, target_id_2)!r}."
            )
        seen_pairs.add(canonical_pair)
        validated.append({**row, "TargetID1": target_id_1, "TargetID2": target_id_2})
    return validated


def read_udf_rows(csv_path: Path) -> list[tuple[int, dict[str, Any]]]:
    rows: list[tuple[int, dict[str, Any]]] = []
    with csv_path.open(encoding="utf-8-sig", newline="") as file:
        for i, raw_row in enumerate(csv.DictReader(file), start=2):
            if None in raw_row:
                raise ValueError(
                    f"UDF CSV row {i}: Ragged CSV row detected with extra columns {raw_row[None]!r}."
                )
            row = normalize_csv_row(raw_row)
            # Skip completely empty trailing lines, but fail closed on partially blank rows
            if not any((value or "").strip() for value in row.values()):
                continue
            rows.append((i, row))
    return rows


__all__ = [
    "AKA_MANDATORY_FIELDS",
    "APP_CONFIG_MANDATORY_FIELDS",
    "EXCLUSION_MANDATORY_FIELDS",
    "de_neutralize_formula",
    "neutralize_formula",
    "normalize_csv_row",
    "read_config_csv",
    "read_udf_rows",
    "validate_aka_rows",
    "validate_app_config_file",
    "validate_exclusion_rows",
]