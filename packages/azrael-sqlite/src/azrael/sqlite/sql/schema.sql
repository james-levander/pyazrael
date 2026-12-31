PRAGMA foreign_keys = OFF;

---------------------------------------------------------------------
-- DROP TABLES
--
-- SQLite automatically removes foreign keys when tables are dropped.
-- Tables are dropped from dependent tables to parent tables.
---------------------------------------------------------------------

DROP TABLE IF EXISTS CandidateStage;
DROP TABLE IF EXISTS HeaderStage;
DROP TABLE IF EXISTS TreatmentSummary;
DROP TABLE IF EXISTS TreatedTarget;
DROP TABLE IF EXISTS ExcludedTargets;
DROP TABLE IF EXISTS TargetAka;
DROP TABLE IF EXISTS EventStage;
DROP TABLE IF EXISTS EventType;
DROP TABLE IF EXISTS Target;
DROP TABLE IF EXISTS Collection;
DROP TABLE IF EXISTS CollectionType;
DROP TABLE IF EXISTS TreatmentType;
DROP TABLE IF EXISTS Jurisdiction;
DROP TABLE IF EXISTS Repository;
DROP TABLE IF EXISTS RepositoryType;
DROP TABLE IF EXISTS UserDefinedField;
DROP TABLE IF EXISTS Realm;
DROP TABLE IF EXISTS ConfigEntryHistory;

---------------------------------------------------------------------
-- CREATE TABLES
---------------------------------------------------------------------
CREATE TABLE ConfigEntryHistory (
    VersionID INTEGER PRIMARY KEY AUTOINCREMENT,
    RealmName TEXT NOT NULL,
    RepositoryName TEXT NOT NULL,
    CollectionName TEXT NOT NULL,
    JurisdictionName TEXT NOT NULL,
    EntryRowJson TEXT NOT NULL,
    EntryRowHash TEXT NOT NULL,
    EntryStatus TEXT NOT NULL,
    CreatedDateTimeUTC DATETIME NOT NULL
);

---------------------------------------------------------------------

CREATE TABLE Realm (
    RealmID INTEGER PRIMARY KEY AUTOINCREMENT,
    RealmName TEXT NOT NULL,
    RealmHeaderScript TEXT NOT NULL,
    ParentRealmID INTEGER NULL,

    CONSTRAINT FK_Realm_ParentRealm
        FOREIGN KEY (ParentRealmID)
        REFERENCES Realm(RealmID)
);

---------------------------------------------------------------------

CREATE TABLE UserDefinedField (
    UDFID TEXT NOT NULL,
    RealmID INTEGER NOT NULL,
    UDFName TEXT NOT NULL,

    CONSTRAINT PK_UserDefinedField
        PRIMARY KEY (
            UDFID,
            RealmID
        ),

    CONSTRAINT FK_UserDefinedField_Realm
        FOREIGN KEY (RealmID)
        REFERENCES Realm(RealmID)
);

---------------------------------------------------------------------

CREATE TABLE RepositoryType (
    RepositoryTypeID INTEGER PRIMARY KEY AUTOINCREMENT,
    RepositoryTypeName TEXT NOT NULL
);

---------------------------------------------------------------------

-- CIID is an external source-system identifier, not necessarily numeric: it is
-- seeded verbatim from the application config CSV (e.g. "744"), so it must not
-- declare INTEGER affinity, which would coerce numeric-looking values to ints
-- and leave non-numeric CIIDs as TEXT in the very same column.
CREATE TABLE Repository (
    RepositoryID INTEGER PRIMARY KEY AUTOINCREMENT,
    RepositoryName TEXT NOT NULL,
    RepositoryDescription TEXT NULL,
    RepositoryTypeID INTEGER NOT NULL,
    RealmID INTEGER NOT NULL,
    CIID TEXT NOT NULL,
    DataCustodianID TEXT NOT NULL,
    DataCustodianName TEXT NOT NULL,
    ParentRepositoryID INTEGER NULL,

    CONSTRAINT FK_Repository_RepositoryType
        FOREIGN KEY (RepositoryTypeID)
        REFERENCES RepositoryType(RepositoryTypeID),

    CONSTRAINT FK_Repository_ParentRepository
        FOREIGN KEY (ParentRepositoryID)
        REFERENCES Repository(RepositoryID),

    CONSTRAINT FK_Repository_Realm
        FOREIGN KEY (RealmID)
        REFERENCES Realm(RealmID),

    UNIQUE (RepositoryName, RealmID)
);

