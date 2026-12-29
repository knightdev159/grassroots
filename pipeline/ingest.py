"""Raw landing: put files into the database exactly as received.

Nothing here interprets the data. Values stay as the text the partner sent,
keyed by the file's content hash and the row's position, so any clean row can
be traced to the exact bytes it came from and the run that loaded them.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
from psycopg.types.json import Jsonb

from . import contract
from .config import CROSSWALK_COLUMNS


@dataclass
class LoadEvent:
    kind: str
    file_name: str
    file_sha256: str
    outcome: str  # loaded | already_loaded | held
    rows_in: int
    findings: list[dict]


def _decode(raw: bytes) -> str:
    # utf-8-sig also strips a byte-order mark if the partner's tool adds one.
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252")


def _read_csv(text: str) -> tuple[list[str], list[dict], int]:
    """Return (header, rows as header->value dicts, count of ragged rows)."""
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = [h.strip() for h in next(reader)]
    except StopIteration:
        return [], [], 0
    rows, ragged = [], 0
    for values in reader:
        if not values:
            continue  # blank line
        if len(values) != len(header):
            ragged += 1
        padded = values + [None] * (len(header) - len(values))
        row = dict(zip(header, padded))
        if len(values) > len(header):
            row["_extra_fields"] = values[len(header):]
        rows.append(row)
    return header, rows, ragged


def land_delivery(conn: psycopg.Connection, load_run_id: int, path: Path) -> LoadEvent:
    """Land one partner delivery. Loading the same bytes again changes nothing."""
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    header, rows, ragged = _read_csv(_decode(raw))
    findings = contract.check_delivery(header, rows, ragged)
    status = "passed" if contract.passed(findings) else "held"

    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM raw.delivery_file WHERE file_sha256 = %s", (sha,))
        if cur.fetchone():
            # Same content as before. Re-evaluate the contract only, so a file
            # held under an old rule is released once the rule is fixed.
            cur.execute(
                "UPDATE raw.delivery_file SET contract_status = %s, contract_findings = %s WHERE file_sha256 = %s",
                (status, Jsonb(findings), sha))
            outcome = "already_loaded"
        else:
            cur.execute(
                """INSERT INTO raw.delivery_file
                       (file_sha256, file_name, byte_size, row_count, header,
                        contract_status, contract_findings, first_load_run_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (sha, path.name, len(raw), len(rows), header, status, Jsonb(findings), load_run_id))
            with cur.copy("COPY raw.partner_break_row (file_sha256, row_number, payload) FROM STDIN") as copy:
                for number, row in enumerate(rows, start=1):
                    copy.write_row((sha, number, json.dumps(row, ensure_ascii=False)))
            outcome = "loaded"
    if status == "held":
        outcome = "held"
    return LoadEvent("delivery", path.name, sha, outcome, len(rows), findings)


def _store_reference(cur, load_run_id: int, kind: str, path: Path, raw: bytes) -> tuple[str, bool]:
    sha = hashlib.sha256(raw).hexdigest()
    cur.execute(
        """INSERT INTO raw.reference_file (file_sha256, kind, file_name, content, first_load_run_id)
           VALUES (%s, %s, %s, %s, %s) ON CONFLICT (file_sha256) DO NOTHING""",
        (sha, kind, path.name, _decode(raw), load_run_id))
    return sha, cur.rowcount == 1


def load_pastures(conn: psycopg.Connection, load_run_id: int, path: Path) -> LoadEvent:
    """Replace ref.pasture with the PastureMap export (current state of the map)."""
    raw = path.read_bytes()
    features = json.loads(_decode(raw))["features"]

    timezones: dict[str, set[str]] = {}
    for feature in features:
        props = feature["properties"]
        try:
            ZoneInfo(props["ranch_timezone"])
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise ValueError(f"pasture {props.get('pasture_id')}: unusable ranch_timezone") from exc
        timezones.setdefault(props["ranch_id"], set()).add(props["ranch_timezone"])
    conflicting = {ranch: zones for ranch, zones in timezones.items() if len(zones) > 1}
    if conflicting:
        raise ValueError(f"ranches with more than one time zone: {conflicting}")

    with conn.cursor() as cur:
        sha, is_new = _store_reference(cur, load_run_id, "pastures", path, raw)
        cur.execute("TRUNCATE ref.pasture")
        for feature in features:
            props = feature["properties"]
            cur.execute(
                """INSERT INTO ref.pasture (pasture_id, ranch_id, ranch_name, ranch_timezone, pasture_name,
                                            valid_from, valid_to, geom, source_file_sha256)
                   VALUES (%s, %s, %s, %s, %s, %s, %s,
                           ST_Multi(ST_CollectionExtract(ST_MakeValid(
                               ST_SetSRID(ST_Force2D(ST_GeomFromGeoJSON(%s)), 4326)), 3)),
                           %s)""",
                (props["pasture_id"], props["ranch_id"], props["ranch_name"], props["ranch_timezone"],
                 props["pasture_name"], props["valid_from"], props.get("valid_to"),
                 json.dumps(feature["geometry"]), sha))
    return LoadEvent("pastures", path.name, sha, "loaded" if is_new else "already_loaded", len(features), [])


def load_crosswalk(conn: psycopg.Connection, load_run_id: int, path: Path) -> LoadEvent:
    """Replace ref.mob_crosswalk with the hand-maintained mob -> herd file."""
    raw = path.read_bytes()
    header, rows, _ = _read_csv(_decode(raw))
    missing = [c for c in CROSSWALK_COLUMNS if c not in header]
    if missing:
        raise ValueError(f"crosswalk is missing columns {missing}")

    with conn.cursor() as cur:
        sha, is_new = _store_reference(cur, load_run_id, "crosswalk", path, raw)
        cur.execute("TRUNCATE ref.mob_crosswalk")
        for row in rows:
            if not (row["partner_mob_name"] or "").strip() or not (row["pm_herd_id"] or "").strip():
                continue  # hand-edited file: skip half-filled lines
            updated_at = (row.get("updated_at") or "").strip()
            cur.execute(
                """INSERT INTO ref.mob_crosswalk (partner_mob_name, mob_key, pm_herd_id, pm_herd_name,
                                                  updated_by, updated_at, source_file_sha256)
                   VALUES (%s, core.mob_key(%s), %s, %s, %s, %s, %s)""",
                (row["partner_mob_name"], row["partner_mob_name"], row["pm_herd_id"].strip(),
                 (row["pm_herd_name"] or "").strip(), row.get("updated_by"),
                 updated_at if re.fullmatch(r"\d{4}-\d{2}-\d{2}", updated_at) else None, sha))
    return LoadEvent("crosswalk", path.name, sha, "loaded" if is_new else "already_loaded", len(rows), [])
