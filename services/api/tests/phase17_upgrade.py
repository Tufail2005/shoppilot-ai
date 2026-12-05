import json
import sys
from pathlib import Path

import psycopg
from psycopg import sql

from tests.conftest import ADMIN_DATABASE_URL, _require_isolated_stack
from tests.prepare_phase610_stack import phase16_snapshot
from tests.security_support import create_user

VERSIONS = ["20261203150000", "20261204150000", "20261205100000"]
FUNCTION = "shoppilot_ticket.admin_analytics(uuid,integer,date,date)"
ADMIT = "shoppilot_guardrail.admit_analytics(uuid)"


def state(conn):
    snapshot = phase16_snapshot(conn)
    snapshot["prior routine ACLs"] = conn.execute(
        """
        select jsonb_agg(to_jsonb(q) order by signature) from (
            select p.oid::regprocedure::text as signature, proacl::text, proowner::text,
                   proconfig, prosecdef, pg_get_functiondef(p.oid) as definition
            from pg_proc p join pg_namespace n on n.oid=p.pronamespace
            where nspname in ('shoppilot_ticket','shoppilot_guardrail','shoppilot_checkpoint')
              and p.prokind = 'f' and proname not in ('admin_analytics','admit_analytics')
        ) q
        """
    ).fetchone()[0]
    for table in ("messages", "feedback", "tool_runs"):
        snapshot[table] = conn.execute(
            sql.SQL("select to_jsonb(t)::text from public.{} t order by 1").format(sql.Identifier(table)),
        ).fetchall()
        snapshot[table] = [row[0] for row in snapshot[table]]
    return snapshot


def verify(stage, path):
    _require_isolated_stack()
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        versions = [row[0] for row in conn.execute(
            "select version from supabase_migrations.schema_migrations order by version"
        )]
        if stage == "before":
            assert len(versions) == 30 and versions[-1] == "20261202120000"
            customer = create_user()
            conn.execute(
                """
                insert into public.tickets(customer_id,subject,status,created_at,ai_scheduling_required)
                values (%s,'Phase 17 populated upgrade','resolved',now()-interval '5 days',false)
                """, (customer.id,),
            )
            before = state(conn)
            assert before["shoppilot_ticket.refund_decisions"], "Must retain the run-owned synthetic reservation"
            path.write_text(json.dumps({"versions": versions, "business": before}), encoding="utf-8")
        else:
            before = json.loads(path.read_text(encoding="utf-8"))
            assert versions == before["versions"] + VERSIONS
            assert state(conn) == before["business"]
            # The only executable role for the read routine is the API role.
            assert conn.execute(
                """
                select array_agg(rolname order by rolname) from pg_roles
                where not rolsuper and rolname <> 'postgres' and has_function_privilege(
                    oid,%s,'execute')
                """, (FUNCTION,),
            ).fetchone()[0] == ["shoppilot_api"]
            assert conn.execute(
                """
                select array_agg(rolname order by rolname) from pg_roles
                where not rolsuper and rolname <> 'postgres' and has_function_privilege(
                    oid,%s,'execute')
                """, (ADMIT,),
            ).fetchone()[0] == ["shoppilot_api"]
            assert conn.execute(
                "select prosecdef, provolatile, proconfig, pg_get_userbyid(proowner) "
                "from pg_proc where oid=%s::regprocedure", (FUNCTION,),
            ).fetchone() == (
                True, "s",
                ['search_path=""', 'TimeZone=UTC', 'work_mem=32MB',
                  'plan_cache_mode=force_custom_plan', 'enable_nestloop=off'],
                "postgres",
            )
            # The rejected projection schema and all of its objects are gone.
            assert conn.execute(
                "select count(*) from pg_namespace where nspname='shoppilot_analytics'"
            ).fetchone() == (0,)
            for table in ("state", "event", "ticket_fact"):
                assert conn.execute(
                    "select to_regclass(%s)", (f"shoppilot_analytics.{table}",),
                ).fetchone() == (None,)
            # Both migrations keep the Phase 16 application inventory:
            # 34 RLS-enabled tables across the four application schemas.
            for schema, count in (("public", 14), ("shoppilot_ticket", 8),
                                  ("shoppilot_guardrail", 7), ("shoppilot_checkpoint", 5)):
                assert conn.execute(
                    "select count(*), count(*) filter (where relrowsecurity) from pg_class "
                    "where relnamespace=%s::regnamespace and relkind in ('r','p')", (schema,),
                ).fetchone() == (count, count)
            # The shared admission ledger carries the analytics cooldown class.
            assert conn.execute(
                "select 'admin_analytics'::shoppilot_guardrail.request_class::text"
            ).fetchone() == ("admin_analytics",)
            # A populated database answers every supported preset through the
            # on-demand aggregate and rejects unsupported ranges.
            actor = conn.execute(
                "select id from public.profiles where role='admin' order by id limit 1"
            ).fetchone()[0]
            for preset, days in (("1d", 1), ("7d", 7), ("30d", 30)):
                result = conn.execute(
                    "select shoppilot_ticket.admin_analytics(%s,%s,null,null)",
                    (actor, days),
                ).fetchone()[0]
                assert result["range"]["selection"] == preset
                assert len(result["daily"]) == days
            today = conn.execute(
                "select (statement_timestamp() at time zone 'UTC')::date"
            ).fetchone()[0]
            for args in ((90, None, None), (None, today, today)):
                try:
                    conn.execute(
                        "select shoppilot_ticket.admin_analytics(%s,%s,%s,%s)",
                        (actor, *args),
                    )
                except psycopg.errors.InvalidParameterValue:
                    pass
                else:
                    raise AssertionError(f"Unsupported analytics arguments {args} were accepted")
            print(f"Populated 30-to-{len(versions)} upgrade preserved business records, "
                  "installed the on-demand analytics routine and answered every preset.")


if __name__ == "__main__":
    verify(sys.argv[1], Path(sys.argv[2]))