---------------------------------------------------------------------

CREATE TABLE CollectionType (
    CollectionTypeID INTEGER PRIMARY KEY AUTOINCREMENT,
    CollectionTypeName TEXT NOT NULL
);

---------------------------------------------------------------------

CREATE TABLE Jurisdiction (
    JurisdictionID INTEGER PRIMARY KEY AUTOINCREMENT,
    JurisdictionName TEXT NOT NULL
);

---------------------------------------------------------------------

CREATE TABLE TreatmentType (
    TreatmentTypeID INTEGER PRIMARY KEY AUTOINCREMENT,
    TreatmentTypeName TEXT NOT NULL
);

---------------------------------------------------------------------

CREATE TABLE Collection (
    CollectionID INTEGER PRIMARY KEY AUTOINCREMENT,
    RepositoryID INTEGER NOT NULL,
    CollectionName TEXT NOT NULL,
    CollectionTypeID INTEGER NOT NULL,
    JurisdictionID INTEGER NOT NULL,
    TreatmentTypeID INTEGER NOT NULL,
    TreatmentCandidateScript TEXT NULL,
    TreatmentScript TEXT NULL,

    CONSTRAINT FK_Collection_Repository
        FOREIGN KEY (RepositoryID)
        REFERENCES Repository(RepositoryID),

    CONSTRAINT FK_Collection_CollectionType
        FOREIGN KEY (CollectionTypeID)
        REFERENCES CollectionType(CollectionTypeID),

    CONSTRAINT FK_Collection_Jurisdiction
        FOREIGN KEY (JurisdictionID)
        REFERENCES Jurisdiction(JurisdictionID),

    CONSTRAINT FK_Collection_TreatmentType
        FOREIGN KEY (TreatmentTypeID)
        REFERENCES TreatmentType(TreatmentTypeID),

    UNIQUE (CollectionName, RepositoryID)
);


---------------------------------------------------------------------

CREATE TABLE EventType (
    EventTypeID INTEGER PRIMARY KEY AUTOINCREMENT,
    CollectionID INTEGER NOT NULL,
    EventTypeName TEXT NOT NULL,
    EventTypeDescription TEXT NULL,
    TargetEventScript TEXT NULL,

    CONSTRAINT FK_EventType_Collection
        FOREIGN KEY (CollectionID)
        REFERENCES Collection(CollectionID)
);

---------------------------------------------------------------------

CREATE TABLE Target (
    TargetID TEXT PRIMARY KEY NOT NULL,
    Name TEXT NOT NULL,
    LatestEventTypeID INTEGER NULL,
    LatestSourceOfCollection TEXT NULL,
    LatestSourceCollectionKey TEXT NULL,
    LatestSourceCollectionDate TEXT NULL,
    LatestQueryDate TEXT NULL,

    CONSTRAINT FK_Target_EventType
        FOREIGN KEY (LatestEventTypeID)
        REFERENCES EventType(EventTypeID)
);

---------------------------------------------------------------------

-- EventStage is truncated each cycle
CREATE TABLE EventStage (
    TargetID TEXT NOT NULL,
    Name TEXT NULL,
    EventTypeID INTEGER NOT NULL,
    SourceOfCollection TEXT NOT NULL,
    SourceCollectionKey TEXT NOT NULL,
    SourceCollectionDate TEXT NOT NULL,
    QueryDate TEXT NOT NULL,

    CONSTRAINT PK_EventStage
        PRIMARY KEY (
            TargetID,
            EventTypeID
        ),

    CONSTRAINT FK_EventStage_Target
        FOREIGN KEY (TargetID)
        REFERENCES Target(TargetID),

    CONSTRAINT FK_EventStage_EventType
        FOREIGN KEY (EventTypeID)
        REFERENCES EventType(EventTypeID)
);

