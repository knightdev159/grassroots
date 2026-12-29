# Virtual fence grazing history pipeline

Loads the partner's grazing history deliveries into Postgres/PostGIS and produces
one clean break table for science and pasture grazing records for PastureMap.
Design note for production: [DESIGN.md](DESIGN.md).

## Run it

Needs Docker and Python 3.10+.

```
docker compose up -d --wait
pip install -r requirements.txt
python -m pipeline run
```

`run` creates the schema, lands every delivery in `data/`, rebuilds everything
downstream and prints the load report. Run it again and nothing changes.

```
python -m pytest            # 19 tests, about 20 s, uses a separate collars_test database
python -m pipeline rebuild  # re-apply crosswalk, pastures and rules without a new delivery
python -m pipeline report   # print the latest load report again
```

## What it builds

```
data/*.csv ──> raw.partner_break_row ──> core.break ──┬─> core.herd_break ──> core.break_pasture_portion ──> mart.pasture_grazing_record
  (as received, by file hash)   (one row per real     │      (mapped)            (break x pasture x time)        (what PastureMap reads)
                                 break, UTC)          └─> core.break_quarantine                            └──> mart.unassigned_grazing
                                                             (not mapped, with reason)                            (outside every pasture)
```

| Layer | Tables | Notes |
|---|---|---|
| `raw` | `load_run`, `delivery_file`, `partner_break_row`, `reference_file`, `load_event` | Append-only. The only layer with state. |
| `ref` | `pasture`, `mob_crosswalk` | PastureMap reference data, replaced on each run. |
| `core` | `break`, `break_source`, `break_rejected`, `herd_break`, `break_quarantine`, `break_pasture_portion`, `rule_config` | Science reads `break` + `break_pasture_portion`. |
| `mart` | `pasture_grazing_record`, `unassigned_grazing`, `pasture_rest_days(as_of)` | Product reads `pasture_grazing_record`. |
| `ops` | `quarantine_summary`, `unmapped_area_summary`, `delivery_summary`, `record_lineage` | For the people who fix data problems. |

Result on the data pack:

| | |
|---|---|
| Raw rows landed | 847 (687 + 78 + 82) |
| Clean breaks | 782 (65 rows were the same break sent again) |
| Mapped to a herd | 719 (HRD-201: 164, HRD-202: 171, HRD-203: 198, HRD-204: 186) |
| Quarantined | 63, across 6 mob names |
| Pasture grazing records | 35 |
| Breaks outside every pasture | 31 |
| Animal-days | 89,620.8 mapped = 89,366.4 in pastures + 254.4 outside |

## Data issues found and what I decided

Every decision is a flag on the row or a row in a table, never a silent drop.

