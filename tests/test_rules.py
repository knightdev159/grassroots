"""Tests for each stated rule, on a two-pasture ranch where the answer is obvious.

See conftest.py for the map: West and East share a fence at longitude -99.35.
"""

from __future__ import annotations

import pytest

from conftest import brk, rect
from pipeline.config import PARTNER_COLUMNS

IN_WEST = rect(-99.358, -99.352)
IN_EAST = rect(-99.348, -99.342)


def load(db, ranch, rows, mapping=None, name="delivery.csv"):
    return db.run([ranch.delivery(name, rows)], pastures=ranch.pastures(), crosswalk=ranch.crosswalk(mapping))


def test_a_break_across_two_pastures_is_split_by_area(db, ranch):
    # 60% of this break is west of the fence, 40% east. 100 head for exactly one day.
    straddling = rect(-99.356, -99.346)
    load(db, ranch, [brk("Hfrs", "2026-07-01 08:00:00", "2026-07-02 08:00:00", 100, straddling)])

    records = {r["pasture_name"]: r for r in db.query(
        "SELECT pasture_name, animal_days, herd_share, head_count, flags FROM mart.pasture_grazing_record")}
    assert records["West"]["animal_days"] == pytest.approx(60, abs=0.01)
    assert records["East"]["animal_days"] == pytest.approx(40, abs=0.01)
    assert records["West"]["animal_days"] + records["East"]["animal_days"] == pytest.approx(100, abs=0.01)
    assert records["West"]["head_count"] == 100            # herd size, not head * share
    assert float(records["West"]["herd_share"]) == pytest.approx(0.6, abs=0.001)
    assert "split_across_pastures" in records["West"]["flags"]


def test_a_sliver_over_the_fence_does_not_create_a_second_pasture_visit(db, ranch):
    # 1% of the break pokes into East: fence-line noise, below the 2% sliver rule.
    load(db, ranch, [brk("Hfrs", "2026-07-01 08:00:00", "2026-07-02 08:00:00", 100, rect(-99.3599, -99.3499))])

    records = db.query("SELECT pasture_name, animal_days FROM mart.pasture_grazing_record")
    assert [r["pasture_name"] for r in records] == ["West"]
    assert records[0]["animal_days"] == pytest.approx(100, abs=0.01)   # nothing lost with the sliver


def test_a_break_outside_every_pasture_makes_no_record_but_is_not_lost(db, ranch):
    load(db, ranch, [brk("Hfrs", "2026-07-01 08:00:00", "2026-07-02 08:00:00", 100, rect(-99.370, -99.365))])

    assert db.value("SELECT count(*) FROM mart.pasture_grazing_record") == 0
    outside = db.query("SELECT reason_code, animal_days FROM mart.unassigned_grazing")
    assert outside[0]["reason_code"] == "outside_all_pastures"
    assert outside[0]["animal_days"] == pytest.approx(100, abs=0.01)
    assert db.value("SELECT breaks FROM ops.unmapped_area_summary") == 1


def test_a_visit_ends_when_the_herd_leaves_and_a_return_is_a_new_visit(db, ranch):
    load(db, ranch, [
        brk("Hfrs", "2026-07-01 08:00:00", "2026-07-02 08:00:00", 50, IN_WEST),
        brk("Hfrs", "2026-07-02 08:00:30", "2026-07-03 08:00:00", 50, IN_WEST),   # still West: same visit
        brk("Hfrs", "2026-07-03 08:00:30", "2026-07-04 08:00:00", 50, IN_EAST),   # left
        brk("Hfrs", "2026-07-04 08:00:30", "2026-07-05 08:00:00", 50, IN_WEST),   # came back: new visit
    ])
    visits = db.query("""SELECT pasture_name, break_count, time_in_utc::text, time_out_utc::text
                         FROM mart.pasture_grazing_record ORDER BY time_in_utc""")
    assert [(v["pasture_name"], v["break_count"]) for v in visits] == [("West", 2), ("East", 1), ("West", 1)]
    assert visits[0]["time_in_utc"] == "2026-07-01 13:00:00+00"     # 08:00 Central Daylight Time
    assert visits[0]["time_out_utc"] == "2026-07-03 13:00:00+00"


def test_overlapping_breaks_for_one_herd_are_not_double_counted(db, ranch):
    # The first break "ends" at 20:00 but the herd was moved at 14:00.
    load(db, ranch, [
        brk("Hfrs", "2026-07-01 08:00:00", "2026-07-01 20:00:00", 100, IN_WEST),
        brk("Hfrs", "2026-07-01 14:00:00", "2026-07-02 08:00:00", 100, IN_EAST),
    ])
    first = db.query("""SELECT effective_end_utc::text, flags FROM core.herd_break
                        ORDER BY start_utc LIMIT 1""")[0]
    assert first["effective_end_utc"] == "2026-07-01 19:00:00+00"   # 14:00 local, the next activation
    assert "end_trimmed_overlap" in first["flags"]
    # 08:00 to 08:00 next day is one day for 100 head, wherever they were.
    assert db.value("SELECT sum(animal_days) FROM mart.pasture_grazing_record") == pytest.approx(100, abs=0.01)
    # The raw end time is kept on the break itself.
    assert db.value("SELECT min(end_utc)::text FROM core.break") == "2026-07-02 01:00:00+00"


