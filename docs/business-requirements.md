# Azrael Business Requirements

## Change Log

| Version | Change |
| :--- | :--- |
| 0.1 | Initial business requirements and glossary |

## 1. Business objective

Azrael must provide a controlled, repeatable and auditable process to identify
subjects and repository records eligible for retention treatment, and to support
the review and approval processes needed by Data Owners.

Azrael distinguishes two roles:

- The **Data Owner** sets and approves the retention rules and definitions, and
  provides the sign-off approval before treatment.
- The **Data Custodian** is the collection-level accountable person (code:
  `DataCustodianID`/`DataCustodianName`, `azrael custodians`,
  `for_custodian_review.csv`) who reviews candidates and executes the approved
  treatment, and must obtain Data Owner sign-off before executing.

The tool models the Data Custodian as the collection-level role; the Data Owner
is a governance/sign-off authority and is not modelled as a separate entity.
Sign-off is captured by marking the approved rows in the `Approved` column of
`for_custodian_review.csv` and passing that CSV to `azrael treat`. A CSV
without an approval column is rejected unless `--approve-all` explicitly opts
into treating every row.

## 2. End-to-end process

Azrael runs in two phases, `stage` and `treat`, exposed by the `azrael` CLI
(`azrael run` performs both in one pass).

![Azrael end-to-end process (BR-01 … BR-18)](end-to-end.svg)

[View the full-size SVG](end-to-end.svg)

*Figure 1. The end-to-end process at a glance: the swimlanes show the Data
Owner, Data Custodian and external participant interactions; the System lane
lists the artifacts Azrael consumes (blue) and produces (green), per
Appendix B.*

1. **Prepare** — load configuration and refresh custodians.
   - Load the config CSVs (`application_config.csv`, `user_defined_fields.csv`,
     `exclusion_config.csv`, `also_known_as_config.csv`) into the store.
   - Refresh the custodian registry: `azrael custodians export` / `update`.
2. **Stage** (`azrael stage`) — ingest events, evaluate eligibility, stage candidates.
   - Sync events from event scripts into `EventStage`.
   - Evaluate rules, Target AKA linkage and exclusions to find eligible targets.
   - Stage candidate records into `CandidateStage`, export
     `for_custodian_review.csv`, and print a `stage_run_id`.
3. **Review** — the Data Custodian reviews `for_custodian_review.csv`.
4. **Approve or revise** — the Data Owner provides sign-off approval (rows marked
   `Approved` in the review CSV), or the Custodian updates exclusions / AKA and
   re-stages.
5. **Treat** (`azrael treat --approved-csv <file> --stage-run-id <id>`) — the Data
   Custodian executes only the approved treatments.
   - Capture header UDFs (required before any purge).
   - Run treatment scripts; record `TreatedTarget` + `TreatmentSummary`.
   - Export `treatment_header.csv` and `treatment_summary.csv`.
6. **Evidence and report** — `TreatedTarget` / `TreatmentSummary` are the
   enduring evidence; outcome reports go to the Data Owner.

## 3. Business Requirements

Traceability references point to modules/files in this repository
(`core/` = `pyazrael-core`, `cli/` = `pyazrael-cli`, `sqlite|duckdb/` = storage
backends, `config/` = example config CSVs).

