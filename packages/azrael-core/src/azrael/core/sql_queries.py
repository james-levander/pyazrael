"""Shared SQL query definitions (engine-agnostic specs).

These are engine-agnostic query definitions that the Dialect renders into
engine-specific SQL. Extracted from azrael-sqlite/store.py and
azrael-duckdb/store.py to eliminate duplication.

Each query spec describes the structure (table, columns, assignments) without
embedding engine-specific syntax. The Dialect's rendering methods
(:meth:`Dialect.render_upsert`, :meth:`Dialect.placeholder`, etc.) produce the
final SQL for each engine.

Example:
    >>> from azrael.core.sql_queries import UPSERT_TARGET
    >>> from azrael.sqlite.dialect import SqliteDialect
    >>> dialect = SqliteDialect()
    >>> sql = dialect.render_upsert(
    ...     UPSERT_TARGET.table,
    ...     UPSERT_TARGET.pk_cols,
    ...     UPSERT_TARGET.insert_cols,
    ...     UPSERT_TARGET.update_assignments,
    ... )
"""

from __future__ import annotations

from azrael.core.dialect import UpsertSpec

# ----------------------------------------------------------------------
# Target upsert
# ----------------------------------------------------------------------

UPSERT_TARGET = UpsertSpec(
    table="Target",
    pk_cols=["TargetID"],
    insert_cols=["TargetID", "Name"],
    update_assignments=[
        # The CASE expression uses {Name} and {TargetID} as placeholder tokens.
        # The Dialect's placeholder() method renders these into engine-specific
        # syntax (:Name, $Name, %(Name)s, @Name, etc.).
        (
            "Name = CASE "
            "WHEN NULLIF(TRIM({Name}), '') IS NOT NULL THEN {Name} "
            "ELSE COALESCE(NULLIF(TRIM(Target.Name), ''), {TargetID}) "
            "END"
        )
    ],
)


# ----------------------------------------------------------------------
# Identical queries (use ? positional placeholders, engine-agnostic)
# ----------------------------------------------------------------------

EVENT_CONTEXT_SQL = """
SELECT
    et.TargetEventScript,
    et.EventTypeID,
    et.EventTypeName,
    c.CollectionID,
    c.CollectionName,
    r.RepositoryID,
    r.RepositoryName,
    j.JurisdictionID,
    j.JurisdictionName,
    rm.RealmID,
    rm.RealmName
FROM EventType et
INNER JOIN Collection c
    ON et.CollectionID = c.CollectionID
INNER JOIN Repository r
    ON c.RepositoryID = r.RepositoryID
INNER JOIN Jurisdiction j
    ON c.JurisdictionID = j.JurisdictionID
INNER JOIN Realm rm
    ON r.RealmID = rm.RealmID
WHERE et.TargetEventScript IS NOT NULL
ORDER BY et.EventTypeID
"""

CANDIDATE_CONTEXT_SQL = """
SELECT
    c.TreatmentCandidateScript,
    r.RepositoryID,
    r.RepositoryName,
    c.CollectionID,
    c.CollectionName,
    j.JurisdictionID,
    j.JurisdictionName,
    rm.RealmID,
    rm.RealmName
FROM Collection c
INNER JOIN Repository r
    ON c.RepositoryID = r.RepositoryID
INNER JOIN Jurisdiction j
    ON c.JurisdictionID = j.JurisdictionID
INNER JOIN Realm rm
    ON r.RealmID = rm.RealmID
WHERE c.TreatmentCandidateScript IS NOT NULL
  AND r.RealmID = ?
ORDER BY c.CollectionID
"""

TARGET_EVENT_SQL = """
SELECT
    s.TargetID,
    s.Name,
    j.JurisdictionID,
    j.JurisdictionName,
    t.EventTypeID,
    t.EventTypeName,
    s.SourceOfCollection,
    s.SourceCollectionKey,
    s.SourceCollectionDate,
    s.QueryDate
FROM EventStage s
INNER JOIN EventType t
    ON s.EventTypeID = t.EventTypeID
INNER JOIN Collection c
    ON t.CollectionID = c.CollectionID
INNER JOIN Jurisdiction j
    ON c.JurisdictionID = j.JurisdictionID
"""

STAGED_CANDIDATE_BASE_SQL = """
SELECT
    tc.TargetID,
    COALESCE(NULLIF(TRIM(tg.Name), ''), tc.TargetID) AS TargetName,
    rm.RealmID,
    rm.RealmName,
    r.RepositoryID,
    r.RepositoryName,
    c.CollectionID,
    c.CollectionName,
    t.TreatmentTypeName,
    c.TreatmentScript,
    j.JurisdictionID,
    j.JurisdictionName,
    tc.SourceOfCollection,
    tc.SourceQueryKey,
    tc.SourceQueryStartDate,
    tc.SourceQueryEndDate,
    tc.NumberOfRecords,
    tc.QueryDate
FROM CandidateStage tc
INNER JOIN Repository r
    ON tc.RepositoryID = r.RepositoryID
INNER JOIN Collection c
    ON tc.CollectionID = c.CollectionID
INNER JOIN Realm rm
    ON r.RealmID = rm.RealmID
INNER JOIN TreatmentType t
    ON c.TreatmentTypeID = t.TreatmentTypeID
LEFT JOIN Target tg
    ON tc.TargetID = tg.TargetID
LEFT JOIN Jurisdiction j
    ON tc.JurisdictionID = j.JurisdictionID
WHERE r.RealmID = ?
  AND tc.StageRunID = ?
"""

