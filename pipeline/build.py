"""Schema setup and the full rebuild of core and mart from raw."""

from __future__ import annotations

import hashlib
from pathlib import Path

import psycopg

from .config import REPO_ROOT, SQL_DIR

SCHEMA_FILES = ["00_schema.sql", "40_views.sql"]
BUILD_FILES = ["10_break.sql", "20_herd_mapping.sql", "30_pasture_grazing.sql"]

# Derived tables, in an order TRUNCATE accepts. raw and ref are never truncated here.
DERIVED_TABLES = [
    "mart.pasture_grazing_record",
    "mart.unassigned_grazing",
    "core.break_pasture_portion",
    "core.break_quarantine",
    "core.herd_break",
    "core.break_source",
    "core.break_rejected",
    "core.break",
]

# Tables whose content defines "the result", with the order that makes the
# hash independent of physical row order.
FINGERPRINT_TABLES = {
    "core.break": "break_id",
    "core.break_source": "file_sha256, row_number",
    "core.break_rejected": "file_sha256, row_number",
    "core.herd_break": "break_id",
    "core.break_quarantine": "break_id",
    "core.break_pasture_portion": "break_id, slice_start_utc, pasture_id",
    "mart.pasture_grazing_record": "record_id",
    "mart.unassigned_grazing": "break_id, slice_start_utc",
}


def ensure_schema(conn: psycopg.Connection) -> None:
    for name in SCHEMA_FILES:
        conn.execute((SQL_DIR / name).read_text(encoding="utf-8"))


def reset(conn: psycopg.Connection) -> None:
    """Drop everything the pipeline owns. Used by tests and `pipeline reset`."""
    conn.execute("DROP SCHEMA IF EXISTS ops, mart, core, ref, raw CASCADE")


def rebuild(conn: psycopg.Connection) -> None:
    """Rebuild every derived table from raw + ref.

    Runs inside the caller's transaction: readers see the old tables until the
    commit and the new ones after it, never a half-built state.
    """
    conn.execute("TRUNCATE " + ", ".join(DERIVED_TABLES))
    for name in BUILD_FILES:
        conn.execute((SQL_DIR / name).read_text(encoding="utf-8"))


def code_fingerprint() -> str:
    """Hash of the code that defines the transformation (works without git)."""
    digest = hashlib.sha256()
    files = sorted((REPO_ROOT / "pipeline").glob("*.py")) + sorted(SQL_DIR.glob("*.sql"))
    for path in files:
        digest.update(path.name.encode())
        digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()[:16]


def input_fingerprint(conn: psycopg.Connection, code: str) -> str:
    """Hash of everything the outputs depend on: deliveries used, reference data, rules, code."""
    row = conn.execute(
        """SELECT coalesce((SELECT string_agg(file_sha256, ',' ORDER BY file_sha256)
                            FROM raw.delivery_file WHERE contract_status = 'passed'), '')
                  || '|' || coalesce((SELECT string_agg(DISTINCT source_file_sha256, ',') FROM ref.pasture), '')
                  || '|' || coalesce((SELECT string_agg(DISTINCT source_file_sha256, ',') FROM ref.mob_crosswalk), '')
                  || '|' || (SELECT c::text FROM core.rule_config c)""").fetchone()
    return hashlib.sha256((row[0] + "|" + code).encode()).hexdigest()[:16]


def output_fingerprint(conn: psycopg.Connection) -> str:
    """Hash of the derived tables. Two runs agree on the data iff these match."""
    digest = hashlib.sha256()
    for table, order_by in FINGERPRINT_TABLES.items():
        row = conn.execute(
            f"SELECT coalesce(md5(string_agg(md5(t::text), '' ORDER BY {order_by})), 'empty') FROM {table} t"
        ).fetchone()
        digest.update(f"{table}={row[0]};".encode())
    return digest.hexdigest()[:16]
