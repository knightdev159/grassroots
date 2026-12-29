"""Contract check for a partner delivery, run before anything reaches core/mart.

The partner does not document the format and can change it without notice.
A delivery that breaks the contract is still landed in raw (we never lose what
we were sent) but is marked ``held``: the build ignores it, so PastureMap keeps
serving the last good data until a person has looked at it.

Two kinds of finding:
  error    the file is held
  warning  the file passes; the finding is recorded on the delivery

Pure Python, no database, so it can run at the edge (e.g. in the Lambda that
receives the email) before a file is accepted.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime
from statistics import median

from .config import PARTNER_COLUMNS

TIMESTAMP_RE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\s*$")
NUMBER_RE = re.compile(r"^\s*-?\d+(\.\d+)?\s*$")
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"

MAX_UNPARSEABLE_SHARE = 0.05      # more than this many bad rows is a format change, not bad rows
AREA_RATIO_RANGE = (0.8, 1.25)    # median reported acres / polygon acres (hectares would be 0.40)
MAX_DURATION_DRIFT_MINUTES = 90   # median |end - start - reported|; allows a DST hour


def _polygon_acres(geojson_text: str) -> float | None:
    """Approximate area of a GeoJSON polygon's outer ring, in acres.

    Local equirectangular projection: accurate to well under 1% at ranch scale,
    which is plenty for spotting a unit change. Exact areas come from PostGIS.
    """
    try:
        geometry = json.loads(geojson_text)
        if geometry.get("type") != "Polygon":
            return None
        ring = geometry["coordinates"][0]
        if len(ring) < 4:
            return None
        lat0 = sum(point[1] for point in ring) / len(ring)
        if not all(-180 <= p[0] <= 180 and -90 <= p[1] <= 90 for p in ring):
            return None
        kx = 111_320.0 * math.cos(math.radians(lat0))
        ky = 110_574.0
        twice_area = 0.0
        for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
            twice_area += (x1 * kx) * (y2 * ky) - (x2 * kx) * (y1 * ky)
        return abs(twice_area) / 2 / 4046.8564224
    except (ValueError, TypeError, KeyError, IndexError):
        return None


def _finding(level: str, code: str, detail: str) -> dict:
    return {"level": level, "code": code, "detail": detail}


def check_delivery(header: list[str], rows: list[dict], ragged_rows: int = 0) -> list[dict]:
    """Return the findings for one delivery. No ``error`` findings = passed."""
    findings: list[dict] = []

    missing = [c for c in PARTNER_COLUMNS if c not in header]
    extra = [c for c in header if c not in PARTNER_COLUMNS]
    if missing:
        findings.append(_finding(
            "error", "columns_missing",
            f"missing {missing}; unexpected {extra} (a rename shows up as one of each)"))
    elif extra:
        findings.append(_finding("warning", "columns_added", f"new columns {extra} are landed but not used"))

    if not rows:
        findings.append(_finding("error", "empty_file", "no data rows"))
    if ragged_rows:
        findings.append(_finding("error", "ragged_rows", f"{ragged_rows} rows have the wrong number of fields"))
    if missing or not rows:
        return findings  # the value checks below need every column

    unparseable = 0
    area_ratios: list[float] = []
    duration_drifts: list[float] = []
    keys_seen: set[tuple[str, str]] = set()
    duplicate_keys = 0

    for row in rows:
        timestamps_ok = all(
            TIMESTAMP_RE.match(row[c] or "")
            for c in ("activated_at_utc", "grazing_start_date", "grazing_end_date"))
        numbers_ok = all(
            NUMBER_RE.match(row[c] or "")
            for c in ("grazing_duration_minutes", "total_grazing_area_acres", "number_of_cattle_present"))
        acres = _polygon_acres(row["shape_geojson"] or "")
        if not (timestamps_ok and numbers_ok and acres):
            unparseable += 1
            continue

        key = (row["ranch_name"].strip().lower(), row["activated_at_utc"].strip())
        duplicate_keys += key in keys_seen
        keys_seen.add(key)

        reported_acres = float(row["total_grazing_area_acres"])
        if reported_acres > 0:
            area_ratios.append(reported_acres / acres)
        start = datetime.strptime(row["grazing_start_date"].strip().replace("T", " "), TIMESTAMP_FORMAT)
        end = datetime.strptime(row["grazing_end_date"].strip().replace("T", " "), TIMESTAMP_FORMAT)
        wall_minutes = (end - start).total_seconds() / 60
        duration_drifts.append(abs(wall_minutes - float(row["grazing_duration_minutes"])))

    if unparseable / len(rows) > MAX_UNPARSEABLE_SHARE:
        findings.append(_finding(
            "error", "values_unparseable",
            f"{unparseable} of {len(rows)} rows have a timestamp, number or shape we cannot read "
            "(timestamp format or geometry encoding changed?)"))
    elif unparseable:
        findings.append(_finding(
            "warning", "rows_unparseable", f"{unparseable} rows cannot be read and will be rejected individually"))

    if duplicate_keys:
        # Break identity is ranch + activation time. If that stops being unique
        # inside one file, our dedupe would silently merge different breaks.
        findings.append(_finding(
            "error", "break_key_not_unique",
            f"{duplicate_keys} rows repeat a (ranch_name, activated_at_utc) already in this file"))

    if area_ratios:
        ratio = median(area_ratios)
        if not AREA_RATIO_RANGE[0] <= ratio <= AREA_RATIO_RANGE[1]:
            findings.append(_finding(
                "error", "area_unit_drift",
                f"median total_grazing_area_acres / polygon acres is {ratio:.3f}, expected about 1 "
                "(0.40 would mean hectares)"))
    if duration_drifts:
        drift = median(duration_drifts)
        if drift > MAX_DURATION_DRIFT_MINUTES:
            findings.append(_finding(
                "error", "duration_unit_drift",
                f"grazing_duration_minutes disagrees with end - start by a median of {drift:.0f} minutes "
                "(unit or time zone changed?)"))

    return findings


def passed(findings: list[dict]) -> bool:
    return not any(f["level"] == "error" for f in findings)
