"""Filesystem locations of the synthetic config CSVs.

The CSVs live under ``synthetic_config/`` next to this module; the pipeline
tests seed their stores from these paths instead of the reference
(SALES/BILLING-domain) config.
"""

from __future__ import annotations

from pathlib import Path

__all__ = [
    "SYNTHETIC_AKA_CSV",
    "SYNTHETIC_APP_CONFIG_CSV",
    "SYNTHETIC_CONFIG_DIR",
    "SYNTHETIC_EXCLUDES_CSV",
    "SYNTHETIC_UDF_CSV",
]

SYNTHETIC_CONFIG_DIR = Path(__file__).resolve().parent / "synthetic_config"

SYNTHETIC_APP_CONFIG_CSV = SYNTHETIC_CONFIG_DIR / "application_config.csv"
SYNTHETIC_UDF_CSV = SYNTHETIC_CONFIG_DIR / "user_defined_fields.csv"
SYNTHETIC_EXCLUDES_CSV = SYNTHETIC_CONFIG_DIR / "exclusion_config.csv"
SYNTHETIC_AKA_CSV = SYNTHETIC_CONFIG_DIR / "also_known_as_config.csv"