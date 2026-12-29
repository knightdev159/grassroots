-- Build mart.pasture_grazing_record: one row per herd per pasture visit.
--
-- Rules (all thresholds live in core.rule_config):
--   A. A break that crosses pasture lines is split between the pastures in
--      proportion to the area of the break inside each one. Animal-days are
--      conserved: the pieces always add up to the break.
--   B. Overlaps smaller than sliver_share of the break are fence-line noise
--      and are ignored.
--   C. A break with less than min_in_pasture_share of its area inside pastures
--      produces no grazing record. It goes to mart.unassigned_grazing instead,
--      so the herd's time is accounted for and someone can fix the map.
--   D. Pasture boundaries change over time (valid_from / valid_to). A break
--      that is active across a change is split in time at the change.
--   E. A visit is a run of consecutive breaks by one herd that touch the same
--      pasture. It ends when the herd's next break does not touch the pasture,
--      or after a gap longer than visit_gap_hours.

-- 1. Time slices: cut each mapped break wherever an intersecting pasture's
--    validity starts or ends. Almost every break has exactly one slice.
CREATE TEMP TABLE tmp_slice ON COMMIT DROP AS
WITH cuts AS (
    SELECT break_id, start_utc AS t FROM core.herd_break
    UNION
    SELECT break_id, effective_end_utc FROM core.herd_break
    UNION
    SELECT h.break_id, x.t
    FROM core.herd_break h
    JOIN core.break b USING (break_id)
    JOIN ref.pasture p ON p.ranch_id = h.ranch_id AND ST_Intersects(p.geom, b.geom)
    CROSS JOIN LATERAL (VALUES (p.valid_from), (p.valid_to)) AS x(t)
    WHERE x.t > h.start_utc AND x.t < h.effective_end_utc
),
ordered AS (
    SELECT break_id, t AS slice_start, lead(t) OVER (PARTITION BY break_id ORDER BY t) AS slice_end
    FROM cuts
)
SELECT o.break_id, o.slice_start, o.slice_end,
       h.ranch_id, h.pm_herd_id, h.pm_herd_name, h.head_count, h.flags,
       b.geom, b.geom_acres,
       coalesce(h.head_count, 0) * extract(epoch FROM (o.slice_end - o.slice_start)) / 86400.0 AS animal_days
FROM ordered o
JOIN core.herd_break h USING (break_id)
JOIN core.break b USING (break_id)
WHERE o.slice_end IS NOT NULL;

-- 2. Pieces: the part of the break inside each pasture valid for the slice.
CREATE TEMP TABLE tmp_piece ON COMMIT DROP AS
SELECT s.break_id, s.slice_start, p.pasture_id, p.pasture_name, i.geom,
       core.acres(i.geom)                              AS acres,
       core.acres(i.geom) / NULLIF(s.geom_acres, 0)    AS share_of_break
FROM tmp_slice s
JOIN ref.pasture p
  ON p.ranch_id = s.ranch_id
 AND p.valid_from <= s.slice_start
 AND (p.valid_to IS NULL OR p.valid_to >= s.slice_end)
 AND ST_Intersects(p.geom, s.geom)
CROSS JOIN LATERAL (
    SELECT ST_Multi(ST_CollectionExtract(ST_Intersection(s.geom, p.geom), 3)) AS geom
) AS i
WHERE NOT ST_IsEmpty(i.geom);

-- Rule B: drop slivers.
DELETE FROM tmp_piece t
USING core.rule_config c
WHERE coalesce(t.share_of_break, 0) < c.sliver_share;

-- 3. Per slice: how much of the break is inside pastures at all?
CREATE TEMP TABLE tmp_slice_fit ON COMMIT DROP AS
SELECT s.break_id, s.slice_start,
       coalesce(sum(t.share_of_break), 0) AS in_pasture_share,
       coalesce(sum(t.acres), 0)          AS in_pasture_acres,
       count(t.pasture_id)                AS n_pastures
FROM tmp_slice s
LEFT JOIN tmp_piece t USING (break_id, slice_start)
GROUP BY s.break_id, s.slice_start;

-- Rule C: mostly or wholly outside every pasture.
INSERT INTO mart.unassigned_grazing (
    break_id, slice_start_utc, slice_end_utc, ranch_id, pm_herd_id, pm_herd_name,
    reason_code, in_pasture_share, head_count, animal_days, acres, geom)
SELECT s.break_id, s.slice_start, s.slice_end, s.ranch_id, s.pm_herd_id, s.pm_herd_name,
       CASE WHEN f.n_pastures = 0 THEN 'outside_all_pastures' ELSE 'mostly_outside_pastures' END,
       LEAST(f.in_pasture_share, 1), s.head_count, s.animal_days, s.geom_acres, s.geom
FROM tmp_slice s
JOIN tmp_slice_fit f USING (break_id, slice_start)
CROSS JOIN core.rule_config c
WHERE f.in_pasture_share < c.min_in_pasture_share;

-- Rule A: split the rest between pastures by area.
INSERT INTO core.break_pasture_portion (
    break_id, slice_start_utc, slice_end_utc, pasture_id, pasture_name, ranch_id, pm_herd_id,
    share_of_break, allocation, head_count, animal_days, acres, geom)
SELECT s.break_id, s.slice_start, s.slice_end, t.pasture_id, t.pasture_name, s.ranch_id, s.pm_herd_id,
       LEAST(t.share_of_break, 1),
       t.acres / f.in_pasture_acres,
       s.head_count,
       s.animal_days * t.acres / f.in_pasture_acres,
       round(t.acres, 3),
       t.geom
