-- Schema for the virtual-fence grazing pipeline. Safe to run repeatedly.
--
--   raw   append-only landing: files exactly as received + load-run metadata
--   ref   PastureMap reference data (pastures, mob -> herd crosswalk)
--   core  one clean row per real break, herd mapping, quarantine, lineage
--   mart  what PastureMap reads: pasture grazing records
--   ops   run reports and views for the people who fix data problems
--
-- raw is the only layer with state. core and mart are rebuilt in full from raw
-- on every run (see 10_/20_/30_*.sql), which is what makes reruns safe.

CREATE EXTENSION IF NOT EXISTS postgis;

CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS ref;
CREATE SCHEMA IF NOT EXISTS core;
CREATE SCHEMA IF NOT EXISTS mart;
CREATE SCHEMA IF NOT EXISTS ops;

-- ---------------------------------------------------------------- raw
CREATE TABLE IF NOT EXISTS raw.load_run (
    load_run_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at         timestamptz NOT NULL DEFAULT now(),
    finished_at        timestamptz,
    status             text NOT NULL DEFAULT 'running'
                       CHECK (status IN ('running', 'succeeded', 'failed')),
    code_fingerprint   text NOT NULL,  -- hash of pipeline/*.py + sql/*.sql
    input_fingerprint  text,           -- hash of every input file + the code
    output_fingerprint text,           -- hash of the core/mart tables it produced
    report             jsonb
);

-- One row per distinct delivery (identified by content hash, not by name:
-- forwarded emails rename attachments).
CREATE TABLE IF NOT EXISTS raw.delivery_file (
    file_sha256       text PRIMARY KEY,
    file_name         text NOT NULL,   -- name when first seen
    byte_size         bigint NOT NULL,
    row_count         int NOT NULL,
    header            text[] NOT NULL,
    contract_status   text NOT NULL CHECK (contract_status IN ('passed', 'held')),
    contract_findings jsonb NOT NULL DEFAULT '[]',
    first_load_run_id bigint NOT NULL REFERENCES raw.load_run,
    first_loaded_at   timestamptz NOT NULL DEFAULT now()
);

-- Every data row of every delivery, untouched. payload maps the header as
-- received to the value as received, so a renamed column still lands.
CREATE TABLE IF NOT EXISTS raw.partner_break_row (
    file_sha256 text NOT NULL REFERENCES raw.delivery_file,
    row_number  int  NOT NULL,         -- 1-based data row within the file
    payload     jsonb NOT NULL,
    PRIMARY KEY (file_sha256, row_number)
);

-- Exact bytes of each reference file version, so a past run can be rebuilt.
CREATE TABLE IF NOT EXISTS raw.reference_file (
    file_sha256       text PRIMARY KEY,
    kind              text NOT NULL CHECK (kind IN ('pastures', 'crosswalk')),
    file_name         text NOT NULL,
    content           text NOT NULL,
    first_load_run_id bigint NOT NULL REFERENCES raw.load_run,
    first_loaded_at   timestamptz NOT NULL DEFAULT now()
);

-- What each run did with each file it was handed.
CREATE TABLE IF NOT EXISTS raw.load_event (
    load_run_id bigint NOT NULL REFERENCES raw.load_run,
    seq         int    NOT NULL,
    kind        text   NOT NULL CHECK (kind IN ('delivery', 'pastures', 'crosswalk')),
    file_name   text   NOT NULL,
    file_sha256 text   NOT NULL,
    outcome     text   NOT NULL CHECK (outcome IN ('loaded', 'already_loaded', 'held')),
    rows_in     int    NOT NULL,
    PRIMARY KEY (load_run_id, seq)
);

-- ---------------------------------------------------------------- ref
CREATE TABLE IF NOT EXISTS ref.pasture (
    pasture_id         text NOT NULL,
    ranch_id           text NOT NULL,
    ranch_name         text NOT NULL,
    ranch_timezone     text NOT NULL,
    pasture_name       text NOT NULL,
    valid_from         timestamptz NOT NULL,
    valid_to           timestamptz,            -- NULL = current
    geom               geometry(MultiPolygon, 4326) NOT NULL,
    source_file_sha256 text NOT NULL,
    PRIMARY KEY (pasture_id, valid_from),
    CHECK (valid_to IS NULL OR valid_to > valid_from)
);
CREATE INDEX IF NOT EXISTS pasture_geom_gix ON ref.pasture USING gist (geom);

CREATE TABLE IF NOT EXISTS ref.mob_crosswalk (
    partner_mob_name   text NOT NULL,          -- as typed by the ranch account team
    mob_key            text NOT NULL,          -- core.mob_key(partner_mob_name)
    pm_herd_id         text NOT NULL,
    pm_herd_name       text NOT NULL,
    updated_by         text,
    updated_at         date,
    source_file_sha256 text NOT NULL
);

CREATE OR REPLACE VIEW ref.ranch AS
SELECT DISTINCT ranch_id, ranch_name, ranch_timezone FROM ref.pasture;

-- ---------------------------------------------------------------- rules
-- Every threshold the pipeline uses, in one place. Changing a rule is a
-- one-row update followed by a rebuild.
CREATE TABLE IF NOT EXISTS core.rule_config (
    only_row                   boolean PRIMARY KEY DEFAULT true CHECK (only_row),
    duration_tolerance_minutes numeric NOT NULL DEFAULT 2,     -- reported vs computed duration
    area_mismatch_tolerance    numeric NOT NULL DEFAULT 0.05,  -- reported vs polygon acres
    sliver_share               numeric NOT NULL DEFAULT 0.02,  -- ignore pasture overlaps below this share of a break
    min_in_pasture_share       numeric NOT NULL DEFAULT 0.50,  -- below this a break counts as outside every pasture
    visit_gap_hours            numeric NOT NULL DEFAULT 24,    -- a longer gap starts a new pasture visit
    handoff_seconds            numeric NOT NULL DEFAULT 120,   -- "took over from" window for herd suggestions
    head_similarity            numeric NOT NULL DEFAULT 0.20   -- head-count closeness for herd suggestions
);
INSERT INTO core.rule_config DEFAULT VALUES ON CONFLICT DO NOTHING;

-- ---------------------------------------------------------------- functions
-- Mob names are free text typed on a phone. Trim, collapse whitespace and
-- ignore case; nothing more aggressive, so two different names never merge.
CREATE OR REPLACE FUNCTION core.mob_key(p_name text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT lower(btrim(regexp_replace(coalesce(p_name, ''), '[\s\u00A0]+', ' ', 'g')))
$$;

-- Strict parsers: return NULL instead of raising, so one bad row is rejected
-- with a reason instead of failing the whole build.
CREATE OR REPLACE FUNCTION core.try_timestamp(p text) RETURNS timestamp
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    IF p IS NULL OR p !~ '^\s*\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\s*$' THEN
        RETURN NULL;   -- includes values that suddenly carry an offset or 'Z'
    END IF;
    RETURN p::timestamp;
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION core.try_numeric(p text) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    IF p IS NULL OR p !~ '^\s*-?\d+(\.\d+)?\s*$' THEN
        RETURN NULL;
    END IF;
    RETURN p::numeric;
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION core.try_polygon(p text) RETURNS geometry
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    g geometry;
BEGIN
    g := ST_Force2D(ST_GeomFromGeoJSON(p));
    IF g IS NULL OR ST_IsEmpty(g) OR GeometryType(g) NOT IN ('POLYGON', 'MULTIPOLYGON') THEN
        RETURN NULL;
    END IF;
    RETURN ST_SetSRID(g, 4326);
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION core.acres(g geometry) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $$
    SELECT (ST_Area(g::geography) / 4046.8564224)::numeric
$$;

-- Every UTC instant a wall-clock time in a zone could mean:
--   unique       one instant (almost always)
--   ambiguous    two instants (the repeated hour when clocks go back)
--   nonexistent  no instant (the skipped hour when clocks go forward);
--                Postgres shifts it forward and we flag it
-- The caller picks between ambiguous candidates using the reported duration.
CREATE OR REPLACE FUNCTION core.local_candidates(p_ts timestamp, p_tz text)
RETURNS TABLE (utc timestamptz, kind text)
LANGUAGE sql STABLE AS $$
    SELECT c.utc,
           CASE WHEN count(*) OVER () > 1 THEN 'ambiguous'
                WHEN (c.utc AT TIME ZONE p_tz) <> p_ts THEN 'nonexistent'
                ELSE 'unique' END
    FROM (
        SELECT p_ts AT TIME ZONE p_tz AS utc
        UNION
        SELECT (p_ts AT TIME ZONE p_tz) + d.shift
        FROM (VALUES (interval '1 hour'), (interval '-1 hour')) AS d(shift)
        WHERE (((p_ts AT TIME ZONE p_tz) + d.shift) AT TIME ZONE p_tz) = p_ts
    ) AS c
$$;

-- ---------------------------------------------------------------- core
CREATE TABLE IF NOT EXISTS core.break (
    break_id                  uuid PRIMARY KEY,   -- md5(ranch_id | partner activation time): stable across rebuilds
    ranch_id                  text NOT NULL,
    ranch_name                text NOT NULL,
    ranch_timezone            text NOT NULL,
    partner_mob_name          text,               -- as received in the newest delivery
    mob_key                   text NOT NULL,
    start_utc                 timestamptz NOT NULL,
    end_utc                   timestamptz NOT NULL,
    duration_minutes          numeric(12, 2) NOT NULL,   -- end_utc - start_utc
    partner_activated_at      timestamp NOT NULL, -- verbatim; the partner labels it UTC but it is ranch-local
    start_local               timestamp NOT NULL, -- verbatim grazing_start_date
    end_local                 timestamp NOT NULL, -- verbatim grazing_end_date
    duration_minutes_reported numeric,
    head_count_reported       int,
    total_acres_reported      numeric,
    new_acres_reported        numeric,
    geom_acres                numeric(12, 3) NOT NULL,   -- geodesic area of geom
    geom                      geometry(MultiPolygon, 4326) NOT NULL,
    flags                     text[] NOT NULL DEFAULT '{}',
    n_deliveries              int NOT NULL,       -- how many deliveries carried this break
    changed_columns           text[] NOT NULL DEFAULT '{}',  -- columns that differed between deliveries
    source_file_sha256        text NOT NULL,      -- the winning raw row
    source_file_name          text NOT NULL,
    source_row_number         int NOT NULL,
    CHECK (end_utc >= start_utc),
    FOREIGN KEY (source_file_sha256, source_row_number) REFERENCES raw.partner_break_row
);
CREATE INDEX IF NOT EXISTS break_geom_gix ON core.break USING gist (geom);

-- Full lineage: every raw row that describes a break, and which one won.
CREATE TABLE IF NOT EXISTS core.break_source (
    file_sha256 text NOT NULL,
    row_number  int  NOT NULL,
    break_id    uuid NOT NULL REFERENCES core.break,
    is_winner   boolean NOT NULL,
    PRIMARY KEY (file_sha256, row_number),
    FOREIGN KEY (file_sha256, row_number) REFERENCES raw.partner_break_row
);
CREATE INDEX IF NOT EXISTS break_source_break_ix ON core.break_source (break_id);

-- Raw rows that could not become a break at all.
CREATE TABLE IF NOT EXISTS core.break_rejected (
    file_sha256 text NOT NULL,
    row_number  int  NOT NULL,
    file_name   text NOT NULL,
    reason_code text NOT NULL,
    payload     jsonb NOT NULL,
    PRIMARY KEY (file_sha256, row_number)
);

-- Breaks with a PastureMap herd, plus the two herd-level corrections.
CREATE TABLE IF NOT EXISTS core.herd_break (
    break_id               uuid PRIMARY KEY REFERENCES core.break,
    ranch_id               text NOT NULL,
    pm_herd_id             text NOT NULL,
    pm_herd_name           text NOT NULL,
    matched_crosswalk_name text NOT NULL,
    start_utc              timestamptz NOT NULL,
    end_utc                timestamptz NOT NULL,
    effective_end_utc      timestamptz NOT NULL,  -- end_utc, cut at the herd's next break if they overlap
    head_count_reported    int,
    head_count             int,                   -- reported, or carried from a neighbour when 0 / missing
    animal_days            numeric(16, 6) NOT NULL,
    flags                  text[] NOT NULL DEFAULT '{}',
    CHECK (effective_end_utc BETWEEN start_utc AND end_utc)
);

-- Breaks we could not map, one row each, written for the ranch account team.
CREATE TABLE IF NOT EXISTS core.break_quarantine (
    break_id               uuid PRIMARY KEY REFERENCES core.break,
    ranch_id               text NOT NULL,
    ranch_name             text NOT NULL,
    partner_mob_name       text,
    mob_key                text NOT NULL,
    reason_code            text NOT NULL
                           CHECK (reason_code IN ('blank_mob_name', 'unmapped_mob_name', 'ambiguous_crosswalk')),
    reason                 text NOT NULL,
    start_utc              timestamptz NOT NULL,
    end_utc                timestamptz NOT NULL,
    head_count_reported    int,
    suggested_pm_herd_id   text,
    suggested_pm_herd_name text,
    suggestion_basis       text,
    source_file_name       text NOT NULL,
    source_row_number      int NOT NULL
);

-- One row per (break, time slice, pasture): how each mapped break was
-- attributed to pastures. Science reads this next to core.break.
CREATE TABLE IF NOT EXISTS core.break_pasture_portion (
    break_id        uuid NOT NULL REFERENCES core.break,
    slice_start_utc timestamptz NOT NULL,
    slice_end_utc   timestamptz NOT NULL,
    pasture_id      text NOT NULL,
    pasture_name    text NOT NULL,
    ranch_id        text NOT NULL,
    pm_herd_id      text NOT NULL,
    share_of_break  numeric(8, 6) NOT NULL,   -- piece area / break area
    allocation      numeric(8, 6) NOT NULL,   -- share of the slice's animal-days given to this pasture
    head_count      int,
    animal_days     numeric(16, 6) NOT NULL,
    acres           numeric(12, 3) NOT NULL,
    geom            geometry(MultiPolygon, 4326) NOT NULL,
    record_id       uuid,                     -- the pasture grazing record it rolls up into
    PRIMARY KEY (break_id, slice_start_utc, pasture_id)
);
CREATE INDEX IF NOT EXISTS portion_geom_gix ON core.break_pasture_portion USING gist (geom);
CREATE INDEX IF NOT EXISTS portion_record_ix ON core.break_pasture_portion (record_id);

-- ---------------------------------------------------------------- mart
-- What PastureMap reads: one row per herd per pasture visit.
CREATE TABLE IF NOT EXISTS mart.pasture_grazing_record (
    record_id      uuid PRIMARY KEY,          -- md5(ranch | herd | pasture | time in): stable across rebuilds
    ranch_id       text NOT NULL,
    pasture_id     text NOT NULL,
    pasture_name   text NOT NULL,
    pm_herd_id     text NOT NULL,
    pm_herd_name   text NOT NULL,
    time_in_utc    timestamptz NOT NULL,
    time_out_utc   timestamptz NOT NULL,
    days_grazed    numeric(10, 3) NOT NULL,   -- time actually present, not time_out - time_in
    head_count     int,                       -- time-weighted mean herd size during the visit
    head_count_min int,
    head_count_max int,
    animal_days    numeric(14, 2) NOT NULL,
    herd_share     numeric(5, 3) NOT NULL,    -- 1.0 unless breaks straddled pastures
    acres_grazed   numeric(12, 2) NOT NULL,   -- distinct ground covered inside this pasture
    break_count    int NOT NULL,
    break_ids      uuid[] NOT NULL,           -- lineage back to core.break
    flags          text[] NOT NULL DEFAULT '{}',
    grazed_geom    geometry(MultiPolygon, 4326) NOT NULL,
    CHECK (time_out_utc > time_in_utc)
);

-- Mapped herd time that is not inside any pasture PastureMap knows about.
CREATE TABLE IF NOT EXISTS mart.unassigned_grazing (
    break_id         uuid NOT NULL REFERENCES core.break,
    slice_start_utc  timestamptz NOT NULL,
    slice_end_utc    timestamptz NOT NULL,
    ranch_id         text NOT NULL,
    pm_herd_id       text NOT NULL,
    pm_herd_name     text NOT NULL,
    reason_code      text NOT NULL CHECK (reason_code IN ('outside_all_pastures', 'mostly_outside_pastures')),
    in_pasture_share numeric(8, 6) NOT NULL,
    head_count       int,
    animal_days      numeric(16, 6) NOT NULL,
    acres            numeric(12, 3) NOT NULL,
    geom             geometry(MultiPolygon, 4326) NOT NULL,
    PRIMARY KEY (break_id, slice_start_utc)
);
