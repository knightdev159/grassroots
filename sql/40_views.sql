-- Views and functions on top of the tables. No state; safe to re-create.

-- ---------------------------------------------------------------- lineage
-- Trace any grazing record back to the raw rows, files and load runs behind it:
--   SELECT * FROM ops.record_lineage WHERE record_id = '...';
CREATE OR REPLACE VIEW ops.record_lineage AS
SELECT r.record_id, r.pm_herd_id, r.pasture_id, r.time_in_utc, r.time_out_utc,
       p.break_id, p.slice_start_utc, p.slice_end_utc, p.allocation, p.animal_days,
       s.is_winner, f.file_name, s.row_number, s.file_sha256,
       f.first_load_run_id AS load_run_id, f.first_loaded_at AS loaded_at
FROM mart.pasture_grazing_record r
JOIN core.break_pasture_portion p USING (record_id)
JOIN core.break_source s USING (break_id)
JOIN raw.delivery_file f USING (file_sha256);

-- ---------------------------------------------------------------- for the ranch account team
-- One line per unmapped mob name: what it is, how much grazing is stuck behind
-- it, and what to do. Fix = add a row to the crosswalk and rerun.
CREATE OR REPLACE VIEW ops.quarantine_summary AS
SELECT q.ranch_name,
       CASE WHEN q.mob_key = '' THEN '(blank)' ELSE min(btrim(q.partner_mob_name)) END AS partner_mob_name,
       q.reason_code,
       count(*)                                                        AS breaks,
       (min(q.start_utc) AT TIME ZONE min(b.ranch_timezone))::date     AS first_seen_local,
       (max(q.end_utc)   AT TIME ZONE min(b.ranch_timezone))::date     AS last_seen_local,
       min(NULLIF(q.head_count_reported, 0))                           AS head_min,
       max(q.head_count_reported)                                      AS head_max,
       round(sum(coalesce(q.head_count_reported, 0)
                 * extract(epoch FROM (q.end_utc - q.start_utc)) / 86400.0), 1) AS animal_days_held,
       min(q.suggested_pm_herd_id)                                     AS suggested_pm_herd_id,
       min(q.suggested_pm_herd_name)                                   AS suggested_pm_herd_name,
       min(q.suggestion_basis)                                         AS suggestion_basis,
       CASE q.reason_code
           WHEN 'ambiguous_crosswalk' THEN 'Crosswalk has this mob under two herds: keep one row.'
           ELSE CASE WHEN min(q.suggested_pm_herd_id) IS NOT NULL
                     THEN 'Confirm the suggested herd and add a crosswalk row, or tell us it is not a real herd.'
                     ELSE 'Tell us which herd this is (add a crosswalk row), or that it is a test / not a real herd.'
                END
       END                                                             AS action_needed
FROM core.break_quarantine q
JOIN core.break b USING (break_id)
GROUP BY q.ranch_name, q.mob_key, q.reason_code;

-- Where mapped herds grazed ground that is not in any PastureMap pasture.
-- Touching breaks are clustered, so a recurring unmapped paddock shows up as
-- one line with its location.
CREATE OR REPLACE VIEW ops.unmapped_area_summary AS
WITH clustered AS (
    SELECT u.*, ST_ClusterDBSCAN(u.geom, eps := 0, minpoints := 1)
                    OVER (PARTITION BY u.ranch_id) AS cluster_no
    FROM mart.unassigned_grazing u
)
SELECT ranch_id,
       cluster_no,
       string_agg(DISTINCT pm_herd_name, ', ' ORDER BY pm_herd_name)          AS herds,
       count(DISTINCT break_id)                                               AS breaks,
       min(slice_start_utc)                                                   AS first_used_utc,
       max(slice_end_utc)                                                     AS last_used_utc,
       round(sum(animal_days), 1)                                             AS animal_days,
       round(core.acres(ST_Union(geom)), 2)                                   AS acres,
       round(ST_X(ST_Centroid(ST_Union(geom)))::numeric, 5)                   AS centroid_lon,
       round(ST_Y(ST_Centroid(ST_Union(geom)))::numeric, 5)                   AS centroid_lat,
       'Grazing here is not in any PastureMap pasture: add the pasture or confirm it should be ignored.' AS action_needed
FROM clustered
GROUP BY ranch_id, cluster_no;

-- ---------------------------------------------------------------- per delivery
-- What happened to every row of every delivery.
CREATE OR REPLACE VIEW ops.delivery_summary AS
SELECT f.file_name,
       left(f.file_sha256, 12)                                         AS sha,
       f.contract_status,
       f.row_count                                                     AS rows_in,
       count(s.break_id) FILTER (WHERE s.is_winner)                    AS rows_current,
       count(s.break_id) FILTER (WHERE NOT s.is_winner)                AS rows_superseded,
       count(rj.row_number)                                            AS rows_rejected,
       count(h.break_id) FILTER (WHERE s.is_winner)                    AS current_mapped,
       count(q.break_id) FILTER (WHERE s.is_winner)                    AS current_quarantined,
       count(b.break_id) FILTER (WHERE s.is_winner AND b.flags <> '{}') AS current_flagged,
       f.first_load_run_id                                             AS load_run_id,
       f.first_loaded_at
FROM raw.delivery_file f
LEFT JOIN raw.partner_break_row r USING (file_sha256)
LEFT JOIN core.break_source s USING (file_sha256, row_number)
LEFT JOIN core.break_rejected rj USING (file_sha256, row_number)
LEFT JOIN core.break b ON b.break_id = s.break_id
LEFT JOIN core.herd_break h ON h.break_id = s.break_id
LEFT JOIN core.break_quarantine q ON q.break_id = s.break_id
GROUP BY f.file_sha256;

-- ---------------------------------------------------------------- stretch: rest days
-- Days of rest for each pasture as of any moment.
--
-- Uses the grazed geometry, not the pasture id, so history follows the ground:
-- when Creek Trap was split in two, both halves inherit the grazing that
-- happened on their part of the old pasture.
--
--   SELECT * FROM mart.pasture_rest_days('2026-10-05 00:00+00');
CREATE OR REPLACE FUNCTION mart.pasture_rest_days(p_as_of timestamptz)
RETURNS TABLE (
    ranch_id text, pasture_id text, pasture_name text,
    is_grazed_now boolean, last_grazed_utc timestamptz, rest_days numeric, last_herd text)
LANGUAGE sql STABLE AS $$
    SELECT pa.ranch_id, pa.pasture_id, pa.pasture_name,
           coalesce(g.slice_end_utc > p_as_of, false),
           LEAST(g.slice_end_utc, p_as_of),
           CASE WHEN g.slice_end_utc IS NULL THEN NULL            -- never grazed in our history
                WHEN g.slice_end_utc > p_as_of THEN 0
                ELSE round(extract(epoch FROM (p_as_of - g.slice_end_utc)) / 86400.0, 1) END,
           g.pm_herd_id
    FROM ref.pasture pa
    LEFT JOIN LATERAL (
        SELECT p.slice_end_utc, p.pm_herd_id
        FROM core.break_pasture_portion p
        WHERE p.ranch_id = pa.ranch_id
          AND p.slice_start_utc <= p_as_of
          AND ST_Intersects(p.geom, pa.geom)
          AND core.acres(ST_Intersection(p.geom, pa.geom)) > 0.01
        ORDER BY p.slice_end_utc DESC, p.break_id
        LIMIT 1
    ) AS g ON true
    WHERE pa.valid_from <= p_as_of
      AND (pa.valid_to IS NULL OR pa.valid_to > p_as_of)
$$;