| # | Issue and evidence | Decision |
|---|---|---|
| 1 | **Timestamps are ranch-local, not UTC**, including `activated_at_utc`. It equals `grazing_start_date` on 846 of 847 rows (1 second apart on the other). 7 breaks span a daylight-saving change and their reported duration is off by exactly 60 minutes from `end - start` unless the times are read as `America/Chicago`. Read that way, all 847 durations agree to within a minute. Starts also cluster in daylight hours local. | Convert from the ranch time zone in the pasture file. Keep the verbatim values in `start_local`, `end_local`, `partner_activated_at`. |
| 2 | **One start time happened twice**: `2025-11-02 01:37:12` is in the repeated hour when clocks went back. | Choose the instant that agrees with the partner's own duration (07:37:12Z). Flag `time_ambiguous_resolved_by_duration`. A wall time in the skipped spring hour is flagged `time_nonexistent_local`. |
| 3 | **The same break arrives in more than one delivery** (65 breaks are in both the all-time and Aug-Sep files), and **mob names are changed retroactively**: 17 of those are `NORTH ` in one file and `North Group` in the other. | Break identity is ranch + activation time; the mob name is not part of it. Newest delivery wins, where newest is read from the data (latest activation in the file), not from load order or file name. Flag `mob_name_revised`; `core.break_source` lists every raw row per break. |
| 4 | **Late rows**: 2 breaks in the Aug-Sep file fall inside the period the all-time file already covered, but are not in it. | Deliveries are unioned. A delivery never replaces a date window, and a missing row is never treated as a delete. |
| 5 | **Mob names are free text**: trailing spaces (`Bulls `, `L Hfrs `), case (`NORTH ` vs crosswalk `North`). | Match on trimmed, whitespace-collapsed, case-insensitive names. Nothing more aggressive: `FApairs` does not auto-match `FA Pairs`. The crosswalk's `updated_at` is not used as an effective date (`North Group` breaks predate its row). |
| 6 | **63 breaks have no herd**: `Calved hfrs` (33), `FApairs` (16), `DON’T USE` (6), blank (3), `North day 2` (3), `Mob - 1.` (2). | Quarantined with a reason code. Where the data supports it, a suggested herd with the evidence: `Calved hfrs` starts 28 s after the last `Hfrs` break with the same head count (suggest HRD-202); `FApairs` takes over from `FA Pairs` (HRD-203); the blank rows fill a four-day hole in `FA Pairs` (HRD-203). Suggestions are never applied automatically. |
| 7 | **Head count of 0 on 17 breaks**, 15 of them in real mobs with normal counts before and after. | Treated as a collar dropout, not an empty paddock: carry the herd's last known count forward. Flag `head_count_zero` on the break and `head_count_imputed` on the herd break and grazing record. The reported value is kept. |
| 8 | **A mob's next break starts before the previous one ends**, 15 times in mapped herds, by 26 to 561 minutes. | A herd is in one place at a time: the earlier break ends at the next activation (`effective_end_utc`). The reported end stays in `end_utc`. Flag `end_trimmed_overlap`. Without this, 4,795 herd-minutes would be counted twice. |
| 9 | **Breaks cross pasture lines**: 74 mapped breaks, 68 of them on the line created when Creek Trap was split. | Split by area (rule A below). |
| 10 | **Pasture boundaries change**: Creek Trap became Creek Trap North and South at 2026-06-01T05:00Z, and 2 breaks were active across that moment. | Pastures are joined on their validity window and a break is cut in time at the change (rule D). |
| 11 | **31 Bulls breaks are outside every pasture**, all in one 5.9 acre spot west of South Flat, used repeatedly from Oct 2025 to Oct 2026. | No grazing record; kept in `mart.unassigned_grazing` (254 animal-days). `ops.unmapped_area_summary` reports it as one line with a location: almost certainly a paddock missing from PastureMap. |
| 12 | **19 breaks stick out of a pasture** by 2% to 38% of their area. | Clipped to the pasture; the herd's time is given to the part inside (rule C). Flag `partly_outside_pastures`. |
| 13 | **Reported area disagrees with the shape** on 15 breaks: the polygon is 11% to 78% larger than `total_grazing_area_acres`. The other 767 agree to within 0.8%. | Flag `area_mismatch`. Acres are computed from geometry everywhere, since clipping to pastures needs the shape anyway. Both values are kept. |
| 14 | **The same shape is re-activated back to back** 31 times, usually with `new_grazing_area_acres` = 0. | Kept as separate breaks. Acres grazed for a visit is the area of the union of its shapes, so repeated ground is counted once. |

Not issues, but checked: no invalid polygons, no unparseable values, no rows rejected, no duplicate keys within a file.

## Rules for pasture grazing records

Thresholds are one row in `core.rule_config`; changing one is an update and a `rebuild`.

- **A. Crossing a pasture line.** The break is split between the pastures in proportion to its area inside each. Animal-days are conserved. This assumes the mob uses the break evenly. `head_count` on the record stays the herd size, and `herd_share` says what fraction of the herd's time was attributed to this pasture.
- **B. Slivers.** An overlap under 2% of the break is fence-line noise and is ignored.
- **C. Outside every pasture.** If less than 50% of the break is inside pastures, there is no grazing record; the time goes to `mart.unassigned_grazing`. In this data nothing falls between 62% inside and 0% inside, so the threshold is not delicate.
- **D. Pasture changes.** A break active across a `valid_from`/`valid_to` is cut at that instant.
- **E. Visits.** A visit is a run of consecutive breaks by one herd touching the same pasture. It ends when the herd's next break does not touch the pasture, or after a gap of more than 24 hours.

Record fields: `time_in_utc`, `time_out_utc`, `head_count` (time-weighted mean, with min and max), `animal_days`, `acres_grazed`, `days_grazed`, `break_ids`, `flags`, `grazed_geom`.

## Safe reruns and lineage

