"""Source-system adapters for the minimal Azrael plugin example.

Two realms -- BILLING (invoice system) and SALES (CRM system) -- share the
same customers, so a purged customer is treated in both. Each realm's
adapters live in their own module:

* ``billing`` -- invoice system
* ``sales`` -- CRM system

Each realm has one adapter per provider protocol in ``azrael.core.providers``:
event (activity dates), candidate (records to purge), header (audit UDFs), and
treatment (the purge itself).

Each class accepts exactly the script name it is registered under in
``pyproject.toml``; a mismatch is an error rather than a silent fallback.
Rows are plain dictionaries -- tuple rows aligned positionally to the
``azrael.core.providers`` headers are an alternative shape for
spreadsheet-shaped fixtures.
Surrogate IDs (``EventTypeID``, ``RepositoryID``, ``CollectionID``,
``JurisdictionID``) are deliberately left unset: the pipeline backfills them
from the resolved config context, so the fixtures stay correct under any
``application_config.csv`` row order.
"""

QUERY_DATE = "2026-12-01"

# (TargetID, customer name, last invoice date, archived invoice count,
#  last order date, archived sales order count). The same customers appear
#  in both the BILLING and SALES realms.
CUSTOMER_FIXTURES = [
    ("CUST-001", "Acme Corp", "2015-03-10", 214, "2015-01-20", 180),
    ("CUST-002", "Globex", "2026-06-01", 3, "2026-04-15", 5),
    ("CUST-003", "Initech", "2012-11-30", 97, "2012-09-10", 75),
]


def _require_script(script_name: str, expected: str) -> None:
    """Guard the script-name contract so an entry point cannot be mis-wired."""
    if script_name != expected:
        raise ValueError(
            f'Expected script name "{expected}" but received "{script_name}"'
        )