---------------------------------------------------------------------

CREATE TABLE TargetAka (
    TargetID1 TEXT NOT NULL,
    TargetName1 TEXT NOT NULL,
    TargetID2 TEXT NOT NULL,
    TargetName2 TEXT NOT NULL,
    DataCustodianID TEXT NOT NULL,
    DataCustodianName TEXT NOT NULL,
    CreatedDate DATE NOT NULL,

    CONSTRAINT UQ_TargetAka_ID1_ID2
        UNIQUE (TargetID1, TargetID2),

    CONSTRAINT FK_TargetAka_Target1
        FOREIGN KEY (TargetID1)
        REFERENCES Target(TargetID),

    CONSTRAINT FK_TargetAka_Target2
        FOREIGN KEY (TargetID2)
        REFERENCES Target(TargetID)
);

---------------------------------------------------------------------

-- ExcludedTargets is used to apply a temporary exclusion for a cycle
CREATE TABLE ExcludedTargets (
    TargetID TEXT PRIMARY KEY NOT NULL,
    Name TEXT NOT NULL,
    Reason TEXT NOT NULL,
    DataCustodianID TEXT NOT NULL,
    DataCustodianName TEXT NOT NULL,
    CreatedDate DATE NOT NULL,

    CONSTRAINT FK_ExcludedTargets_Target
        FOREIGN KEY (TargetID)
        REFERENCES Target(TargetID)
);

---------------------------------------------------------------------

CREATE TABLE TreatedTarget (
    TreatedTargetID INTEGER PRIMARY KEY AUTOINCREMENT,
    TargetID TEXT NOT NULL,
    RealmID INTEGER NOT NULL,
    TargetName TEXT NOT NULL,
    UDF_01 TEXT NULL,
    UDF_02 TEXT NULL,
    UDF_03 TEXT NULL,
    UDF_04 TEXT NULL,
    UDF_05 TEXT NULL,
    UDF_06 TEXT NULL,
    UDF_07 TEXT NULL,
    UDF_08 TEXT NULL,
    UDF_09 TEXT NULL,
    UDF_10 TEXT NULL,

    CONSTRAINT UQ_TreatedTarget_Target_Realm
        UNIQUE (TargetID, RealmID),

    CONSTRAINT FK_TreatedTarget_Target
        FOREIGN KEY (TargetID)
        REFERENCES Target(TargetID),

    CONSTRAINT FK_TreatedTarget_Realm
        FOREIGN KEY (RealmID)
        REFERENCES Realm(RealmID)
);

---------------------------------------------------------------------

CREATE TABLE TreatmentSummary (
    TreatmentSummaryID INTEGER PRIMARY KEY AUTOINCREMENT,
    TreatedTargetID INTEGER NOT NULL,
    CollectionID INTEGER NOT NULL,
    SourceOfCollection TEXT NOT NULL,
    SourceQueryKey TEXT NOT NULL,
    SourceQueryStartDate TEXT NOT NULL,
    SourceQueryEndDate TEXT NOT NULL,
    NumberOfRecords INTEGER NOT NULL,
    QueryDate TEXT NOT NULL,
    TreatmentDate TEXT NOT NULL,
    DataCustodianID TEXT NOT NULL,
    DataCustodianName TEXT NOT NULL,

    CONSTRAINT UQ_TreatmentSummary_HeaderAndCollection 
        UNIQUE (TreatedTargetID, CollectionID),

    CONSTRAINT FK_TreatmentSummary_TreatedTarget
        FOREIGN KEY (TreatedTargetID)
        REFERENCES TreatedTarget(TreatedTargetID),

    CONSTRAINT FK_TreatmentSummary_Collection
        FOREIGN KEY (CollectionID)
        REFERENCES Collection(CollectionID)
);

