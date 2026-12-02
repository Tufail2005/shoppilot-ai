"""Check an additive Phase 14 upgrade with populated Phase 13 support records."""

import json
import sys
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from tests.conftest import ADMIN_DATABASE_URL, _require_isolated_stack
from tests.test_phase_13_human_decisions import Finance, _api_connection, _decision, _payload


def snapshot(db):
    tables = {
        "public": ["orders", "tickets", "ticket_messages", "escalations", "audit_logs"],
        "shoppilot_ticket": ["jobs", "order_facts", "return_policies", "refund_decisions", "escalation_decisions"],
    }
    return {
        f"{schema}.{table}": [
            row[0] for row in db.execute(
                sql.SQL("select to_jsonb(t)::text from {} t order by to_jsonb(t)::text").format(
                    sql.Identifier(schema, table),
                ),
            )
        ]
        for schema, names in tables.items() for table in names
    }


def main(stage: str, path: Path):
    _require_isolated_stack()
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as db:
        versions, = db.execute("select count(*) from supabase_migrations.schema_migrations").fetchone()
        if stage == "before":
            assert versions == 27
            password = uuid4().hex
            db.execute(sql.SQL("alter role shoppilot_ticket_worker password {}").format(sql.Literal(password)))
            finance = Finance(db, make_conninfo(ADMIN_DATABASE_URL, user="shoppilot_ticket_worker", password=password), "50.01")
            target, _ = finance.proposal()
            with _api_connection() as api:
                outcome = _decision(api, target, "approve", _payload(db, target))
                assert "error" not in outcome, outcome
            assert str(finance.reserved()) == "50.01"
            path.write_text(json.dumps(snapshot(db)), encoding="utf-8")
        else:
            assert stage == "after" and versions == 28
            assert snapshot(db) == json.loads(path.read_text(encoding="utf-8"))
            assert db.execute(
                "select reserved_amount,settlement from shoppilot_ticket.refund_decisions"
            ).fetchone()[1] == "not_settled"
            print("Populated Phase 13 upgrade preserved support, jobs, decisions, reservation and audit rows exactly.")


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
