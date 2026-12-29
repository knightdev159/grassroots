"""Load report: a short summary of one run, stored on raw.load_run and printed."""

from __future__ import annotations

from decimal import Decimal

import psycopg
from psycopg.rows import dict_row


def _all(conn: psycopg.Connection, sql: str) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql)
        return cur.fetchall()


def collect(conn: psycopg.Connection, events: list) -> dict:
    """Gather the numbers. Plain JSON types only, so it can be stored as jsonb."""
    totals = _all(conn, """
        SELECT (SELECT count(*) FROM raw.partner_break_row r
                JOIN raw.delivery_file f USING (file_sha256)
                WHERE f.contract_status = 'passed')                    AS raw_rows,
               (SELECT count(*) FROM core.break_rejected)              AS rejected_rows,
               (SELECT count(*) FROM core.break)                       AS breaks,
               (SELECT count(*) FROM core.break_source WHERE NOT is_winner) AS superseded_rows,
               (SELECT count(*) FROM core.herd_break)                  AS mapped_breaks,
               (SELECT count(*) FROM core.break_quarantine)            AS quarantined_breaks,
               (SELECT count(*) FROM mart.pasture_grazing_record)      AS grazing_records,
               (SELECT count(DISTINCT break_id) FROM mart.unassigned_grazing) AS breaks_outside_pastures,
               (SELECT round(coalesce(sum(animal_days), 0), 1) FROM core.herd_break)             AS animal_days_mapped,
               (SELECT round(coalesce(sum(animal_days), 0), 1) FROM mart.pasture_grazing_record) AS animal_days_in_pastures,
               (SELECT round(coalesce(sum(animal_days), 0), 1) FROM mart.unassigned_grazing)     AS animal_days_outside
    """)[0]
    return {
        "files": [
            {"kind": e.kind, "file": e.file_name, "sha": e.file_sha256[:12], "outcome": e.outcome,
             "rows_in": e.rows_in, "findings": e.findings}
            for e in events
        ],
        "totals": {k: float(v) if isinstance(v, Decimal) else v for k, v in totals.items()},
        "deliveries": _all(conn, """
            SELECT file_name, contract_status, rows_in, rows_current, rows_superseded, rows_rejected,
                   current_mapped, current_quarantined, current_flagged
            FROM ops.delivery_summary ORDER BY file_name"""),
        "rejected_by_reason": _all(conn, """
            SELECT reason_code, count(*) AS rows FROM core.break_rejected GROUP BY 1 ORDER BY 1"""),
        "quarantine": [
            {**row, "first_seen_local": str(row["first_seen_local"]), "last_seen_local": str(row["last_seen_local"]),
             "animal_days_held": float(row["animal_days_held"])}
            for row in _all(conn, """
                SELECT partner_mob_name, reason_code, breaks, first_seen_local, last_seen_local,
                       head_min, head_max, animal_days_held, suggested_pm_herd_id, suggestion_basis
                FROM ops.quarantine_summary ORDER BY breaks DESC, partner_mob_name""")
        ],
        "break_flags": _all(conn, """
            SELECT flag, count(*) AS breaks
            FROM (SELECT unnest(flags) AS flag FROM core.break
                  UNION ALL
                  SELECT f.flag FROM core.herd_break h CROSS JOIN LATERAL unnest(h.flags) AS f(flag)
                  WHERE f.flag IN ('head_count_imputed', 'head_count_unknown', 'end_trimmed_overlap')) x
            GROUP BY flag ORDER BY flag"""),
        "unmapped_areas": [
            {**row, "animal_days": float(row["animal_days"]), "acres": float(row["acres"]),
             "centroid_lon": float(row["centroid_lon"]), "centroid_lat": float(row["centroid_lat"])}
            for row in _all(conn, """
                SELECT herds, breaks, animal_days, acres, centroid_lon, centroid_lat
                FROM ops.unmapped_area_summary ORDER BY animal_days DESC""")
        ],
    }


def render(report: dict, run: dict) -> str:
    """Plain-text version for the terminal and for pasting into a ticket."""
    t = report["totals"]
    lines = [
        f"Load run {run['load_run_id']}  code {run['code_fingerprint']}  "
        f"inputs {run['input_fingerprint']}  outputs {run['output_fingerprint']}",
        "",
        "Files handed to this run",
    ]
    for f in report["files"]:
        lines.append(f"  {f['outcome']:<15} {f['rows_in']:>5} rows  {f['kind']:<9} {f['file']}")
        for finding in f["findings"]:
            lines.append(f"      {finding['level']}: {finding['code']} - {finding['detail']}")

    lines += ["", "Deliveries (all time)",
              f"  {'file':<52} {'in':>5} {'current':>8} {'supersd':>8} {'reject':>7} {'mapped':>7} {'quarant':>8} {'flagged':>8}"]
    for d in report["deliveries"]:
        lines.append(
            f"  {d['file_name'][:52]:<52} {d['rows_in']:>5} {d['rows_current']:>8} {d['rows_superseded']:>8} "
            f"{d['rows_rejected']:>7} {d['current_mapped']:>7} {d['current_quarantined']:>8} {d['current_flagged']:>8}"
            + ("" if d["contract_status"] == "passed" else "   HELD"))

    lines += [
        "",
        "Result",
        f"  raw rows used            {t['raw_rows']:>7}",
        f"  rejected rows            {t['rejected_rows']:>7}",
        f"  superseded rows          {t['superseded_rows']:>7}   (same break in a newer delivery)",
        f"  clean breaks             {t['breaks']:>7}",
        f"    mapped to a herd       {t['mapped_breaks']:>7}",
        f"    quarantined            {t['quarantined_breaks']:>7}",
        f"  pasture grazing records  {t['grazing_records']:>7}",
        f"  breaks outside pastures  {t['breaks_outside_pastures']:>7}",
        f"  animal-days  mapped {t['animal_days_mapped']:,.1f} = in pastures {t['animal_days_in_pastures']:,.1f}"
        f" + outside {t['animal_days_outside']:,.1f}",
    ]

    if report["quarantine"]:
        lines += ["", "Quarantine, for the ranch account team (ops.quarantine_summary)"]
        for q in report["quarantine"]:
            suggestion = f"suggest {q['suggested_pm_herd_id']}" if q["suggested_pm_herd_id"] else "no suggestion"
            lines.append(
                f"  {q['partner_mob_name']:<14} {q['breaks']:>3} breaks  {q['first_seen_local']} to {q['last_seen_local']}"
                f"  head {q['head_min'] or 0}-{q['head_max'] or 0}  {q['animal_days_held']:>8,.1f} animal-days  {suggestion}")

    if report["unmapped_areas"]:
        lines += ["", "Grazing outside every pasture (ops.unmapped_area_summary)"]
        for a in report["unmapped_areas"]:
            lines.append(
                f"  {a['herds']:<14} {a['breaks']:>3} breaks  {a['animal_days']:>8,.1f} animal-days  "
                f"{a['acres']:>6.2f} ac at ({a['centroid_lon']}, {a['centroid_lat']})")

    flags = report["break_flags"]
    if flags:
        lines += ["", "Flagged breaks (kept, with the flag on the row)"]
        for f in flags:
            lines.append(f"  {f['flag']:<38} {f['breaks']:>5}")
    return "\n".join(lines)