| ID | Area | Business requirement | Traceability to Implementation |
| :--- | :--- | :--- | :--- |
| BR-01 | Governance | The Data Owner/s shall approve rules to be implemented including the definitions, alignment with approved data retention timeframes, frequency of deletion etc. prior to treatment of data in scope. | `core/rules.py` (Rule); `config/application_config.csv` |
| BR-02 | Data ownership | Each collection in scope shall have an identifiable Data Custodian responsible for reviewing candidates and executing the approved treatment. Treatment shall proceed only with Data Owner sign-off. Ownership information shall be refreshed for each treatment cycle to reflect changes in accountability as captured in the authoritative governance catalog or CMDB. | `config/application_config.csv` (CIID, CollectionName, DataCustodian*); `core/custodians.py`; `cli` `azrael custodians` |
| BR-03 | Event identification | Shall determine most recent relevant event using approved event sources. Examples of event sources include authoritative systems that record key lifecycle milestones (e.g., last invoice date, last order date, or account closure date). | `core/providers.py` (EventProvider); `EventType.TargetEventScript`; `EventStage`; `core/pipeline.py` `_sync_events` |
| BR-04 | Identity linkage | Eligibility shall consider all linked identifiers belonging to the same entity, so activity recorded against another identifier is not overlooked. | `TargetAka`; `config/also_known_as_config.csv`; `core/rules.py` `resolve_eligibility` |
| BR-05 | Retention eligibility | Shall determine eligibility using jurisdiction and latest relevant event date. Jurisdiction-specific rules shall be independently maintainable, even where the current rules are identical. | `core/rules.py` `determine_eligibility`; `Jurisdiction`; `Rule.outcome` |
| BR-06 | Exclusions | Authorised users shall be able to maintain exclusion of targets from treatment, including their identifier, name, reason and the responsible Data Custodian. Excluded targets shall not proceed to treatment while the exclusion applies. | `ExcludedTargets`; `config/exclusion_config.csv`; `store.get_excluded_target_ids` |
| BR-07 | Record-level scope | Shall identify the repository records eligible for treatment for each eligible target, applying the configured treatment type and applicable record keys and date criteria. | `core/providers.py` (CandidateProvider); `CandidateStage`; `Collection.TreatmentCandidateScript` |
| BR-08 | Pre-treatment review | Data Owners shall receive a repository-specific report identifying the targets and records proposed for treatment, sufficient to support an informed approval decision. | `cli/csv_exporter.py` `write_for_custodian_review`; `for_custodian_review.csv` |
| BR-09 | Approval control | Treatment shall occur only after Data Owner approval. Where the proposed treatment is not correct, the process shall support updating exclusions and reassessing the proposal before proceeding. Only approved identifiers and treatment scope shall be provided for execution. | `cli/main.py` `--approved-csv`, `--approve-all`, `_resolve_approved_pairs`; `stage_run_id`; `csv_exporter.read_approved_candidates` |
| BR-10 | Retained-data protection | Treatment shall remove only the approved records and preserve records required to remain in the archive. The process shall distinguish records proposed for treatment from records to be retained and protect retained archive data from accidental modification or deletion. | `TreatmentSummary` vs `CandidateStage`; ledger idempotency (`skipped_target_ids`); `core/pipeline.py` |
| BR-11 | External treatment | Where a repository cannot be accessed directly to determine events or treated, the tool shall create the approved eligible-target list with applicable date ranges so this can be passed on to other participants (e.g. a SaaS Vendor) so they can identify and treat the records they manage. | `core/pipeline.py` `_run_treatments` (unscripted candidates, `TreatmentScript=None`) |
| BR-12 | Treatment evidence | Shall retain approved treated-target information and treatment summaries sufficient to demonstrate the outcome. Evidence shall distinguish multiple treatment events for the same target. Required header information shall be captured before treatment removes its source data. | `TreatedTarget`; `TreatmentSummary`; `core/providers.py` (HeaderProvider); `cli/csv_exporter.py` `write_treatment_header` |
| BR-13 | External evidence | Other participants (e.g. a SaaS Vendor) shall provide treatment evidence in a standard format identifying the target, repository, collection, number of records treated and treatment date. This evidence shall be incorporated into the treatment summary. | `core/pipeline.py` `_run_treatments` (recording approved unscripted candidates) |
| BR-14 | Outcome reporting | Data Owners shall receive a repository-specific post-treatment report identifying the targets treated and summarising records treated during the relevant treatment period. | `cli/csv_exporter.py` `write_treatment_summary`; `treatment_summary.csv` |
| BR-15 | Configuration traceability | Shall maintain the configuration needed to govern repositories, collections, treatment types, jurisdictions and activity types. Changes shall be versioned so current and previous configurations can be identified. | `ConfigEntryHistory` (EntryRowJson/EntryRowHash); `sqlite|duckdb` `schema.sql`; `config/*.csv` |
| BR-16 | Repeatable operations | Shall have documented, supportable procedures for preparing and running treatment cycles, refreshing configuration and exclusions, producing review reports, executing approved treatment and reporting outcomes. Production and non-production deployment procedures shall support ongoing maintenance. | `README.md`; `Makefile`; `azrael` CLI (`stage`/`treat`/`run`/`custodians`) |
| BR-17 | Repository onboarding | A standard onboarding approach shall define the business and technical work required to onboard additional repositories, including ownership, rules, event sources, record selection, treatment and evidence requirements. | `azrael init` (bundled minimal demo template); entry points (`azrael.rules`, `azrael.providers.*`); config templates |
| BR-18 | Secure and irreversible deletion | Where the approved treatment type is purge, shall permanently and irreversibly delete the approved records based on the data owner approved treatment candidates. | `core/providers.py` (TreatmentProvider).`execute`; purge scripts |

