-- SQLite3 data insert script
-- Requires the SQLite schema script to have been run first.

PRAGMA foreign_keys = ON;

BEGIN TRANSACTION;

---------------------------------------------------------------------
-- REFERENCE DATA
---------------------------------------------------------------------

INSERT INTO RepositoryType (RepositoryTypeName)
VALUES ('SOR');

INSERT INTO Jurisdiction (JurisdictionName)
VALUES
    ('AU'),
    ('NZ'),
    ('AUNZ');

INSERT INTO CollectionType (CollectionTypeName)
VALUES
    ('Master Data'),
    ('Transaction Data'),
    ('Reference Data');

INSERT INTO TreatmentType (TreatmentTypeName)
VALUES
    ('Purge'),
    ('De-identify'),
    ('Delete at archive decommission');

COMMIT;

---------------------------------------------------------------------
-- OPTIONAL VALIDATION
---------------------------------------------------------------------

PRAGMA foreign_key_check;