FROM tmp_slice s
JOIN tmp_slice_fit f USING (break_id, slice_start)
JOIN tmp_piece t USING (break_id, slice_start)
CROSS JOIN core.rule_config c
WHERE f.in_pasture_share >= c.min_in_pasture_share;

-- 4. Rule E: group portions into visits (gaps and islands).
--    break_seq numbers each herd's breaks in time order. Within one herd and
--    pasture, a jump in break_seq means the herd grazed somewhere else in between.
CREATE TEMP TABLE tmp_visit ON COMMIT DROP AS
WITH seq AS (
    SELECT break_id,
           dense_rank() OVER (PARTITION BY ranch_id, pm_herd_id ORDER BY start_utc, break_id) AS break_seq
    FROM core.herd_break
    WHERE effective_end_utc > start_utc
),
marked AS (
    SELECT p.break_id, p.slice_start_utc, p.pasture_id, p.ranch_id, p.pm_herd_id, q.break_seq,
           CASE WHEN lag(q.break_seq) OVER w IS NULL THEN 1
                WHEN q.break_seq - lag(q.break_seq) OVER w > 1 THEN 1
                WHEN p.slice_start_utc - lag(p.slice_end_utc) OVER w > make_interval(secs => c.visit_gap_hours * 3600) THEN 1
                ELSE 0 END AS starts_visit
    FROM core.break_pasture_portion p
    JOIN seq q USING (break_id)
    CROSS JOIN core.rule_config c
    WINDOW w AS (PARTITION BY p.ranch_id, p.pm_herd_id, p.pasture_id ORDER BY q.break_seq, p.slice_start_utc)
)
SELECT m.*,
       sum(starts_visit) OVER (PARTITION BY ranch_id, pm_herd_id, pasture_id
                               ORDER BY break_seq, slice_start_utc) AS visit_no
FROM marked m;

CREATE TEMP TABLE tmp_visit_id ON COMMIT DROP AS
SELECT ranch_id, pm_herd_id, pasture_id, visit_no,
       md5(ranch_id || '|' || pm_herd_id || '|' || pasture_id || '|' ||
           to_char(min(slice_start_utc) AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS'))::uuid AS record_id
FROM tmp_visit
GROUP BY ranch_id, pm_herd_id, pasture_id, visit_no;

UPDATE core.break_pasture_portion p
SET record_id = i.record_id
FROM tmp_visit v
JOIN tmp_visit_id i USING (ranch_id, pm_herd_id, pasture_id, visit_no)
WHERE v.break_id = p.break_id
  AND v.slice_start_utc = p.slice_start_utc
  AND v.pasture_id = p.pasture_id;

-- 5. One grazing record per visit.
INSERT INTO mart.pasture_grazing_record (
    record_id, ranch_id, pasture_id, pasture_name, pm_herd_id, pm_herd_name,
    time_in_utc, time_out_utc, days_grazed, head_count, head_count_min, head_count_max,
    animal_days, herd_share, acres_grazed, break_count, break_ids, flags, grazed_geom)
WITH portion AS (
    SELECT p.*, h.pm_herd_name, h.flags AS break_flags, h.start_utc, h.effective_end_utc,
           extract(epoch FROM (p.slice_end_utc - p.slice_start_utc)) / 86400.0 AS days
    FROM core.break_pasture_portion p
    JOIN core.herd_break h USING (break_id)
),
flag AS (
    -- A record carries every data-quality flag of the breaks behind it, plus
    -- flags for the attribution rules that were applied.
    SELECT p.record_id, array_agg(DISTINCT f.flag ORDER BY f.flag) AS flags
    FROM portion p
    CROSS JOIN core.rule_config c
    CROSS JOIN LATERAL unnest(
        p.break_flags || array_remove(ARRAY[
            CASE WHEN p.allocation < 0.999999 THEN 'split_across_pastures' END,
            CASE WHEN p.share_of_break / p.allocation < 1 - c.sliver_share THEN 'partly_outside_pastures' END,
            CASE WHEN p.slice_start_utc > p.start_utc OR p.slice_end_utc < p.effective_end_utc
                 THEN 'split_at_pasture_change' END
        ], NULL)) AS f(flag)
    WHERE f.flag IN ('head_count_imputed', 'head_count_unknown', 'end_trimmed_overlap', 'area_mismatch',
                     'geometry_repaired', 'time_ambiguous_resolved_by_duration', 'time_nonexistent_local',
                     'duration_mismatch', 'split_across_pastures', 'partly_outside_pastures',
                     'split_at_pasture_change')
    GROUP BY p.record_id
)
SELECT p.record_id, p.ranch_id, p.pasture_id, min(p.pasture_name), p.pm_herd_id, min(p.pm_herd_name),
       min(p.slice_start_utc),
       max(p.slice_end_utc),
       round(sum(p.days), 3),
       round(sum(p.head_count * p.days) / NULLIF(sum(p.days) FILTER (WHERE p.head_count IS NOT NULL), 0))::int,
       min(p.head_count),
       max(p.head_count),
       round(sum(p.animal_days), 2),
       round(coalesce(sum(p.animal_days) / NULLIF(sum(p.head_count * p.days), 0), 1), 3),
       round(core.acres(ST_Union(p.geom ORDER BY p.break_id, p.slice_start_utc)), 2),
       count(DISTINCT p.break_id),
       array_agg(DISTINCT p.break_id ORDER BY p.break_id),
       coalesce(min(fl.flags), '{}'),
       ST_Multi(ST_CollectionExtract(ST_Union(p.geom ORDER BY p.break_id, p.slice_start_utc), 3))
FROM portion p
LEFT JOIN flag fl USING (record_id)
GROUP BY p.record_id, p.ranch_id, p.pasture_id, p.pm_herd_id;
