-- Map partner mobs to PastureMap herds. Every break lands in exactly one of
-- core.herd_break (mapped) or core.break_quarantine (not mapped, with a reason).
--
-- Matching is on core.mob_key: trimmed, whitespace-collapsed, case-insensitive.
-- Anything that still does not match is quarantined, never guessed. Quarantine
-- is recomputed on every run, so adding a crosswalk row releases the breaks.

-- A mob key that the crosswalk maps to two different herds is not usable.
CREATE TEMP TABLE crosswalk_resolved ON COMMIT DROP AS
SELECT mob_key,
       min(pm_herd_id)            AS pm_herd_id,
       min(pm_herd_name)          AS pm_herd_name,
       min(partner_mob_name)      AS matched_crosswalk_name,
       count(DISTINCT pm_herd_id) AS n_herds
FROM ref.mob_crosswalk
WHERE mob_key <> ''
GROUP BY mob_key;

-- Mapped breaks, with two corrections that only make sense per herd:
--   head count  a reported 0 between normal counts is a collar dropout, not an
--               empty paddock: carry the herd's last known count forward
--               (or the next one back, at the very start).
--   end time    a herd is in one place at a time: if the next break for the
--               herd starts before this one ends, this one ends at that start.
INSERT INTO core.herd_break (
    break_id, ranch_id, pm_herd_id, pm_herd_name, matched_crosswalk_name,
    start_utc, end_utc, effective_end_utc, head_count_reported, head_count, animal_days, flags)
WITH mapped AS (
    SELECT b.break_id, b.ranch_id, x.pm_herd_id, x.pm_herd_name, x.matched_crosswalk_name,
           b.start_utc, b.end_utc, b.head_count_reported, b.flags,
           NULLIF(b.head_count_reported, 0) AS head_known
    FROM core.break b
    JOIN crosswalk_resolved x ON x.mob_key = b.mob_key AND x.n_herds = 1
),
grouped AS (
    SELECT m.*,
           count(head_known) OVER (PARTITION BY ranch_id, pm_herd_id ORDER BY start_utc, break_id)           AS grp_fwd,
           count(head_known) OVER (PARTITION BY ranch_id, pm_herd_id ORDER BY start_utc DESC, break_id DESC) AS grp_bwd,
           lead(start_utc)   OVER (PARTITION BY ranch_id, pm_herd_id ORDER BY start_utc, break_id)           AS next_start_utc
    FROM mapped m
),
filled AS (
    SELECT g.*,
           coalesce(head_known,
                    max(head_known) OVER (PARTITION BY ranch_id, pm_herd_id, grp_fwd),
                    max(head_known) OVER (PARTITION BY ranch_id, pm_herd_id, grp_bwd)) AS head_count,
           LEAST(end_utc, coalesce(next_start_utc, end_utc)) AS effective_end_utc
    FROM grouped g
)
SELECT break_id, ranch_id, pm_herd_id, pm_herd_name, matched_crosswalk_name,
       start_utc, end_utc, effective_end_utc, head_count_reported, head_count,
       coalesce(head_count, 0) * extract(epoch FROM (effective_end_utc - start_utc)) / 86400.0,
       flags || array_remove(ARRAY[
           CASE WHEN head_known IS NULL AND head_count IS NOT NULL THEN 'head_count_imputed' END,
           CASE WHEN head_count IS NULL THEN 'head_count_unknown' END,
           CASE WHEN effective_end_utc < end_utc THEN 'end_trimmed_overlap' END
       ], NULL)
FROM filled;

-- Everything else is quarantined, one row per break, with a reason and, when
-- the data supports one, a suggested herd.
--
-- Suggestion rule (evidence, not a mapping): the unmapped mob took over from
-- a mapped herd (its first break starts within handoff_seconds of that herd's
-- break ending) or handed back to one, AND the head counts are within
-- head_similarity of each other. A renamed mob looks exactly like this.
INSERT INTO core.break_quarantine (
    break_id, ranch_id, ranch_name, partner_mob_name, mob_key, reason_code, reason,
    start_utc, end_utc, head_count_reported,
    suggested_pm_herd_id, suggested_pm_herd_name, suggestion_basis,
    source_file_name, source_row_number)