- **Raw is keyed by content.** A delivery is identified by its SHA-256, so loading it again, or under another file name, lands nothing new.
- **Everything else is rebuilt from raw in one transaction.** The result depends only on the set of raw rows, so load order cannot matter. Ids are deterministic hashes, so they survive rebuilds.
- **Each run records three fingerprints**: code, inputs, outputs. Same inputs and code must give the same output fingerprint; the order test asserts exactly that.
- **Trace any output row**: `SELECT * FROM ops.record_lineage WHERE record_id = '...'` returns the breaks, raw rows, files and load run behind a grazing record.

## Beyond the core

- **Contract check before anything reaches PastureMap** ([pipeline/contract.py](pipeline/contract.py)). A delivery with a renamed column, a changed timestamp format, or a unit change is landed but marked `held`; downstream keeps the last good data. Unit changes are caught by comparing reported acres with polygon area and reported minutes with `end - start`.
- **Load report** per run, printed and stored on `raw.load_run.report`.
- **Rest days**: `SELECT * FROM mart.pasture_rest_days('2026-10-05 00:00+00')`. It follows the ground, not the pasture id, so both halves of Creek Trap inherit grazing from before the split.
- **CI**: [.github/workflows/ci.yml](.github/workflows/ci.yml) runs the tests and an end-to-end load on every push, against the same `postgis/postgis:16-3.4` image as `docker-compose.yml`.

## Tests

19 tests in two files:

- [tests/test_real_deliveries.py](tests/test_real_deliveries.py): on the real pack. Any load order and a repeated file give identical tables; every break is mapped or quarantined, never both; local times become the right UTC instants; a break sent under two mob names is one break; animal-days are conserved; a break is cut where a pasture changes; every output row traces to raw.
- [tests/test_rules.py](tests/test_rules.py): one rule each on a two-pasture ranch where the answer is obvious. Area split, slivers, outside every pasture, visits, overlap trimming, zero head count, quarantine and release, held deliveries (4 kinds), a wall time that never happened.

## Limits and things I would confirm with the partner

- **Break identity is an inference.** Ranch + activation time is unique in every file and consistent across them, and the contract check holds any file where it is not. A partner break id would replace it.
- **Two corrections of the same period cannot be ordered** from content alone; the tie is broken by file hash. In production I would order by when the delivery was received.
- **Quarantined grazing is missing from records and rest days** until mapped. `Calved hfrs` and `FApairs` hold about 3,690 animal-days.
- **The crosswalk has no ranch column.** Fine for one ranch; it must be added before a second.
- **What `grazing_end_date` and `new_grazing_area_acres` mean** is undocumented. I do not use the latter.

## What I would do next

1. **Send the partner three questions** (30 min): are timestamps local, is there a break id, what does the end time mean when the next break starts earlier.
2. **Give the ranch account team a way to say "not a real herd"** (1-2 h): an ignore disposition in the crosswalk, so test mobs leave quarantine and the queue can reach zero.
3. **Order deliveries by received time** (1 h): carry it from the ingest metadata into `raw.delivery_file`.
4. **Grazing intensity per H3 cell per month** (2-3 h), the stretch item I skipped: `h3-pg` over `core.break_pasture_portion`, animal-days spread by area.
5. **`rebuild --as-of <date>`** (2-3 h): the raw rows, reference file versions and fingerprints needed are already stored.
6. **Publish step for PastureMap** (2 h): upsert by `record_id`, delete records whose id disappeared, inside one transaction.
7. **Rebuild per ranch instead of globally** (3-4 h), before the second ranch.

## Time spent

2 Hours

## AI use

I used Claude Code throughout: to profile the three deliveries, to draft the SQL, Python, tests and this README, and to write the design note.

How the result was checked:

- The pipeline was run end to end and the totals above were read from the database.
- Each data issue in the table was first found by independent profiling scripts in plain Python, then reproduced by the pipeline (same counts).
- All 19 tests pass. Each main rule was also deliberately broken once (8 mutations) and the matching test failed each time.
- It was run against PostgreSQL 16.11 with PostGIS 3.4.2 installed directly.
- The tests and the end-to-end load also pass in GitHub Actions on the `postgis/postgis:16-3.4` image. The first CI run failed on one test that sorted file names in the database (the CI database sorts text differently); the test was fixed, the pipeline was not affected.

What I verified myself:

- I ran the pipeline and checked the load report totals (847 raw rows, 782 breaks, 719 mapped, 63 quarantined).
- I ran the test suite and saw all 19 tests pass.
- I read every decision in the data issues table and the pasture rules, and I agree with each one.
- I spot-checked the source data by hand against some of the issues, such as the mob-name variants and the daylight-saving rows.
