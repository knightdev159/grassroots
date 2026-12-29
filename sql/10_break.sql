-- Build core.break: one row per real break across every delivery, times in UTC.
--
-- This is a full rebuild from raw. The result depends only on the SET of raw
-- rows, never on the order files were loaded, so loading in any order, or the
-- same file twice, gives the same table.

-- 1. Parse every raw row of every delivery that passed the contract check.
--    Nothing is dropped silently: a row either parses or is rejected with a reason.
CREATE TEMP TABLE stg_row ON COMMIT DROP AS
SELECT r.file_sha256,
       r.row_number,
       f.file_name,
       r.payload,
       rn.ranch_id,
       rn.ranch_name,
       rn.ranch_timezone,
       r.payload ->> 'mob_name'                                          AS partner_mob_name,
       core.mob_key(r.payload ->> 'mob_name')                            AS mob_key,
       core.try_timestamp(r.payload ->> 'activated_at_utc')              AS partner_activated_at,
       core.try_timestamp(r.payload ->> 'grazing_start_date')            AS start_local,
       core.try_timestamp(r.payload ->> 'grazing_end_date')              AS end_local,
       core.try_numeric(r.payload ->> 'grazing_duration_minutes')        AS duration_minutes_reported,
       core.try_numeric(r.payload ->> 'number_of_cattle_present')        AS head_count_reported,
       core.try_numeric(r.payload ->> 'total_grazing_area_acres')        AS total_acres_reported,
       core.try_numeric(r.payload ->> 'new_grazing_area_acres')          AS new_acres_reported,
       core.try_polygon(r.payload ->> 'shape_geojson')                   AS geom_raw
FROM raw.partner_break_row r
JOIN raw.delivery_file f USING (file_sha256)
LEFT JOIN ref.ranch rn ON lower(rn.ranch_name) = lower(btrim(r.payload ->> 'ranch_name'))
WHERE f.contract_status = 'passed';

-- 2. Local wall time -> UTC.
--    The partner's timestamps carry no offset and are ranch-local (README, issue 1).
--    A wall time in the repeated autumn hour has two possible instants; pick the
--    pair of (start, end) instants that best matches the reported duration.
CREATE TEMP TABLE stg_timed ON COMMIT DROP AS
SELECT s.*,
       t.start_utc,
       t.end_utc,
       t.start_kind,
       t.end_kind
FROM stg_row s
LEFT JOIN LATERAL (
    SELECT sc.utc AS start_utc, ec.utc AS end_utc, sc.kind AS start_kind, ec.kind AS end_kind
    FROM core.local_candidates(s.start_local, s.ranch_timezone) AS sc,
         core.local_candidates(s.end_local, s.ranch_timezone) AS ec
    ORDER BY abs(extract(epoch FROM (ec.utc - sc.utc)) / 60.0
                 - coalesce(s.duration_minutes_reported, extract(epoch FROM (ec.utc - sc.utc)) / 60.0)),
             sc.utc, ec.utc
    LIMIT 1
) AS t ON s.start_local IS NOT NULL AND s.end_local IS NOT NULL AND s.ranch_timezone IS NOT NULL;

ALTER TABLE stg_timed ADD COLUMN reject_reason text;
UPDATE stg_timed
SET reject_reason = CASE
        WHEN ranch_id IS NULL THEN 'unknown_ranch'              -- no time zone, no pastures: cannot place it
        WHEN partner_activated_at IS NULL OR start_local IS NULL OR end_local IS NULL
             THEN 'unparseable_timestamp'
        WHEN geom_raw IS NULL THEN 'unparseable_geometry'
        WHEN end_utc < start_utc THEN 'end_before_start'
    END;

INSERT INTO core.break_rejected (file_sha256, row_number, file_name, reason_code, payload)
SELECT file_sha256, row_number, file_name, reject_reason, payload
FROM stg_timed
WHERE reject_reason IS NOT NULL;

-- 3. Identify breaks and rank the versions of each one.
--    Identity = ranch + partner activation time. The mob name is NOT part of it:
--    the partner renames mobs retroactively (README, issue 3).
--    Newest delivery wins, where "newest" is read from the data (the latest
--    activation in the file), not from the load order or the file name.
CREATE TEMP TABLE stg_ranked ON COMMIT DROP AS
SELECT v.*,
       md5(v.ranch_id || '|' || to_char(v.partner_activated_at, 'YYYY-MM-DD"T"HH24:MI:SS'))::uuid AS break_id,
       row_number() OVER (
           PARTITION BY v.ranch_id, v.partner_activated_at
           ORDER BY fr.newest_activation DESC, v.file_sha256 DESC, v.row_number
       ) AS version_rank,
       count(*) OVER (PARTITION BY v.ranch_id, v.partner_activated_at) AS n_versions,
       ST_Multi(ST_CollectionExtract(ST_MakeValid(v.geom_raw), 3)) AS geom
