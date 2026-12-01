"""Explicit, dry-run-first scheduling against a selected deployment database."""

import argparse
import os
from uuid import UUID

import psycopg


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ticket_ids", nargs="+", type=UUID)
    parser.add_argument("--operation", choices=("historical", "reopen", "recovery"), default="historical")
    parser.add_argument("--predecessor", type=UUID)
    parser.add_argument("--apply", action="store_true", help="Commit each eligible ticket instead of previewing.")
    args = parser.parse_args()
    if len(args.ticket_ids) > 50 or len(set(args.ticket_ids)) != len(args.ticket_ids):
        parser.error("Select 1–50 distinct tickets.")
    if args.operation != "historical" and (len(args.ticket_ids) != 1 or args.predecessor is None):
        parser.error("Recovery and reopen require one explicit ticket and predecessor job.")
    if args.operation == "historical" and args.predecessor is not None:
        parser.error("Historical enrollment does not accept a predecessor.")
    if not (dsn := os.getenv("TICKET_DEPLOYMENT_DATABASE_URL")):
        parser.error("Set TICKET_DEPLOYMENT_DATABASE_URL for the reviewed target.")

    failed = False
    try:
        with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
            if conn.execute("SELECT current_user").fetchone()[0] != "postgres":
                parser.error("Use the ticket migration owner.")
            for ticket in args.ticket_ids:
                try:
                    with conn.transaction():
                        conn.execute("SET LOCAL statement_timeout = '2s'")
                        conn.execute("SET LOCAL lock_timeout = '1s'")
                        result = conn.execute(
                            "SELECT shoppilot_ticket.schedule_existing(%s,%s,%s,%s)",
                            (ticket, args.operation, args.predecessor, not args.apply),
                        ).fetchone()[0]
                    print(f"{ticket}: {result}")
                except psycopg.Error:
                    print(f"{ticket}: database_error_retry_same_ticket")
                    failed = True
    except psycopg.Error:
        parser.exit(1, "Ticket scheduling database unavailable.\n")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
