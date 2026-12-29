"""Command line.

    python -m pipeline run                      load everything in data/ and rebuild
    python -m pipeline run path/to/file.csv     load specific deliveries and rebuild
    python -m pipeline rebuild                  re-apply crosswalk, pastures and rules; load nothing new
    python -m pipeline report                   print the latest load report again
    python -m pipeline reset --yes              drop everything the pipeline owns
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import psycopg

from . import build, report
from .config import DATA_DIR, database_url
from .runner import run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pipeline", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database-url", default=None, help="defaults to $DATABASE_URL, then docker-compose.yml")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="land deliveries and rebuild")
    p_run.add_argument("deliveries", nargs="*", type=Path, help="delivery CSVs (default: all in --data-dir)")
    p_run.add_argument("--data-dir", type=Path, default=DATA_DIR)

    p_rebuild = sub.add_parser("rebuild", help="rebuild from what is already landed")
    p_rebuild.add_argument("--data-dir", type=Path, default=DATA_DIR)

    sub.add_parser("report", help="print the latest load report")

    p_reset = sub.add_parser("reset", help="drop every schema the pipeline owns")
    p_reset.add_argument("--yes", action="store_true", help="required: this deletes the raw landing too")

    args = parser.parse_args(argv)
    db_url = args.database_url or database_url()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # mob names are not always ASCII

    if args.command == "run":
        result = run(deliveries=args.deliveries or None, data_dir=args.data_dir, db_url=db_url)
        print(result.text())
    elif args.command == "rebuild":
        result = run(deliveries=[], data_dir=args.data_dir, db_url=db_url)
        print(result.text())
    elif args.command == "report":
        with psycopg.connect(db_url) as conn:
            row = conn.execute(
                """SELECT load_run_id, code_fingerprint, input_fingerprint, output_fingerprint, report
                   FROM raw.load_run WHERE status = 'succeeded' ORDER BY load_run_id DESC LIMIT 1""").fetchone()
        if not row:
            print("No successful load run yet. Run: python -m pipeline run")
            return 1
        run_info = dict(zip(["load_run_id", "code_fingerprint", "input_fingerprint", "output_fingerprint"], row))
        print(report.render(row[4], run_info))
    elif args.command == "reset":
        if not args.yes:
            print("This drops raw, ref, core, mart and ops. Re-run with --yes to confirm.")
            return 1
        with psycopg.connect(db_url, autocommit=True) as conn:
            build.reset(conn)
        print("Dropped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
