"""CSV report writers for the Azrael CLI.

Every writer takes an explicit output path, so nothing depends on the current
working directory or a module-level constant; the caller owns where reports
land. Only serialisation lives here -- queries belong to the store.
"""

from __future__ import annotations

import csv
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from azrael.core.models import normalize_target_id

logger = logging.getLogger(__name__)

CUSTODIAN_FIELDNAMES = (
    "RealmName",
    "DataCustodianID",
    "DataCustodianName",
    "CIID",
    "TreatmentTypeName",
    "TargetID",
    "TargetName",
    "RepositoryName",
    "CollectionName",
    "CollectionJurisdiction",
    "SourceOfCollection",
    "SourceQueryKey",
    "SourceQueryStartDate",
    "SourceQueryEndDate",
    "NumberOfRecords",
    "ReportDate",
)

TREATMENT_SUMMARY_FIELDNAMES = (
    *CUSTODIAN_FIELDNAMES,
    "TreatmentDate",
)

_APPROVED_COLUMN_ALIASES = frozenset({"approved", "approvals"})

#: Characters that spreadsheet applications interpret as the start of a
#: formula when a CSV cell is opened.  Values beginning with one of these
#: are exported with a leading apostrophe so the spreadsheet treats the cell
#: as text instead of executing it (CSV/formula-injection defence).
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _neutralize_formula(value: Any) -> Any:
    """Prefix formula-like string values with a leading apostrophe.

    Non-string values (ints, None, ...) pass through untouched; the csv
    writer serialises them without any formula interpretation.
    """
    if isinstance(value, str) and value[:1] in _FORMULA_PREFIXES:
        return f"'{value}"
    return value


def _de_neutralize_formula(value: str) -> str:
    """Reverse :func:`_neutralize_formula` for values read back from CSV.

    A leading apostrophe is only stripped when the following character is a
    formula prefix, so values that legitimately start with an apostrophe
    (e.g. ``"'O'Brien"``) survive the round trip untouched.

    Known limitation: a legitimate value that itself starts with an
    apostrophe followed by a formula prefix (``"'=foo"``) is
    indistinguishable from a neutralised one and is stripped to ``"=foo"``.
    The trigger is near-impossible in target identifiers and the outcome is
    fail-closed — the de-neutralised triple no longer matches a staged
    candidate, so the row is reported unapproved and never treated — hence
    the export does not escape pre-existing leading apostrophes.
    """
    if value[:1] == "'" and value[1:2] in _FORMULA_PREFIXES:
        return value[1:]
    return value


def _find_approved_column(fieldnames: Sequence[str]) -> str | None:
    """Return the actual header name of the approval column, if present.

    Header matching is case-insensitive and tolerant of surrounding
    whitespace so custodian-edited headers such as 'approved' or
    'Approved ' are recognised, mirroring the case-insensitive matching
    applied to flag values.
    """
    for name in fieldnames:
        if (name or "").strip().casefold() in _APPROVED_COLUMN_ALIASES:
            return name
    return None


def _write_mapping_rows(
    data: list[dict[str, Any]],
    fieldnames: Sequence[str],
    output_path: Path,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=list(fieldnames))
        writer.writeheader()
        writer.writerows(
            {key: _neutralize_formula(value) for key, value in row.items()}
            for row in data
        )
    logger.info("Wrote %d row(s) to %s", len(data), output_path)


def write_for_custodian_review(
    data: list[dict[str, Any]],
    output_path: Path,
) -> None:
    """Export candidates awaiting custodian review."""
    _write_mapping_rows(data, CUSTODIAN_FIELDNAMES, output_path)


def write_treatment_summary(
    data: list[dict[str, Any]],
    output_path: Path,
) -> None:
    """Export the recorded treatment summary."""
    _write_mapping_rows(data, TREATMENT_SUMMARY_FIELDNAMES, output_path)