## 4. Glossary

### Domain hierarchy

| Term | Description |
| :--- | :--- |
| Realm | The broad business data domain (e.g. BILLING, SALES). Each Realm has a `RealmHeaderScript` that produces the audit UDFs captured before treatment. |
| Repository | The system that contains data needing assessment for treatment. Carries a Repository Type and a CIID. |
| Repository Type | Broad classification of a repository, e.g. SoR (Source of Record) or SSoR (Single Source of Record). |
| Collection | A logical group of records within a Repository and Jurisdiction that share one treatment. Carries a Data Custodian (`DataCustodianID`/`DataCustodianName`). May carry a `TreatmentCandidateScript` and a `TreatmentScript`. |
| Collection Type | Broad classification of a collection, e.g. Reference Data, Master Data, or Transaction Data. |
| Jurisdiction | The regulatory jurisdiction of a collection (e.g. US, EU, APAC); drives the eligibility rules applied. |
| Target | The ultimate subject of treatment (e.g. a customer, account, or entity), identified by `TargetID`. |
| Target AKA | Links related IDs for the same entity so activity recorded under any identifier is considered during assessment. |

### Process stages

| Term | Description |
| :--- | :--- |
| Event Type | The type of event used to determine eligibility (e.g. 'last_invoice_date', 'last_order_date'). Each may carry a `TargetEventScript`. |
| Event Stage | Activity rows returned by event scripts; truncated each cycle. Input to eligibility determination. |
| Excluded Targets | Target IDs excluded from treatment for a cycle (e.g. Legal Hold), with reason and the responsible Data Custodian. |
| Candidate Stage | Records staged where eligible targets have data; reviewed by the Data Custodian; truncated each cycle. |
| Treated Target | The enduring record retained after treatment (`TargetID`, name, Realm, `UDF_01`–`UDF_10`). |
| Treatment Summary | The treatment outcome per collection for a target (e.g. number of records treated). |

### Treatment and evidence

| Term | Description |
| :--- | :--- |
| Treatment Type | The treatment applied to a collection, e.g. Purge or De-Identify. |
| Treatment | How remediation is applied to a collection (e.g. De-Identify or Purge), executed by a `TreatmentScript`. |
| User Defined Field (UDF) | Maps `UDF_01`–`UDF_10` to a business field name per Realm; captured as header evidence before purge. |

### People and configuration

| Term | Description |
| :--- | :--- |
| Data Owner | The governance role that sets and approves the retention rules/definitions and provides the sign-off approval before treatment. Receives the review and outcome reports. |
| Data Custodian | The collection-level accountable person (`DataCustodianID`/`DataCustodianName`) who reviews candidates and executes the approved treatment; must obtain Data Owner sign-off before executing. |
| CIID | A configuration item or repository-level identifier in the application config. Custodians are assigned per collection, so the custodian registry is keyed on (CIID, CollectionName); collections within one repository may have different custodians. |
| Config Entry History | Tracks configuration loaded into the tool over time (audit). `EntryRowJson` holds the loaded row; `EntryRowHash` (SHA256) detects duplicates. |