def test_a_zero_head_count_between_normal_counts_is_carried_forward(db, ranch):
    load(db, ranch, [
        brk("Hfrs", "2026-07-01 08:00:00", "2026-07-02 08:00:00", 80, IN_WEST),
        brk("Hfrs", "2026-07-02 08:00:00", "2026-07-03 08:00:00", 0, IN_WEST),    # collars dropped out
        brk("Hfrs", "2026-07-03 08:00:00", "2026-07-04 08:00:00", 82, IN_WEST),
    ])
    middle = db.query("""SELECT head_count_reported, head_count, animal_days, flags
                         FROM core.herd_break ORDER BY start_utc OFFSET 1 LIMIT 1""")[0]
    assert (middle["head_count_reported"], middle["head_count"]) == (0, 80)
    assert middle["animal_days"] == pytest.approx(80, abs=0.01)
    assert "head_count_imputed" in middle["flags"]
    assert "head_count_imputed" in db.value("SELECT flags FROM mart.pasture_grazing_record")


def test_an_unmapped_mob_is_quarantined_then_released_by_a_crosswalk_row(db, ranch):
    rows = [
        brk("Hfrs", "2026-07-01 08:00:00", "2026-07-02 08:00:00", 50, IN_WEST),
        brk("  hfrs ", "2026-07-02 08:00:20", "2026-07-03 08:00:00", 50, IN_WEST),      # same mob, typed sloppily
        brk("Calved hfrs", "2026-07-03 08:00:20", "2026-07-04 08:00:00", 51, IN_WEST),  # renamed, not in crosswalk
        brk("", "2026-07-10 08:00:00", "2026-07-11 08:00:00", 9, IN_EAST),              # no name at all
    ]
    load(db, ranch, rows)

    assert db.value("SELECT count(*) FROM core.herd_break") == 2          # spacing and case do not matter
    quarantined = {r["reason_code"]: r for r in db.query("SELECT * FROM core.break_quarantine")}
    assert set(quarantined) == {"unmapped_mob_name", "blank_mob_name"}
    renamed = quarantined["unmapped_mob_name"]
    assert renamed["suggested_pm_herd_id"] == "HRD-1"                     # took over from Hfrs, same head count
    assert "took over from HRD-1" in renamed["suggestion_basis"]
    assert quarantined["blank_mob_name"]["suggested_pm_herd_id"] is None  # nothing to go on: no guess

    # The ranch account team adds one row. No new delivery, just a rebuild.
    db.run([], pastures=ranch.pastures(), crosswalk=ranch.crosswalk({"Hfrs": "HRD-1", "Calved hfrs": "HRD-1"}))

    assert db.value("SELECT count(*) FROM core.herd_break") == 3
    assert db.value("SELECT count(*) FROM core.break_quarantine") == 1
    assert db.value("SELECT break_count FROM mart.pasture_grazing_record") == 3   # one continuous visit now


@pytest.mark.parametrize("problem, expected_finding", [
    ("renamed_column", "columns_missing"),
    ("hectares", "area_unit_drift"),
    ("hours", "duration_unit_drift"),
    ("utc_offsets", "values_unparseable"),
])
def test_a_delivery_that_breaks_the_contract_is_held_and_changes_nothing(db, ranch, problem, expected_finding):
    good = [brk("Hfrs", f"2026-07-{day:02d} 08:00:00", f"2026-07-{day + 1:02d} 08:00:00", 50, IN_WEST)
            for day in range(1, 6)]
    before = load(db, ranch, good).output_fingerprint

    rows = [brk("Hfrs", f"2026-08-{day:02d} 08:00:00", f"2026-08-{day + 1:02d} 08:00:00", 50, IN_WEST)
            for day in range(1, 6)]
    columns = None
    for row in rows:
        if problem == "hectares":
            row["total_grazing_area_acres"] = f"{float(row['total_grazing_area_acres']) * 0.4047:.3g}"
        elif problem == "hours":
            row["grazing_duration_minutes"] = str(int(row["grazing_duration_minutes"]) // 60)
        elif problem == "utc_offsets":
            row["grazing_start_date"] += "+00:00"
    if problem == "renamed_column":
        columns = ["herd_name" if c == "mob_name" else c for c in PARTNER_COLUMNS]
    bad = ranch.delivery("changed.csv", rows, columns)

    result = db.run([bad], pastures=ranch.pastures(), crosswalk=ranch.crosswalk())

    event = result.report["files"][-1]
    assert event["outcome"] == "held"
    assert expected_finding in [f["code"] for f in event["findings"]]
    assert result.output_fingerprint == before                               # downstream untouched
    assert db.value("SELECT count(*) FROM raw.partner_break_row") == 10      # but we kept what we were sent
    assert db.value("SELECT contract_status FROM raw.delivery_file WHERE file_name = 'changed.csv'") == "held"


def test_a_wall_time_that_never_happened_is_flagged_not_silently_shifted(db, ranch):
    # 02:30 on 8 March 2026 does not exist in Chicago: clocks went from 02:00 to 03:00.
    load(db, ranch, [brk("Hfrs", "2026-03-08 02:30:00", "2026-03-08 12:00:00", 50, IN_WEST,
                         grazing_duration_minutes="510")])
    assert "time_nonexistent_local" in db.value("SELECT flags FROM core.break")