def write_treatment_header(
    data: tuple[list[str], Sequence[Sequence[Any]]],
    output_path: Path,
) -> None:
    """Export treated header records using the store-supplied dynamic UDF header.

    Each row is emitted positionally, so every row must have exactly as many
    values as the header has columns. A mismatch (e.g. schema drift between
    the SELECT and the dynamically built UDF header) raises ``ValueError``
    instead of silently filing values under the wrong column names.
    """
    header, records = data
    column_count = len(header)

    validated_records = []
    for index, row in enumerate(records):
        row_values = list(row)
        if len(row_values) != column_count:
            raise ValueError(
                f"Treatment header row {index} has {len(row_values)} value(s) "
                f"but the header defines {column_count} column(s)."
            )
        validated_records.append(row_values)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as csvfile:
        writer = csv.writer(csvfile)
        writer.writerow([_neutralize_formula(name) for name in header])
        writer.writerows(
            [_neutralize_formula(value) for value in row]
            for row in validated_records
        )
    logger.info("Wrote %d row(s) to %s", len(validated_records), output_path)


def read_approved_candidates(
    csv_path: Path,
    *,
    approve_all: bool = False,
) -> set[tuple[str, str, str]]:
    """Return approved (TargetID, RepositoryName, CollectionName) tuples from review CSV.

    If an approval column is present -- matched case-insensitively and
    whitespace-tolerantly ('Approved', 'approved', 'Approvals', etc.) --
    only rows whose value is a valid truthy flag ('Y', 'YES', 'TRUE', or
    '1'; case-insensitive) are included: missing, truncated, or blank values
    are treated as NOT approved (fail-closed).

    If no approval column is present, blanket approval is opt-in: the caller
    must pass ``approve_all=True`` (CLI: ``--approve-all``), in which case
    every row is treated as approved and a WARNING is logged. Without the
    flag a :class:`ValueError` is raised, so an unmarked export can never be
    mistaken for a custodian sign-off. ``approve_all`` is ignored when an
    approval column is present (per-row marking applies).

    TargetIDs are normalised via :func:`~azrael.core.models.normalize_target_id`
    so they match the normalised values used elsewhere in the pipeline.

    TargetID, RepositoryName, and CollectionName are de-neutralised before
    use: a leading apostrophe followed by a formula character (the marker
    written by :func:`_neutralize_formula` on export) is stripped, so
    identifiers survive a round trip through the review file unchanged.

    Rows marked as approved whose TargetID, RepositoryName, or CollectionName
    is blank are skipped with a WARNING naming the row number and the missing
    field(s), so a partially-cleared approval is visible to the operator
    instead of silently dropping the sign-off.
    """
    with csv_path.open("r", encoding="utf-8-sig", newline="") as csvfile:
        reader = csv.DictReader(csvfile)
        approved_key = _find_approved_column(reader.fieldnames or [])
        if approved_key is None and not approve_all:
            raise ValueError(
                f"No approval column found in {csv_path}. Add an 'Approved' "
                "column (Y/N) marking the custodian's sign-off on each row, "
                "or pass --approve-all to treat every row as approved."
            )
        if approved_key is None:
            logger.warning(
                "No approval column found in %s; --approve-all was given, so "
                "every row in the file is treated as approved.",
                csv_path,
            )
        approved: set[tuple[str, str, str]] = set()
        for row_number, row in enumerate(reader, start=2):
            if approved_key is not None:
                raw_flag = row.get(approved_key)
                flag = (raw_flag or "").strip().upper()
                if flag not in {"Y", "YES", "TRUE", "1"}:
                    continue
            target_id = normalize_target_id(
                _de_neutralize_formula((row.get("TargetID") or "").strip())
            )
            repo_name = _de_neutralize_formula((row.get("RepositoryName") or "").strip())
            coll_name = _de_neutralize_formula((row.get("CollectionName") or "").strip())
            missing = [
                field
                for field, value in (
                    ("TargetID", target_id),
                    ("RepositoryName", repo_name),
                    ("CollectionName", coll_name),
                )
                if not value
            ]
            if missing:
                logger.warning(
                    "Approved row %d in %s is missing %s; it will not be treated.",
                    row_number,
                    csv_path,
                    ", ".join(f"'{field}'" for field in missing),
                )
                continue
            approved.add((target_id, repo_name, coll_name))
        return approved


__all__ = [
    "CUSTODIAN_FIELDNAMES",
    "TREATMENT_SUMMARY_FIELDNAMES",
    "read_approved_candidates",
    "write_for_custodian_review",
    "write_treatment_header",
    "write_treatment_summary",
]