---------------------------------------------------------------------

-- CandidateStage is truncated each cycle
CREATE TABLE CandidateStage (
    TargetID TEXT NOT NULL,
    RepositoryID INTEGER NOT NULL,
    CollectionID INTEGER NOT NULL,
    JurisdictionID INTEGER NOT NULL,
    SourceOfCollection TEXT NOT NULL,
    SourceQueryKey TEXT NOT NULL,
    SourceQueryStartDate TEXT NOT NULL,
    SourceQueryEndDate TEXT NOT NULL,
    NumberOfRecords INTEGER NOT NULL,
    QueryDate TEXT NOT NULL,
    StageRunID TEXT NOT NULL DEFAULT '',

    CONSTRAINT PK_CandidateStage
        PRIMARY KEY (
            TargetID,
            RepositoryID,
            CollectionID,
            JurisdictionID
        ),

    CONSTRAINT FK_CandidateStage_Target
        FOREIGN KEY (TargetID)
        REFERENCES Target(TargetID),

    CONSTRAINT FK_CandidateStage_Repository
        FOREIGN KEY (RepositoryID)
        REFERENCES Repository(RepositoryID),

    CONSTRAINT FK_CandidateStage_Collection
        FOREIGN KEY (CollectionID)
        REFERENCES Collection(CollectionID),

    CONSTRAINT FK_CandidateStage_Jurisdiction
        FOREIGN KEY (JurisdictionID)
        REFERENCES Jurisdiction(JurisdictionID)
);

---------------------------------------------------------------------

-- HeaderStage is a durable audit capture of realm header UDF rows, written
-- before treatment scripts run so the evidence survives a failed ledger write
-- after source data has been purged.  It is truncated with the other staging
-- tables each cycle.  There is deliberately no FK to Target: this table
-- captures raw provider output, and durability outranks referential
-- strictness here.
CREATE TABLE HeaderStage (
    RealmID INTEGER NOT NULL,
    StageRunID TEXT NOT NULL,
    TargetID TEXT NOT NULL,
    UDF_01 TEXT NULL,
    UDF_02 TEXT NULL,
    UDF_03 TEXT NULL,
    UDF_04 TEXT NULL,
    UDF_05 TEXT NULL,
    UDF_06 TEXT NULL,
    UDF_07 TEXT NULL,
    UDF_08 TEXT NULL,
    UDF_09 TEXT NULL,
    UDF_10 TEXT NULL,

    CONSTRAINT PK_HeaderStage
        PRIMARY KEY (
            RealmID,
            StageRunID,
            TargetID
        ),

    CONSTRAINT FK_HeaderStage_Realm
        FOREIGN KEY (RealmID)
        REFERENCES Realm(RealmID)
);

---------------------------------------------------------------------
-- INDEXES
---------------------------------------------------------------------

-- Speeds up config history lookups and active-version updates
CREATE INDEX idx_ConfigEntryHistory_Lookup
    ON ConfigEntryHistory (RealmName, RepositoryName, CollectionName, JurisdictionName, EntryStatus);

-- Speeds up EventStage joins on EventTypeID
CREATE INDEX idx_EventStage_EventTypeID
    ON EventStage (EventTypeID);

-- Speeds up TreatedTarget realm-scoped exports.
-- No index is needed for (TargetID, RealmID): UQ_TreatedTarget_Target_Realm
-- already creates an implicit unique index on that exact prefix.
CREATE INDEX idx_TreatedTarget_RealmID
    ON TreatedTarget (RealmID);

-- Speeds up TreatmentSummary joins on CollectionID
CREATE INDEX idx_TreatmentSummary_CollectionID
    ON TreatmentSummary (CollectionID);

-- Speeds up CandidateStage joins on RepositoryID and CollectionID
CREATE INDEX idx_CandidateStage_Repository_Collection
    ON CandidateStage (RepositoryID, CollectionID);

PRAGMA foreign_keys = ON;
