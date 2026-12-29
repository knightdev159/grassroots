"""Test setup: a throwaway database next to the dev one, and builders for small
synthetic deliveries so each rule is tested on data where the answer is obvious.

Tests need PostGIS. Start it with `docker compose up -d --wait` (or point
DATABASE_URL at any Postgres with PostGIS where you may create a database).
"""

from __future__ import annotations

import csv
import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from pipeline import build
from pipeline.config import PARTNER_COLUMNS, database_url
from pipeline.contract import _polygon_acres
from pipeline.runner import run

DATA = Path(__file__).resolve().parent.parent / "data"
ALL_TIME = DATA / "DryCreekGrazingHistoryAllTime.csv"
AUG_SEP = DATA / "DryCreekGrazingHistory_2026-08-05_to_2026-09-05.csv"
SEP_OCT = DATA / "DryCreekGrazingHistory_2026-09-05_to_2026-10-05.csv"

TZ = "America/Chicago"
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


@pytest.fixture(scope="session")
def test_db_url() -> str:
    """Create `<dbname>_test` once, so tests never touch the dev database."""
    if os.environ.get("TEST_DATABASE_URL"):
        return os.environ["TEST_DATABASE_URL"]
    base = database_url()
    test_name = conninfo_to_dict(base)["dbname"] + "_test"
    with psycopg.connect(base, autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (test_name,)).fetchone()
        if not exists:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(test_name)))
    return make_conninfo(base, dbname=test_name)


class Db:
    """A clean database plus the two things every test does: run and query."""

    def __init__(self, url: str):
        self.url = url

    def run(self, deliveries, pastures=None, crosswalk=None):
        return run(deliveries=[Path(p) for p in deliveries],
                   pastures=pastures or DATA / "pasturemap_pastures.geojson",
                   crosswalk=crosswalk or DATA / "partner_mob_crosswalk.csv",
                   db_url=self.url)

    def reset(self) -> None:
        with psycopg.connect(self.url, autocommit=True) as conn:
            build.reset(conn)

    def query(self, statement: str, params=None) -> list[dict]:
        """Rows as dicts, timestamps in UTC, numerics as floats."""
        with psycopg.connect(self.url, row_factory=dict_row) as conn:
            conn.execute("SET timezone = 'UTC'")
            rows = conn.execute(statement, params).fetchall()
        return [{k: float(v) if isinstance(v, Decimal) else v for k, v in row.items()} for row in rows]

    def value(self, statement: str, params=None):
        return next(iter(self.query(statement, params)[0].values()))


@pytest.fixture
def db(test_db_url) -> Db:
    database = Db(test_db_url)
    database.reset()
    return database


# ----------------------------------------------------------------- synthetic ranch
# Two square pastures side by side, sharing the fence at longitude -99.35:
#
#        -99.36        -99.35        -99.34
#   30.61   +-------------+-------------+
#           |   West      |    East     |
#   30.60   +-------------+-------------+


def rect(lon_min: float, lon_max: float, lat_min: float = 30.60, lat_max: float = 30.61) -> dict:
    return {"type": "Polygon", "coordinates": [[
        [lon_min, lat_min], [lon_min, lat_max], [lon_max, lat_max], [lon_max, lat_min], [lon_min, lat_min]]]}


def brk(mob: str, start: str, end: str, head: int, shape: dict, **overrides) -> dict:
    """One partner row, internally consistent unless a field is overridden."""
    def instant(local: str) -> datetime:
        return datetime.strptime(local, TIME_FORMAT).replace(tzinfo=ZoneInfo(TZ)).astimezone(timezone.utc)

    elapsed = instant(end) - instant(start)
    shape_text = json.dumps(shape)
    row = {
        "activated_at_utc": start,
        "ranch_name": "Test Ranch",
        "mob_name": mob,
        "grazing_start_date": start,
        "grazing_end_date": end,
        "grazing_duration_minutes": str(int(elapsed.total_seconds() // 60)),
        "total_grazing_area_acres": f"{_polygon_acres(shape_text):.3g}",
        "new_grazing_area_acres": "0",
        "number_of_cattle_present": str(head),
        "shape_geojson": shape_text,
    }
    row.update(overrides)
    return row


@pytest.fixture
def ranch(tmp_path):
    """Writers for the synthetic ranch's files."""

    class Ranch:
        def pastures(self, features: list[tuple] | None = None) -> Path:
            features = features or [
                ("PAS-W", "West", rect(-99.36, -99.35), "2020-01-01T00:00:00Z", None),
                ("PAS-E", "East", rect(-99.35, -99.34), "2020-01-01T00:00:00Z", None),
            ]
            path = tmp_path / "pastures.geojson"
            path.write_text(json.dumps({"type": "FeatureCollection", "features": [
                {"type": "Feature", "geometry": geometry, "properties": {
                    "ranch_id": "RCH-T", "ranch_name": "Test Ranch", "ranch_timezone": TZ,
                    "pasture_id": pasture_id, "pasture_name": name,
                    "valid_from": valid_from, "valid_to": valid_to}}
                for pasture_id, name, geometry, valid_from, valid_to in features]}), encoding="utf-8")
            return path

        def crosswalk(self, mapping: dict[str, str] | None = None) -> Path:
            mapping = mapping if mapping is not None else {"Hfrs": "HRD-1"}
            path = tmp_path / "crosswalk.csv"
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(["partner_mob_name", "pm_herd_id", "pm_herd_name", "updated_by", "updated_at"])
                for mob, herd in mapping.items():
                    writer.writerow([mob, herd, f"Herd {herd}", "test", "2026-01-01"])
            return path

        def delivery(self, name: str, rows: list[dict], columns: list[str] | None = None) -> Path:
            path = tmp_path / name
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle, quoting=csv.QUOTE_MINIMAL)
                writer.writerow(columns or PARTNER_COLUMNS)
                for row in rows:
                    writer.writerow([row[c] for c in PARTNER_COLUMNS])
            return path

    return Ranch()