WITH q AS (
    SELECT b.*, x.n_herds
    FROM core.break b
    LEFT JOIN crosswalk_resolved x ON x.mob_key = b.mob_key
    WHERE NOT EXISTS (SELECT 1 FROM core.herd_break h WHERE h.break_id = b.break_id)
),
mob AS (
    SELECT ranch_id, mob_key,
           min(start_utc) AS first_start_utc,
           max(end_utc)   AS last_end_utc,
           percentile_disc(0.5) WITHIN GROUP (ORDER BY NULLIF(head_count_reported, 0)) AS median_head
    FROM q
    GROUP BY ranch_id, mob_key
),
suggestion AS (
    SELECT m.ranch_id, m.mob_key, s.pm_herd_id, s.pm_herd_name, s.basis
    FROM mob m
    CROSS JOIN core.rule_config c
    CROSS JOIN LATERAL (
        SELECT h.pm_herd_id, h.pm_herd_name,
               format('took over from %s (%s): first break starts %s s after that herd''s break ended; head count %s vs %s',
                      h.pm_herd_id, h.pm_herd_name,
                      round(extract(epoch FROM (m.first_start_utc - h.end_utc))), m.median_head, h.head_count) AS basis,
               1 AS priority,
               abs(extract(epoch FROM (m.first_start_utc - h.end_utc))) AS gap_s
        FROM core.herd_break h
        WHERE h.ranch_id = m.ranch_id
          AND abs(extract(epoch FROM (m.first_start_utc - h.end_utc))) <= c.handoff_seconds
          AND abs(m.median_head - h.head_count) <= c.head_similarity * h.head_count
        UNION ALL
        SELECT h.pm_herd_id, h.pm_herd_name,
               format('handed over to %s (%s): that herd''s break starts %s s after this mob''s last break ended; head count %s vs %s',
                      h.pm_herd_id, h.pm_herd_name,
                      round(extract(epoch FROM (h.start_utc - m.last_end_utc))), m.median_head, h.head_count),
               2,
               abs(extract(epoch FROM (h.start_utc - m.last_end_utc)))
        FROM core.herd_break h
        WHERE h.ranch_id = m.ranch_id
          AND abs(extract(epoch FROM (h.start_utc - m.last_end_utc))) <= c.handoff_seconds
          AND abs(m.median_head - h.head_count) <= c.head_similarity * h.head_count
        ORDER BY priority, gap_s, pm_herd_id
        LIMIT 1
    ) AS s
)
SELECT q.break_id, q.ranch_id, q.ranch_name, q.partner_mob_name, q.mob_key,
       r.reason_code,
       CASE r.reason_code
           WHEN 'blank_mob_name' THEN 'The partner sent no mob name for this break.'
           WHEN 'ambiguous_crosswalk' THEN
               format('The crosswalk maps mob name "%s" to more than one herd.', btrim(q.partner_mob_name))
           ELSE format('Mob name "%s" is not in the crosswalk.', btrim(q.partner_mob_name))
       END,
       q.start_utc, q.end_utc, q.head_count_reported,
       s.pm_herd_id, s.pm_herd_name, s.basis,
       q.source_file_name, q.source_row_number
FROM q
CROSS JOIN LATERAL (
    SELECT CASE WHEN q.mob_key = '' THEN 'blank_mob_name'
                WHEN q.n_herds > 1 THEN 'ambiguous_crosswalk'
                ELSE 'unmapped_mob_name' END AS reason_code
) AS r
LEFT JOIN suggestion s ON s.ranch_id = q.ranch_id AND s.mob_key = q.mob_key;