### Implementation concepts

| Term | Description |
| :--- | :--- |
| Provider | A source-system adapter implementing one of four protocols: Event, Candidate, Header, or Treatment. Discovered via entry points. |
| Rule Set | A named list of eligibility `Rule`s, provided by a plugin via the `azrael.rules` entry point. |
| stage_run_id | An identifier tying a stage run to its treatment, ensuring treatment operates on the current eligibility evaluation. |
| Storage Backend | Where Azrael persists data: `sqlite` (single database file) or `duckdb` (Parquet files). |

## 5. Realm Treatment Hierarchy

This is similar to how a traditional physical archive was managed:

| Diagram Layer | Physical Archive Analogy |
| :--- | :--- |
| Realm | A locked room containing filing cabinets that belong to one business area (e.g. SALES) |
| Repository | A filing cabinet managed by a section within the business area (e.g. CRM) |
| Collection | A drawer in the filing cabinet (e.g. ACCOUNTS), the responsibility of one Data Custodian (the Data Owner approves the rules for that drawer) |
| Jurisdiction | A partition in a drawer of a filing cabinet, classifying into e.g. country |
| Target | The particular e.g. customer you are searching for |
| Target AKA | A cross-reference card — the same customer under another account number, so activity recorded under any identifier is considered |
| Rules | A way to locate certain e.g. aged records for a Target based on events like last transaction date and time |
| Candidate | The set of information you retrieve that meets the criteria of the Rules |
| Excluded Targets | A legal-hold flag on the file — the target is held back from treatment while the exclusion applies |
| Treatment | The approved method to treat records that need to be purged or de-identified, e.g. shred or redact |
| Treatment Header and Summary | The written evidence you would preserve to confirm treatment has been enacted |

## 6. Appendix A: External treatment and evidence (BR-11, BR-13)

Where a repository cannot be accessed directly, Azrael models it as an
**unscripted candidate** (`TreatmentScript = None`). Such candidates are only
recorded as treated when approved via `--approved-csv` (Data Owner sign-off);
the purge is performed externally by the other participant.

### A.1 Eligible-target handoff (outbound)

The staged candidates (`for_custodian_review.csv`) carry the approved
target/collection scope, jurisdiction, and source date ranges
(`SourceQueryStartDate`/`SourceQueryEndDate`) that can be passed to the other
participant.

### A.2 External evidence (inbound)

The other participant confirms treatment; Azrael records the approved
unscripted candidate into `TreatedTarget` / `TreatmentSummary`, which then
appears in `treatment_summary.csv` (BR-13, BR-14).

## 7. Appendix B: Supporting artifacts

| Artifact | Related Requirement | Location |
| :--- | :--- | :--- |
| Configuration schemas | BR-15 | `packages/azrael-sqlite/.../sql/schema.sql`, `packages/azrael-duckdb/.../sql/schema.sql` |
| Example config CSVs | BR-15, BR-17 | `packages/azrael-cli/src/azrael/templates/minimal/config/` (bundled, scaffolded via `azrael init`) |
| Example plugin (onboarding template) | BR-17 | `packages/azrael-cli/src/azrael/templates/minimal/` (bundled, scaffolded via `azrael init`); `examples/azrael-minimal-demo/` (documentation) |
| Pre-treatment report | BR-08 | `for_custodian_review.csv` (`cli/csv_exporter.py`) |
| Post-treatment report | BR-14 | `treatment_summary.csv` (`cli/csv_exporter.py`) |
| Operational runbook | BR-16 | `README.md`, `Makefile` |
| External evidence standard | BR-13 | Appendix A.2 |
