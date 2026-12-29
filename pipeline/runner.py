"""One load run: land files, rebuild, report."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from . import build, ingest, report
from .config import CROSSWALK_FILE, DATA_DIR, DELIVERY_GLOB, PASTURES_FILE, database_url


@dataclass
class RunResult:
    load_run_id: int
    code_fingerprint: str
    input_fingerprint: str
    output_fingerprint: str
    report: dict

    def text(self) -> str:
        return report.render(self.report, self.__dict__)


def run(
    deliveries: list[Path] | None = None,
    pastures: Path | None = None,
    crosswalk: Path | None = None,
    data_dir: Path = DATA_DIR,
    db_url: str | None = None,
) -> RunResult:
    """Land the given files and rebuild everything downstream.

    With no arguments it loads every delivery in ``data_dir``. Passing no
    deliveries at all is also valid: it re-applies the current crosswalk,
    pastures and rules to what is already landed.

    The whole run is one transaction. If anything fails, the database is left
    exactly as it was, apart from a load_run row saying the run failed.
    """
    db_url = db_url or database_url()
    if deliveries is None:
        deliveries = sorted(data_dir.glob(DELIVERY_GLOB))
    pastures = pastures or data_dir / PASTURES_FILE
    crosswalk = crosswalk or data_dir / CROSSWALK_FILE
    code = build.code_fingerprint()

    with psycopg.connect(db_url, autocommit=True) as admin:
        build.ensure_schema(admin)
        load_run_id = admin.execute(
            "INSERT INTO raw.load_run (code_fingerprint) VALUES (%s) RETURNING load_run_id", (code,)
        ).fetchone()[0]

        try:
            with psycopg.connect(db_url) as conn:  # commits on clean exit, rolls back on error
                events = [
                    ingest.load_pastures(conn, load_run_id, pastures),
                    ingest.load_crosswalk(conn, load_run_id, crosswalk),
                ]
                events += [ingest.land_delivery(conn, load_run_id, Path(p)) for p in deliveries]
                for seq, event in enumerate(events, start=1):
                    conn.execute(
                        """INSERT INTO raw.load_event (load_run_id, seq, kind, file_name, file_sha256, outcome, rows_in)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                        (load_run_id, seq, event.kind, event.file_name, event.file_sha256,
                         event.outcome, event.rows_in))

                build.rebuild(conn)

                result = RunResult(
                    load_run_id=load_run_id,
                    code_fingerprint=code,
                    input_fingerprint=build.input_fingerprint(conn, code),
                    output_fingerprint=build.output_fingerprint(conn),
                    report=report.collect(conn, events),
                )
                conn.execute(
                    """UPDATE raw.load_run
                       SET status = 'succeeded', finished_at = now(),
                           input_fingerprint = %s, output_fingerprint = %s, report = %s
                       WHERE load_run_id = %s""",
                    (result.input_fingerprint, result.output_fingerprint, Jsonb(result.report), load_run_id))
        except Exception:
            admin.execute(
                "UPDATE raw.load_run SET status = 'failed', finished_at = now() WHERE load_run_id = %s",
                (load_run_id,))
            raise
    return result
