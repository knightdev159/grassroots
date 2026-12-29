# Design note: running this in production

**1. Running it on AWS**
- The same container on ECS Fargate, started by Step Functions: land, contract check, rebuild, checks, publish. Triggered by the S3 event for a new file, plus a daily schedule that catches missed events and alerts when a ranch's monthly file is late.
- Step Functions rather than Airflow: one linear, event-driven job that runs a few times a month per ranch, with no always-on scheduler to pay for. Revisit when there are many interdependent datasets.
- Deploy with Terraform; GitHub Actions tests against PostGIS, builds the image, pushes to ECR. Schema changes as versioned migrations.
- Monitor from `raw.load_run`, which already stores a report per run. Alarm on: failed run, held delivery, quarantine growing, missing delivery, outputs changing when inputs did not.

**2. Getting the files**
- A dedicated SES inbound address instead of a shared inbox. SES writes the email to S3; a Lambda stores each attachment by content hash with sender and received time.
- The ranch comes from the file's content, not the sender, so a forwarded email changes nothing. Duplicates are harmless because raw is keyed by hash.
- First asks to the partner, in order: a stable break id and mob id; ISO-8601 timestamps with an offset; delivery by API or S3 instead of email; a schema version and stated units.

**3. Format changes**
- Caught at landing by the contract check already built: header, parse rate, key uniqueness, and two unit checks that need no documentation (reported acres against polygon area, reported minutes against end minus start).
- A failing delivery is landed but held. Downstream is not rebuilt from it, so PastureMap keeps the last good data, with a per-ranch "data through" date so staleness is visible. Once the adapter is fixed the file is released without re-sending.
- Next: compare the new mart with the previous one (animal-days, records per herd) before publishing.

**4. Reproducibility**
- Inputs: raw files immutable in S3 by hash; raw tables append-only with load time; every version of the pastures and crosswalk files stored whole.
- Code and rules: image digest and code fingerprint on each run; `core.rule_config` is part of the input fingerprint.
- Outputs: each published run writes core and mart to S3 as Parquet under its run id.
- "The data as of date D" is the last successful run on or before D. Science stores that run id with each model result.

**5. Access and consent**
- Enforce in the database: `ranch_id` on every row and Postgres row-level security on core and mart, so an application bug cannot leak another ranch. S3 prefixes per ranch with matching IAM. Science has its own role, limited to ranches whose consent covers research.
- A consent table (ranch, partner, scope, granted, withdrawn) is checked at ingest.
- On withdrawal: stop ingesting and stop serving that ranch's partner data at once. Then delete per the agreement: raw rows, files and snapshots, and rebuild. Everything derives from raw, so deletion is complete and lineage shows what was affected. Model runs that used the data are marked so reruns exclude it.

**6. Scale and next steps**
- 300 ranches, four partners: one adapter per partner (columns, units, time semantics, contract) into the same break schema; everything after `core.break` is shared. Rebuild per ranch instead of globally. Crosswalk keyed by partner, ranch and mob, edited through a small admin screen fed by the quarantine queue.
- Compute cost stays small (seconds of Fargate per delivery, one modest RDS instance). The real cost is people chasing mob names, so that queue is what I would optimise.
- Next two days: the partner questions, an ignore option for test mobs, received-time ordering, as-of rebuild, and the PastureMap publish step (README has detail).