FROM stg_timed v
JOIN (
    SELECT file_sha256, max(partner_activated_at) AS newest_activation
    FROM stg_timed
    WHERE reject_reason IS NULL
    GROUP BY file_sha256
) AS fr USING (file_sha256)
WHERE v.reject_reason IS NULL;

-- Which columns differ between the winning version and the others.
CREATE TEMP TABLE stg_changed ON COMMIT DROP AS
SELECT w.break_id, array_agg(DISTINCT k.key ORDER BY k.key) AS changed_columns
FROM stg_ranked w
JOIN stg_ranked o ON o.break_id = w.break_id AND o.version_rank > 1
CROSS JOIN LATERAL jsonb_each_text(w.payload) AS k
WHERE w.version_rank = 1
  AND k.value IS DISTINCT FROM (o.payload ->> k.key)
GROUP BY w.break_id;

-- 4. One clean row per break.
INSERT INTO core.break (
    break_id, ranch_id, ranch_name, ranch_timezone, partner_mob_name, mob_key,
    start_utc, end_utc, duration_minutes, partner_activated_at, start_local, end_local,
    duration_minutes_reported, head_count_reported, total_acres_reported, new_acres_reported,
    geom_acres, geom, flags, n_deliveries, changed_columns,
    source_file_sha256, source_file_name, source_row_number)
SELECT w.break_id, w.ranch_id, w.ranch_name, w.ranch_timezone, w.partner_mob_name, w.mob_key,
       w.start_utc, w.end_utc,
       round((extract(epoch FROM (w.end_utc - w.start_utc)) / 60.0)::numeric, 2),
       w.partner_activated_at, w.start_local, w.end_local,
       w.duration_minutes_reported,
       CASE WHEN w.head_count_reported >= 0 AND w.head_count_reported = trunc(w.head_count_reported)
            THEN w.head_count_reported::int END,
       w.total_acres_reported, w.new_acres_reported,
       round(core.acres(w.geom), 3),
       w.geom,
       array_remove(ARRAY[
           CASE WHEN w.start_kind = 'ambiguous' OR w.end_kind = 'ambiguous'
                THEN 'time_ambiguous_resolved_by_duration' END,
           CASE WHEN w.start_kind = 'nonexistent' OR w.end_kind = 'nonexistent'
                THEN 'time_nonexistent_local' END,
           CASE WHEN w.partner_activated_at <> w.start_local THEN 'activation_differs_from_start' END,
           CASE WHEN w.duration_minutes_reported IS NULL THEN 'duration_missing'
                WHEN abs(extract(epoch FROM (w.end_utc - w.start_utc)) / 60.0 - w.duration_minutes_reported)
                     > c.duration_tolerance_minutes THEN 'duration_mismatch' END,
           CASE WHEN w.head_count_reported IS NULL OR w.head_count_reported < 0
                     OR w.head_count_reported <> trunc(w.head_count_reported) THEN 'head_count_missing'
                WHEN w.head_count_reported = 0 THEN 'head_count_zero' END,
           CASE WHEN w.total_acres_reported IS NULL OR w.total_acres_reported <= 0 THEN 'reported_area_missing'
                WHEN abs(core.acres(w.geom) - w.total_acres_reported) / w.total_acres_reported
                     > c.area_mismatch_tolerance THEN 'area_mismatch' END,
           CASE WHEN NOT ST_IsValid(w.geom_raw) THEN 'geometry_repaired' END,
           CASE WHEN w.mob_key = '' THEN 'blank_mob_name' END,
           CASE WHEN 'mob_name' = ANY (ch.changed_columns) THEN 'mob_name_revised' END
       ], NULL),
       w.n_versions,
       coalesce(ch.changed_columns, '{}'),
       w.file_sha256, w.file_name, w.row_number
FROM stg_ranked w
CROSS JOIN core.rule_config c
LEFT JOIN stg_changed ch USING (break_id)
WHERE w.version_rank = 1;

-- 5. Lineage: every raw row that describes each break.
INSERT INTO core.break_source (file_sha256, row_number, break_id, is_winner)
SELECT file_sha256, row_number, break_id, version_rank = 1
FROM stg_ranked;