LEDGER_EXCLUSION_SQL = """
  AND NOT EXISTS (
      SELECT 1
      FROM TreatmentSummary ts
      INNER JOIN TreatedTarget tt
          ON ts.TreatedTargetID = tt.TreatedTargetID
      WHERE tt.RealmID = r.RealmID
        AND tt.TargetID = tc.TargetID
        AND ts.CollectionID = tc.CollectionID
  )
"""

STAGED_CANDIDATE_ORDER_SQL = """
ORDER BY c.CollectionID, tc.TargetID
"""

TREATMENT_CANDIDATE_SQL = (
    STAGED_CANDIDATE_BASE_SQL
    + LEDGER_EXCLUSION_SQL
    + STAGED_CANDIDATE_ORDER_SQL
)

STAGED_CANDIDATE_SQL = (
    STAGED_CANDIDATE_BASE_SQL
    + STAGED_CANDIDATE_ORDER_SQL
)

CUSTODIAN_REVIEW_SQL = """
SELECT
    d.RealmName,
    a.DataCustodianID,
    a.DataCustodianName,
    a.CIID,
    tc.TargetID,
    COALESCE(NULLIF(TRIM(s.Name), ''), tc.TargetID) AS TargetName,
    a.RepositoryName,
    r.CollectionName,
    j.JurisdictionName AS CollectionJurisdiction,
    tc.SourceOfCollection,
    tc.SourceQueryKey,
    tc.SourceQueryStartDate,
    tc.SourceQueryEndDate,
    tc.NumberOfRecords,
    t.TreatmentTypeName,
    tc.QueryDate AS ReportDate
FROM CandidateStage tc
LEFT JOIN Target s
    ON tc.TargetID = s.TargetID
INNER JOIN Repository a
    ON tc.RepositoryID = a.RepositoryID
INNER JOIN Realm d
    ON a.RealmID = d.RealmID
INNER JOIN Collection r
    ON tc.RepositoryID = r.RepositoryID
   AND tc.CollectionID = r.CollectionID
LEFT JOIN Jurisdiction j
    ON tc.JurisdictionID = j.JurisdictionID
LEFT JOIN TreatmentType t
    ON r.TreatmentTypeID = t.TreatmentTypeID
WHERE a.RealmID = ?
  AND NOT EXISTS (
      SELECT 1
      FROM TreatmentSummary ts
      INNER JOIN TreatedTarget tt
          ON ts.TreatedTargetID = tt.TreatedTargetID
      WHERE tt.RealmID = a.RealmID
        AND tt.TargetID = tc.TargetID
        AND ts.CollectionID = tc.CollectionID
  )
"""

TREATED_HEADER_SQL = """
SELECT
    TreatedTargetID,
    d.RealmName,
    TargetID,
    TargetName,
    {udf_columns}
FROM TreatedTarget tr
INNER JOIN Realm d
    ON tr.RealmID = d.RealmID
WHERE tr.RealmID = ?
"""

TREATED_DATA_SUMMARY_SQL = """
SELECT
    d.RealmName,
    ts.DataCustodianID,
    ts.DataCustodianName,
    a.CIID,
    thr.TargetID,
    COALESCE(
        NULLIF(TRIM(s.Name), ''),
        NULLIF(TRIM(thr.TargetName), ''),
        thr.TargetID
    ) AS TargetName,
    a.RepositoryName,
    r.CollectionName,
    j.JurisdictionName AS CollectionJurisdiction,
    ts.SourceOfCollection,
    ts.SourceQueryKey,
    ts.SourceQueryStartDate,
    ts.SourceQueryEndDate,
    ts.NumberOfRecords,
    t.TreatmentTypeName,
    ts.QueryDate AS ReportDate,
    ts.TreatmentDate
FROM TreatmentSummary ts
INNER JOIN TreatedTarget thr
    ON ts.TreatedTargetID = thr.TreatedTargetID
LEFT JOIN Target s
    ON thr.TargetID = s.TargetID
INNER JOIN Collection r
    ON ts.CollectionID = r.CollectionID
INNER JOIN Repository a
    ON r.RepositoryID = a.RepositoryID
INNER JOIN Realm d
    ON a.RealmID = d.RealmID
LEFT JOIN Jurisdiction j
    ON r.JurisdictionID = j.JurisdictionID
LEFT JOIN TreatmentType t
    ON r.TreatmentTypeID = t.TreatmentTypeID
WHERE thr.RealmID = ?
"""

# ----------------------------------------------------------------------
# Template queries (need dialect rendering for named placeholders)
# ----------------------------------------------------------------------

