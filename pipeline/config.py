"""Settings. Everything can be overridden from the environment or the CLI."""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SQL_DIR = REPO_ROOT / "sql"
DATA_DIR = REPO_ROOT / "data"

# Matches docker-compose.yml. Local-only credentials.
DEFAULT_DATABASE_URL = "postgresql://grc:grc_local_only@localhost:5432/collars"


def database_url() -> str:
    return os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)


# Files in the data directory.
DELIVERY_GLOB = "*GrazingHistory*.csv"
PASTURES_FILE = "pasturemap_pastures.geojson"
CROSSWALK_FILE = "partner_mob_crosswalk.csv"

# The partner export as we receive it today. This is the contract.
PARTNER_COLUMNS = [
    "activated_at_utc",
    "ranch_name",
    "mob_name",
    "grazing_start_date",
    "grazing_end_date",
    "grazing_duration_minutes",
    "total_grazing_area_acres",
    "new_grazing_area_acres",
    "number_of_cattle_present",
    "shape_geojson",
]

CROSSWALK_COLUMNS = ["partner_mob_name", "pm_herd_id", "pm_herd_name"]
