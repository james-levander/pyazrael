-- DuckDB reference-data seed script.
-- Requires the DuckDB schema script to have been run first.
--
-- Surrogate IDs are allocated in Python (azrael.duckdb.store), so the seed
-- supplies them explicitly; these values mirror what the SQLite AUTOINCREMENT
-- seed produces (first insert of each table gets ID 1).
-- Transactions are managed by the session wrapper, so no BEGIN/COMMIT here.

---------------------------------------------------------------------
-- REFERENCE DATA
---------------------------------------------------------------------

INSERT INTO RepositoryType (RepositoryTypeID, RepositoryTypeName)
VALUES (1, 'SOR');

INSERT INTO Jurisdiction (JurisdictionID, JurisdictionName)
VALUES
    (1, 'AU'),
    (2, 'NZ'),
    (3, 'AUNZ');

INSERT INTO CollectionType (CollectionTypeID, CollectionTypeName)
VALUES
    (1, 'Master Data'),
    (2, 'Transaction Data'),
    (3, 'Reference Data');

INSERT INTO TreatmentType (TreatmentTypeID, TreatmentTypeName)
VALUES
    (1, 'Purge'),
    (2, 'De-identify'),
    (3, 'Delete at archive decommission');