UPDATE_LATEST_EVENTS_TEMPLATE = """
WITH ranked AS (
    SELECT
        TargetID,
        EventTypeID,
        SourceOfCollection,
        SourceCollectionKey,
        SourceCollectionDate,
        QueryDate,
        ROW_NUMBER() OVER (
            PARTITION BY TargetID
            ORDER BY {date_expr} DESC,
                     SourceCollectionKey DESC,
                     EventTypeID DESC
        ) AS rn
    FROM EventStage
    WHERE SourceCollectionDate IS NOT NULL
      AND {date_expr} IS NOT NULL
)
UPDATE Target
SET
    LatestEventTypeID = ranked.EventTypeID,
    LatestSourceOfCollection = ranked.SourceOfCollection,
    LatestSourceCollectionKey = ranked.SourceCollectionKey,
    LatestSourceCollectionDate = ranked.SourceCollectionDate,
    LatestQueryDate = ranked.QueryDate
FROM ranked
WHERE ranked.TargetID = Target.TargetID
  AND ranked.rn = 1
"""

STAGE_CANDIDATE_TEMPLATE = """
INSERT INTO CandidateStage (
    TargetID,
    RepositoryID,
    CollectionID,
    JurisdictionID,
    SourceOfCollection,
    SourceQueryKey,
    SourceQueryStartDate,
    SourceQueryEndDate,
    NumberOfRecords,
    QueryDate,
    StageRunID
)
SELECT
    {TargetID},
    {RepositoryID},
    {CollectionID},
    {JurisdictionID},
    {SourceOfCollection},
    {SourceQueryKey},
    {SourceQueryStartDate},
    {SourceQueryEndDate},
    {NumberOfRecords},
    {QueryDate},
    {_StageRunID}
WHERE NOT EXISTS (
    SELECT 1
    FROM ExcludedTargets ec
    WHERE ec.TargetID = {TargetID}
)
AND EXISTS (
    SELECT 1
    FROM Repository r
    INNER JOIN Collection c
        ON c.RepositoryID = r.RepositoryID
    WHERE r.RepositoryID = {RepositoryID}
      AND r.RealmID = {_RealmID}
      AND c.CollectionID = {CollectionID}
      AND c.JurisdictionID = {JurisdictionID}
)
"""

INSERT_EVENT_TEMPLATE = """
INSERT INTO EventStage (
    TargetID,
    Name,
    EventTypeID,
    SourceOfCollection,
    SourceCollectionKey,
    SourceCollectionDate,
    QueryDate
)
VALUES (
    {TargetID},
    {Name},
    {EventTypeID},
    {SourceOfCollection},
    {SourceCollectionKey},
    {SourceCollectionDate},
    {QueryDate}
)
"""

UPDATE_EVENT_TEMPLATE = """
UPDATE EventStage
SET Name = COALESCE(NULLIF(TRIM({Name}), ''), Name),
    SourceOfCollection = {SourceOfCollection},
    SourceCollectionKey = {SourceCollectionKey},
    SourceCollectionDate = {SourceCollectionDate},
    QueryDate = {QueryDate}
WHERE TargetID = {TargetID}
  AND EventTypeID = {EventTypeID}
"""


def render_update_latest_events(dialect) -> str:
    """Render the UPDATE_LATEST_EVENTS query for the given dialect."""
    return UPDATE_LATEST_EVENTS_TEMPLATE.replace(
        "{date_expr}", dialect.date_expr("SourceCollectionDate")
    )


def render_stage_candidate(dialect) -> str:
    """Render the STAGE_CANDIDATE query for the given dialect."""
    return dialect.render_template(STAGE_CANDIDATE_TEMPLATE)


def render_insert_event(dialect) -> str:
    """Render the INSERT_EVENT query for the given dialect."""
    return dialect.render_template(INSERT_EVENT_TEMPLATE)


def render_update_event(dialect) -> str:
    """Render the UPDATE_EVENT query for the given dialect."""
    return dialect.render_template(UPDATE_EVENT_TEMPLATE)


__all__ = [
    "CANDIDATE_CONTEXT_SQL",
    "CUSTODIAN_REVIEW_SQL",
    "EVENT_CONTEXT_SQL",
    "INSERT_EVENT_TEMPLATE",
    "LEDGER_EXCLUSION_SQL",
    "STAGED_CANDIDATE_BASE_SQL",
    "STAGED_CANDIDATE_ORDER_SQL",
    "STAGED_CANDIDATE_SQL",
    "STAGE_CANDIDATE_TEMPLATE",
    "TARGET_EVENT_SQL",
    "TREATED_DATA_SUMMARY_SQL",
    "TREATED_HEADER_SQL",
    "TREATMENT_CANDIDATE_SQL",
    "UPDATE_EVENT_TEMPLATE",
    "UPDATE_LATEST_EVENTS_TEMPLATE",
    "UPSERT_TARGET",
    "render_insert_event",
    "render_stage_candidate",
    "render_update_event",
    "render_update_latest_events",
]