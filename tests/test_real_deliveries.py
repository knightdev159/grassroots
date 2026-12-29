"""Tests on the three real deliveries: the properties the brief asks for."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from conftest import ALL_TIME, AUG_SEP, SEP_OCT


@pytest.fixture
def loaded(db):
    db.run([ALL_TIME, AUG_SEP, SEP_OCT])
    return db


def test_any_load_order_and_a_repeated_file_give_identical_tables(db):
    """Requirement 2: order must not matter, and loading a file twice must not either."""
    together = db.run([ALL_TIME, AUG_SEP, SEP_OCT]).output_fingerprint

    # A fresh database, one file per run, newest first, with one file repeated.
    db.reset()
    for delivery in (SEP_OCT, AUG_SEP, ALL_TIME, AUG_SEP):
        one_by_one = db.run([delivery]).output_fingerprint

    assert one_by_one == together
    assert db.value("SELECT count(*) FROM raw.partner_break_row") == 687 + 78 + 82
    assert db.value("SELECT count(*) FROM core.break") == 782


def test_every_break_is_either_mapped_or_quarantined_never_both(loaded):
    counts = loaded.query("""
        SELECT (SELECT count(*) FROM core.break)            AS breaks,
               (SELECT count(*) FROM core.herd_break)       AS mapped,
               (SELECT count(*) FROM core.break_quarantine) AS quarantined,
               (SELECT count(*) FROM core.herd_break h JOIN core.break_quarantine q USING (break_id)) AS both""")[0]
    assert counts == {"breaks": 782, "mapped": 719, "quarantined": 63, "both": 0}

    by_herd = {r["pm_herd_id"]: r["n"] for r in loaded.query(
        "SELECT pm_herd_id, count(*) AS n FROM core.herd_break GROUP BY 1")}
    # 'NORTH ' and 'Bulls ' only match the crosswalk after trimming and ignoring case.
    assert by_herd == {"HRD-201": 164, "HRD-202": 171, "HRD-203": 198, "HRD-204": 186}

    suggestions = {r["partner_mob_name"]: r["suggested_pm_herd_id"] for r in loaded.query(
        "SELECT partner_mob_name, suggested_pm_herd_id FROM ops.quarantine_summary")}
    assert suggestions == {
        "Calved hfrs": "HRD-202",   # took over from Hfrs seconds after its last break, same head count
        "FApairs": "HRD-203",       # took over from FA Pairs
        "(blank)": "HRD-203",       # fills a four-day hole in FA Pairs
        "DON’T USE": None, "North day 2": None, "Mob - 1.": None,
    }


def test_local_wall_times_become_the_right_utc_instants(loaded):
    def start_utc(local: str) -> datetime:
        return loaded.value("SELECT start_utc FROM core.break WHERE start_local = %s", (local,))

    # Summer: Central Daylight Time is UTC-5. Winter: Central Standard Time is UTC-6.
    assert start_utc("2026-08-31 11:47:12") == datetime(2026, 8, 31, 16, 47, 12, tzinfo=timezone.utc)
    assert start_utc("2026-01-24 07:14:52") == datetime(2026, 1, 24, 13, 14, 52, tzinfo=timezone.utc)

    # 01:37 on the night clocks went back happened twice. Only the second one
    # (standard time) agrees with the partner's own duration for the break.
    row = loaded.query("""SELECT start_utc, flags, duration_minutes, duration_minutes_reported
                          FROM core.break WHERE start_local = '2025-11-02 01:37:12'""")[0]
    assert row["start_utc"] == datetime(2025, 11, 2, 7, 37, 12, tzinfo=timezone.utc)
    assert "time_ambiguous_resolved_by_duration" in row["flags"]

    # Once converted, every break's length agrees with the partner's reported
    # minutes, including the seven that span a daylight-saving change.
    assert loaded.value("SELECT count(*) FROM core.break WHERE 'duration_mismatch' = ANY (flags)") == 0
    assert loaded.value(
        "SELECT max(abs(duration_minutes - duration_minutes_reported)) FROM core.break") < 1


def test_a_break_sent_twice_under_two_mob_names_is_one_break(loaded):
    """The partner renamed NORTH to North Group retroactively; identity must not use the name."""
    row = loaded.query("""SELECT break_id, partner_mob_name, n_deliveries, changed_columns, source_file_name
                          FROM core.break WHERE partner_activated_at = '2026-08-05 06:39:48'""")
    assert len(row) == 1
    row = row[0]
    assert row["partner_mob_name"] == "North Group"          # newest delivery wins
    assert row["source_file_name"] == AUG_SEP.name
    assert row["n_deliveries"] == 2
    assert row["changed_columns"] == ["mob_name"]

    sources = loaded.query("""SELECT f.file_name, s.is_winner FROM core.break_source s
                              JOIN raw.delivery_file f USING (file_sha256)
                              WHERE s.break_id = %s ORDER BY s.is_winner""", (row["break_id"],))
    assert sources == [{"file_name": ALL_TIME.name, "is_winner": False},
                       {"file_name": AUG_SEP.name, "is_winner": True}]


def test_animal_days_are_conserved_from_breaks_to_grazing_records(loaded):
    """Splitting, trimming and grouping must never create or lose grazing."""
    totals = loaded.query("""
        SELECT (SELECT sum(animal_days) FROM core.herd_break)            AS breaks,
               (SELECT sum(animal_days) FROM core.break_pasture_portion) AS in_pastures,
               (SELECT sum(animal_days) FROM mart.unassigned_grazing)    AS outside,
               (SELECT sum(animal_days) FROM mart.pasture_grazing_record) AS records""")[0]
    assert totals["breaks"] > 80_000
    assert abs(totals["breaks"] - totals["in_pastures"] - totals["outside"]) < 0.001
    assert abs(totals["records"] - totals["in_pastures"]) < 0.5   # records are rounded to 2 dp

    # A herd is never counted in two places at once.
    assert loaded.value("""
        SELECT count(*) FROM core.herd_break a JOIN core.herd_break b
          ON a.pm_herd_id = b.pm_herd_id AND a.break_id < b.break_id
         AND a.start_utc < b.effective_end_utc AND b.start_utc < a.effective_end_utc""") == 0


def test_a_break_active_while_a_pasture_is_split_is_cut_at_the_change(loaded):
    """Creek Trap became Creek Trap North + South at 2026-06-01T05:00Z, mid-break for the bulls."""
    change = datetime(2026, 6, 1, 5, 0, tzinfo=timezone.utc)
    portions = loaded.query("""
        SELECT p.pasture_name, p.slice_start_utc, p.slice_end_utc
        FROM core.break_pasture_portion p JOIN core.break b USING (break_id)
        WHERE b.start_local = '2026-05-31 18:13:00' ORDER BY p.slice_start_utc, p.pasture_name""")
    assert [(p["pasture_name"], p["slice_start_utc"] < change) for p in portions] == [
        ("Creek Trap", True), ("Creek Trap North", False), ("Creek Trap South", False)]
    assert portions[0]["slice_end_utc"] == change
    assert all(p["slice_start_utc"] == change for p in portions[1:])

    # No grazing is ever attributed to a pasture outside its validity window.
    assert loaded.value("""
        SELECT count(*) FROM core.break_pasture_portion p
        WHERE NOT EXISTS (SELECT 1 FROM ref.pasture pa
                          WHERE pa.pasture_id = p.pasture_id AND pa.valid_from <= p.slice_start_utc
                            AND (pa.valid_to IS NULL OR pa.valid_to >= p.slice_end_utc))""") == 0


def test_every_output_row_traces_back_to_a_raw_row_and_load_run(loaded):
    # Every raw row is accounted for: it describes a break or it was rejected with a reason.
    assert loaded.value("""
        SELECT count(*) FROM raw.partner_break_row r
        WHERE NOT EXISTS (SELECT 1 FROM core.break_source s
                          WHERE s.file_sha256 = r.file_sha256 AND s.row_number = r.row_number)
          AND NOT EXISTS (SELECT 1 FROM core.break_rejected j
                          WHERE j.file_sha256 = r.file_sha256 AND j.row_number = r.row_number)""") == 0

    # Every grazing record reaches at least one raw row, file and load run.
    assert loaded.value("""
        SELECT count(*) FROM mart.pasture_grazing_record r
        WHERE NOT EXISTS (SELECT 1 FROM ops.record_lineage l
                          WHERE l.record_id = r.record_id AND l.load_run_id IS NOT NULL)""") == 0
    assert loaded.value("""
        SELECT count(*) FROM mart.pasture_grazing_record r
        WHERE r.break_count <> (SELECT count(DISTINCT p.break_id) FROM core.break_pasture_portion p
                                WHERE p.record_id = r.record_id)""") == 0
