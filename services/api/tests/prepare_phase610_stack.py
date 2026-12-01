"""Prepare and check a disposable Phase 6.10 verification database."""

import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from psycopg import connect, errors, sql


LEGACY_USERS = (
    ("7a23da22-763c-4d79-a03d-70d044c44f38", "agenttest@gmail.com", "Agent Test"),
    ("d7cc6c41-6dee-4ae0-a9a1-e1997c2ac6fe", "bob@gmail.com", "Bob Smith"),
)
CLAIM_COLUMNS = ("ingestion_attempt", "ingestion_expires_at")


def privilege_snapshot(conn):
    columns = conn.execute(
        """
        SELECT grantor, grantee, table_name, column_name, privilege_type, is_grantable
        FROM information_schema.column_privileges WHERE table_schema = 'public'
        ORDER BY 1, 2, 3, 4, 5, 6
        """
    ).fetchall()
    boundaries = {}
    for name, query in {
        "tables": "SELECT * FROM information_schema.table_privileges WHERE table_schema = 'public'",
        "routines": "SELECT * FROM information_schema.routine_privileges WHERE routine_schema IN ('public', 'private')",
        "rls": "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
               "WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p')",
        "policies": "SELECT * FROM pg_policies WHERE schemaname = 'public'",
        "schema": "SELECT nspname, nspacl::text FROM pg_namespace WHERE nspname IN ('public', 'private')",
        "defaults": "SELECT * FROM pg_default_acl",
        "memberships": "SELECT * FROM pg_auth_members",
        "roles": "SELECT * FROM pg_roles",
    }.items():
        boundaries[name] = conn.execute(
            "SELECT to_jsonb(q)::text FROM (" + query + ") q ORDER BY 1"
        ).fetchall()
    return {"columns": columns, **boundaries}


def document_snapshot(conn):
    return conn.execute(
        """
        SELECT (to_jsonb(d) - ARRAY['ingestion_attempt', 'ingestion_expires_at'])::text,
               to_jsonb(c)::text
        FROM public.documents d JOIN public.document_chunks c ON c.document_id = d.id
        ORDER BY d.id, c.id
        """
    ).fetchall()


def chat_snapshot(conn, conversation_id):
    return conn.execute(
        """
        SELECT to_jsonb(c)::text,
               (to_jsonb(m) - ARRAY['client_message_id', 'reply_to_message_id'])::text,
               to_jsonb(f)::text
        FROM public.conversations c
        JOIN public.messages m ON m.conversation_id = c.id
        LEFT JOIN public.feedback f ON f.message_id = m.id
        WHERE c.id = %s
        ORDER BY m.id
        """,
        (conversation_id,),
    ).fetchall()


def before_claims(conn, snapshot_path):
    with conn.transaction():
        assert conn.execute("SELECT count(*) FROM public.documents").fetchone() == (0,)
        conn.execute(
            """
            INSERT INTO public.documents (title, storage_path, visibility, status, failure_stage, failure_message)
            VALUES ('Legacy processing', 'uploads/phase612-processing.pdf', 'internal', 'processing', NULL, NULL),
                   ('Legacy ready', 'uploads/phase612-ready.pdf', 'public', 'ready', NULL, NULL),
                   ('Legacy failed', 'uploads/phase612-failed.pdf', 'internal', 'failed', 'unexpected', 'fixture')
            """
        )
        conn.execute(
            "INSERT INTO public.document_chunks (document_id, content, chunk_index) "
            "SELECT id, title, 0 FROM public.documents"
        )
        conversation_id = conn.execute(
            "INSERT INTO public.conversations (user_id, title) "
            "VALUES (%s, 'Legacy conversation') RETURNING id",
            (LEGACY_USERS[0][0],),
        ).fetchone()[0]
        message_id = conn.execute(
            "INSERT INTO public.messages (conversation_id, role, content) "
            "VALUES (%s, 'user', 'Legacy question'), (%s, 'assistant', 'Legacy answer') "
            "RETURNING id, role",
            (conversation_id, conversation_id),
        ).fetchall()
        assistant_id = next(row[0] for row in message_id if row[1] == "assistant")
        conn.execute(
            "INSERT INTO public.feedback (message_id, rating) VALUES (%s, 1)",
            (assistant_id,),
        )
        snapshot_path.write_text(json.dumps({
            "privileges": privilege_snapshot(conn), "documents": document_snapshot(conn),
            "conversation_id": str(conversation_id),
            "chat": chat_snapshot(conn, conversation_id),
        }), encoding="utf-8")


def check_claim_schema(conn):
    rows = conn.execute(
        """
        SELECT column_name, udt_name, is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'documents'
          AND column_name = ANY(%s)
        ORDER BY column_name
        """,
        (list(CLAIM_COLUMNS),),
    ).fetchall()
    assert rows == [
        ("ingestion_attempt", "uuid", "YES", None),
        ("ingestion_expires_at", "timestamptz", "YES", None),
    ], rows
    with conn.transaction(force_rollback=True):
        document_id = conn.execute(
            "INSERT INTO public.documents (title, storage_path) "
            "VALUES ('Constraint probe', 'uploads/phase612-probe.pdf') RETURNING id"
        ).fetchone()[0]
        for fields, constraint in (
            ("ingestion_attempt = gen_random_uuid()", "documents_claim_fields_paired"),
            ("ingestion_expires_at = clock_timestamp()", "documents_claim_fields_paired"),
            ("status = 'ready', ingestion_attempt = gen_random_uuid(), "
             "ingestion_expires_at = clock_timestamp()", "documents_terminal_has_no_claim"),
            ("status = 'failed', ingestion_attempt = gen_random_uuid(), "
             "ingestion_expires_at = clock_timestamp()", "documents_terminal_has_no_claim"),
        ):
            try:
                with conn.transaction():
                    conn.execute("UPDATE public.documents SET " + fields + " WHERE id = %s", (document_id,))
            except errors.CheckViolation as exc:
                assert exc.diag.constraint_name == constraint
            else:
                raise AssertionError(f"{constraint} allowed invalid values")


def after_claims(conn, snapshot_path):
    check_claim_schema(conn)
    before = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert [list(row) for row in document_snapshot(conn)] == before["documents"]
    conversation_id = before["conversation_id"]
    assert [list(row) for row in chat_snapshot(conn, conversation_id)] == before["chat"]
    assert conn.execute(
        "SELECT count(*) FROM public.messages WHERE conversation_id = %s "
        "AND (client_message_id IS NOT NULL OR reply_to_message_id IS NOT NULL)",
        (conversation_id,),
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM public.documents "
        "WHERE ingestion_attempt IS NOT NULL OR ingestion_expires_at IS NOT NULL"
    ).fetchone() == (0,)

    after = privilege_snapshot(conn)
    old_columns = {tuple(row) for row in before["privileges"].pop("columns")}
    new_columns = set(after.pop("columns"))
    expected = {
        (grantor, grantee, table, claim, privilege, grantable)
        for grantor, grantee, table, column, privilege, grantable in old_columns
        if table == "documents" and column == "title"
        for claim in CLAIM_COLUMNS
    }
    # Phase 6.13 adds one read-only table grant. information_schema
    # expands a table grant into one column-privilege row per column.
    order_item_columns = [
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'order_items' "
            "ORDER BY ordinal_position"
        )
    ]
    expected |= {
        ("postgres", "shoppilot_api", "order_items", column, "SELECT", "NO")
        for column in order_item_columns
    }
    # Phase 7 chat persistence grants. information_schema expands each
    # table-level SELECT/INSERT grant into one row per column; the two
    # column-level UPDATE grants add one row each.
    chat_tables = ("conversations", "messages", "feedback")
    chat_columns = {
        table: [
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s "
                "ORDER BY ordinal_position",
                (table,),
            )
        ]
        for table in chat_tables
    }
    expected |= {
        ("postgres", "shoppilot_api", table, column, privilege, "NO")
        for table, columns in chat_columns.items()
        for column in columns
        for privilege in ("SELECT", "INSERT")
    }
    expected |= {
        ("postgres", "shoppilot_api", "conversations", "updated_at", "UPDATE", "NO"),
        ("postgres", "shoppilot_api", "feedback", "rating", "UPDATE", "NO"),
    }
    # The two new message columns inherit every table-level grant that
    # already covered the other message columns (owner and service_role).
    # ``content`` is the template: no column-level grant exists on
    # messages before Phase 7, so the inherited set is uniform.
    expected |= {
        (grantor, grantee, "messages", new_column, privilege, grantable)
        for grantor, grantee, table, column, privilege, grantable in old_columns
        if table == "messages" and column == "content"
        for new_column in ("client_message_id", "reply_to_message_id")
    }
    unexpected = new_columns - old_columns
    assert unexpected == expected, (
        f"unexpected new column privileges: {sorted(unexpected - expected)}; "
        f"missing: {sorted(expected - unexpected)}"
    )
    assert not old_columns - new_columns
    assert {row[1] for row in expected} == {"postgres", "service_role", "shoppilot_api"}
    assert {row[4] for row in expected if row[1] == "shoppilot_api"} == {"SELECT", "INSERT", "UPDATE"}

    # Table-level privileges: the only additions are the approved grants.
    before_tables = {tuple(row) for row in before["privileges"].pop("tables")}
    after_tables = {tuple(row) for row in after.pop("tables")}
    added = after_tables - before_tables
    assert added and not before_tables - after_tables
    approved_table_grants = {
        ("order_items", "SELECT"),
        ("conversations", "SELECT"),
        ("conversations", "INSERT"),
        ("messages", "SELECT"),
        ("messages", "INSERT"),
        ("feedback", "SELECT"),
        ("feedback", "INSERT"),
    }
    actual_table_grants = set()
    for row in added:
        payload = json.loads(row[0])
        assert payload["grantee"] == "shoppilot_api"
        assert payload["is_grantable"] == "NO"
        actual_table_grants.add((payload["table_name"], payload["privilege_type"]))
    assert actual_table_grants == approved_table_grants

    # Phase 7 adds exactly one private trigger function. The migration
    # revokes PUBLIC EXECUTE and grants nothing to the application or
    # client roles, so the only new routine privilege is the owner's.
    before_routines = {tuple(row) for row in before["privileges"].pop("routines")}
    after_routines = {tuple(row) for row in after.pop("routines")}
    new_routines = after_routines - before_routines
    assert not before_routines - after_routines
    assert len(new_routines) == 1
    routine = json.loads(new_routines.pop()[0])
    assert routine["grantee"] == "postgres"
    assert routine["routine_schema"] == "private"
    assert routine["routine_name"] == "enforce_message_reply_target"
    assert routine["privilege_type"] == "EXECUTE"

    assert json.loads(json.dumps(after)) == before["privileges"]
    assert conn.execute(
        "SELECT count(*) FROM pg_attribute "
        "WHERE attrelid = 'public.documents'::regclass AND attname = ANY(%s) AND attacl IS NOT NULL",
        (list(CLAIM_COLUMNS),),
    ).fetchone() == (0,)
    print(
        "Populated upgrade preserved legacy documents, chunks, conversation, messages, and feedback. "
        f"Exact privilege delta: {len(expected)} column entries, {len(added)} table grants, "
        "one owner-only routine grant; no changes to client privileges or RLS."
    )
    conn.execute("DELETE FROM public.conversations WHERE id = %s", (conversation_id,))
    conn.execute("DELETE FROM public.documents WHERE id = ANY(%s::uuid[])", (
        [json.loads(row[0])["id"] for row in before["documents"]],
    ))


def prepare_legacy_users(conn, stack_id):
    with conn.transaction():
        is_empty = conn.execute(
            "SELECT NOT EXISTS (SELECT FROM auth.users) "
            "AND NOT EXISTS (SELECT FROM public.profiles) "
            "AND NOT EXISTS (SELECT FROM public.documents)"
        ).fetchone()[0]
        if not is_empty:
            raise SystemExit("Legacy fixture setup requires a fresh, unseeded database.")
        conn.execute("SELECT 'support_agent'::public.user_role")
        conn.execute(
            sql.SQL("COMMENT ON DATABASE postgres IS {}").format(sql.Literal(stack_id))
        )
        for user_id, email, name in LEGACY_USERS:
            conn.execute(
                """
                INSERT INTO auth.users (
                    id, instance_id, aud, role, email, encrypted_password,
                    email_confirmed_at, created_at, updated_at, confirmation_token,
                    recovery_token, email_change, email_change_token_new,
                    raw_app_meta_data, raw_user_meta_data
                ) VALUES (
                    %s, '00000000-0000-0000-0000-000000000000',
                    'authenticated', 'authenticated', %s, '', now(), now(), now(),
                    '', '', '', '', '{"provider":"email","providers":["email"]}',
                    jsonb_build_object('full_name', %s::text)
                )
                """,
                (user_id, email, name),
            )
            conn.execute(
                "UPDATE public.profiles SET role = 'support_agent' WHERE id = %s",
                (user_id,),
            )


def check_clean_database(conn, *, audit_count=len(LEGACY_USERS)):
    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        counts = conn.execute(
            """
            SELECT (SELECT count(*) FROM public.documents),
                   (SELECT count(*) FROM public.document_chunks),
                   (SELECT count(*) FROM storage.objects WHERE bucket_id = 'documents'),
                   (SELECT count(*) FROM public.audit_logs),
                   (SELECT count(*) FROM public.audit_logs a
                    WHERE a.resource = 'public.tickets' AND a.metadata ? 'ticket_id'
                      AND NOT EXISTS (SELECT FROM public.tickets t
                                       WHERE t.id::text = a.metadata->>'ticket_id')),
                   (SELECT count(*) FROM public.conversations),
                   (SELECT count(*) FROM public.messages),
                   (SELECT count(*) FROM public.feedback)
            """
        ).fetchone()
        rls = conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE relrowsecurity) FROM pg_class "
            "WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p')"
        ).fetchone()
        print(f"Disposable documents/chunks/objects/audit rows/orphans/conversations/messages/feedback: {counts}. RLS: {rls}.")
        if counts != (0, 0, 0, audit_count, 0, 0, 0, 0) or rls != (14, 14):
            raise SystemExit("Disposable database has fixture residue or unexpected RLS state.")
        if conn.execute("select to_regnamespace('shoppilot_ticket')").fetchone()[0]:
            assert conn.execute(
                """
                select array_agg(relname order by relname),bool_and(relrowsecurity)
                from pg_class where relnamespace='shoppilot_ticket'::regnamespace and relkind='r'
                """
            ).fetchone() == ([
                "jobs","knowledge_answers","order_facts","refund_decisions","return_policies","synthetic_activation",
            ], True)
            for role in ("anon","authenticated","service_role"):
                assert not conn.execute(
                    "select has_schema_privilege(%s,'shoppilot_ticket','USAGE')", (role,),
                ).fetchone()[0]
            assert conn.execute(
                """
                select count(*) from shoppilot_ticket.jobs
                """
            ).fetchone() == (0,)
            print("Phase 12 private tables: 6/6 RLS; no browser or service-role schema access; no job residue.")
        if conn.execute("SELECT to_regnamespace('shoppilot_checkpoint')").fetchone()[0]:
            assert conn.execute(
                """
                SELECT (SELECT count(*) FROM shoppilot_checkpoint.threads),
                       (SELECT count(*) FROM shoppilot_checkpoint.checkpoints),
                       (SELECT count(*) FROM shoppilot_checkpoint.checkpoint_blobs),
                       (SELECT count(*) FROM shoppilot_checkpoint.checkpoint_writes)
                """
            ).fetchone() == (0, 0, 0, 0), "Disposable checkpoint residue"


def phase8_upgrade(conn, stage, snapshot_path):
    fields = ("client_request_id", "creation_fingerprint")
    tickets = conn.execute(
        "SELECT (to_jsonb(t) - %s::text[])::text FROM public.tickets t ORDER BY id",
        (list(fields),),
    ).fetchall()
    assert tickets, "The Phase 7 upgrade fixture must contain tickets"
    privileges = privilege_snapshot(conn)
    if stage == "before-phase8":
        snapshot_path.write_text(json.dumps({"tickets": tickets, "privileges": privileges}), encoding="utf-8")
        return

    before = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert [list(row) for row in tickets] == before["tickets"]
    assert conn.execute(
        "SELECT count(*) FROM public.tickets WHERE client_request_id IS NOT NULL OR creation_fingerprint IS NOT NULL"
    ).fetchone() == (0,)
    old_columns = {tuple(row) for row in before["privileges"].pop("columns")}
    inherited = {
        (grantor, grantee, table, field, privilege, grantable)
        for grantor, grantee, table, column, privilege, grantable in old_columns
        if table == "tickets" and column == "subject"
        for field in fields
    }
    assert {row[1] for row in inherited} == {"postgres", "service_role", "shoppilot_api"}
    assert set(privileges.pop("columns")) == old_columns | inherited

    routines = [json.loads(row[0]) for row in privileges["routines"]
                if json.loads(row[0])["routine_name"] == "enforce_ticket_creation_key"]
    assert [(row["routine_schema"], row["grantee"], row["privilege_type"]) for row in routines] == [
        ("private", "postgres", "EXECUTE"),
    ]
    privileges["routines"] = [row for row in privileges["routines"] if json.loads(row[0]) not in routines]
    assert json.loads(json.dumps(privileges)) == before["privileges"]
    print("Populated Phase 7 ticket upgrade preserved every ticket, RLS, and all existing role grants.")


def phase9_upgrade(conn, stage, path):
    fixture_id = "889ea8c7-70f8-4e7c-8aa2-7d8f42d92cad"
    before = stage == "before-phase9"
    with conn.transaction():
        if before:
            conn.execute(
                "INSERT INTO public.conversations(id, user_id, title, summary) "
                "VALUES (%s, %s, 'Phase 8 conversation', 'Unwatermarked legacy summary')",
                (fixture_id, LEGACY_USERS[0][0]),
            )
            user_message = conn.execute(
                "INSERT INTO public.messages(conversation_id, role, content, client_message_id) "
                "VALUES (%s, 'user', 'Legacy question', gen_random_uuid()) RETURNING id",
                (fixture_id,),
            ).fetchone()[0]
            answer = conn.execute(
                "INSERT INTO public.messages(conversation_id, role, content, reply_to_message_id) "
                "VALUES (%s, 'assistant', 'Legacy answer', %s) RETURNING id",
                (fixture_id, user_message),
            ).fetchone()[0]
            conn.execute("INSERT INTO public.feedback(message_id, rating) VALUES (%s, 1)", (answer,))
        rows = conn.execute(
            """
            SELECT (to_jsonb(c) - 'summary_through_message_id')::text,
                   (to_jsonb(m) - 'memory_position')::text, to_jsonb(f)::text
            FROM public.conversations c JOIN public.messages m ON m.conversation_id = c.id
            LEFT JOIN public.feedback f ON f.message_id = m.id WHERE c.id = %s
            ORDER BY m.id
            """, (fixture_id,),
        ).fetchall()
        privileges = privilege_snapshot(conn)
        if before:
            path.write_text(json.dumps({"rows": rows, "privileges": privileges}), encoding="utf-8")
            return
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        assert len(rows) == 2 and [list(row) for row in rows] == snapshot["rows"]
        assert conn.execute(
            "SELECT count(*) FROM public.messages WHERE conversation_id = %s AND memory_position IS NOT NULL",
            (fixture_id,),
        ).fetchone() == (0,)
        old = {tuple(row) for row in snapshot["privileges"].pop("columns")}
        current = set(privileges.pop("columns"))
        expected = {
            (grantor, grantee, table, added, privilege, grantable)
            for grantor, grantee, table, column, privilege, grantable in old
            for name, added in (
                ("conversations", "summary_through_message_id"),
                ("messages", "memory_position"),
            )
            if table == name and column == "id"
        } | {
            ("postgres", "shoppilot_api", "conversations", name, "UPDATE", "NO")
            for name in ("summary", "summary_through_message_id")
        }
        assert current == old | expected
        assert json.loads(json.dumps(privileges)) == snapshot["privileges"]
        with connect(os.environ["TEST_DATABASE_URL"], connect_timeout=5) as writer:
            position = writer.execute(
                "INSERT INTO public.messages(conversation_id, role, content, client_message_id) "
                "VALUES (%s, 'user', 'Phase 8 writer uses the default', gen_random_uuid()) "
                "RETURNING memory_position", (fixture_id,),
            ).fetchone()[0]
            assert position > 0
            writer.rollback()
        conn.execute("DELETE FROM public.conversations WHERE id = %s", (fixture_id,))
    print("Populated Phase 8 upgrade preserved transcript, feedback, RLS and exact public grant delta.")


def check_phase11_schema(conn):
    rows = conn.execute(
        """
        SELECT p.proname, p.prosecdef, p.proconfig, pg_get_userbyid(p.proowner),
               ARRAY(SELECT coalesce(r.rolname, 'PUBLIC')::text
                     FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                     LEFT JOIN pg_roles r ON r.oid = a.grantee
                     WHERE a.privilege_type = 'EXECUTE' ORDER BY r.rolname)
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'shoppilot_checkpoint' AND p.proname IN (
            'lock_commerce_authorization', 'record_tool_run', 'valid_business_ids', 'prevent_conversation_transfer'
        )
        ORDER BY p.proname
        """
    ).fetchall()
    assert rows == [
        (name, definer, ['search_path=""'], "postgres", ["postgres", "shoppilot_api"] if definer else ["postgres"])
        for name, definer in (
            ("lock_commerce_authorization", True), ("prevent_conversation_transfer", False),
            ("record_tool_run", True), ("valid_business_ids", False),
        )
    ]
    assert not conn.execute(
        "SELECT has_table_privilege('shoppilot_api', 'public.tool_runs', 'SELECT,INSERT,UPDATE,DELETE')"
    ).fetchone()[0]


def phase11_upgrade(conn, stage, path):
    before = stage == "before-phase11"
    fixture = "8fad8b75-bfe2-4dfc-9bc4-f47aeb63cc78"
    with conn.transaction():
        if before:
            conn.execute("INSERT INTO public.conversations(id, user_id) VALUES (%s, %s)", (fixture, LEGACY_USERS[0][0]))
            user = conn.execute(
                "INSERT INTO public.messages(conversation_id, role, content, client_message_id) "
                "VALUES (%s, 'user', 'Phase 10 question', gen_random_uuid()) RETURNING id", (fixture,),
            ).fetchone()[0]
            answer = conn.execute(
                "INSERT INTO public.messages(conversation_id, role, content, reply_to_message_id) "
                "VALUES (%s, 'assistant', 'Phase 10 answer', %s) RETURNING id", (fixture, user),
            ).fetchone()[0]
            conn.execute("INSERT INTO public.feedback(message_id, rating) VALUES (%s, 1)", (answer,))
            conn.execute(
                "INSERT INTO public.tool_runs(conversation_id, tool_name) VALUES (%s, 'historical_tool')",
                (fixture,),
            )
        rows = conn.execute(
            """
            SELECT to_jsonb(c)::text, (to_jsonb(m) - 'business_reference_kind' - 'business_reference_ids')::text,
                   to_jsonb(f)::text, to_jsonb(t)::text
            FROM public.conversations c JOIN public.messages m ON m.conversation_id = c.id
            LEFT JOIN public.feedback f ON f.message_id = m.id
            JOIN public.tool_runs t ON t.conversation_id = c.id
            WHERE c.id = %s ORDER BY m.id
            """,
            (fixture,),
        ).fetchall()
        privileges = privilege_snapshot(conn)
        version_count = conn.execute("SELECT count(*) FROM supabase_migrations.schema_migrations").fetchone()[0]
        assert version_count == (20 if before else 21)
        if before:
            path.write_text(json.dumps({"rows": rows, "privileges": privileges}), encoding="utf-8")
            return
        old = json.loads(path.read_text(encoding="utf-8"))
        assert [list(row) for row in rows] == old["rows"] and len(rows) == 2
        old_columns = {tuple(row) for row in old["privileges"].pop("columns")}
        current = set(privileges.pop("columns"))
        expected = {
            (grantor, grantee, table, added, privilege, grantable)
            for grantor, grantee, table, column, privilege, grantable in old_columns
            for added in ("business_reference_kind", "business_reference_ids")
            if table == "messages" and column == "id"
        }
        assert current == old_columns | expected
        assert json.loads(json.dumps(privileges)) == old["privileges"]
        check_phase11_schema(conn)
        conn.execute("DELETE FROM public.conversations WHERE id = %s", (fixture,))
    print("Populated Phase 10 upgrade preserved transcript, feedback and logs; verified exact privilege delta.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=(
        "before-m4", "before-claims", "after-claims", "after-migrations", "fresh-replay", "check",
        "before-phase8", "after-phase8",
        "before-phase9", "after-phase9", "before-phase11", "after-phase11",
    ))
    parser.add_argument("--snapshot", type=Path)
    args = parser.parse_args()
    port = int(os.environ["TEST_SUPABASE_DB_PORT"])
    stack_id = os.environ["TEST_STACK_ID"]
    admin_dsn = os.environ["TEST_ADMIN_DATABASE_URL"]
    host = ("127.0.0.1", port, "/postgres")
    admin = urlsplit(admin_dsn)
    api = urlsplit(os.environ["TEST_DATABASE_URL"])
    if (
        port in (54321, 54322)
        or not re.fullmatch(r"shoppilot_phase610_[0-9a-f]{12}", stack_id)
        or (admin.hostname, admin.port, admin.path) != host
        or (api.hostname, api.port, api.path) != host
        or admin.username != "postgres"
        or api.username != "shoppilot_api"
        or not api.password
    ):
        parser.error("Use the disposable-stack PowerShell workflow.")

    with connect(admin_dsn, autocommit=True, connect_timeout=5) as conn:
        marker = conn.execute(
            "SELECT shobj_description(oid, 'pg_database') FROM pg_database "
            "WHERE datname = current_database()"
        ).fetchone()[0]
        if args.stage == "before-m4":
            if (marker or "").startswith("shoppilot_phase610_"):
                parser.error("The disposable database already has an isolation marker.")
            prepare_legacy_users(conn, stack_id)
        elif args.stage == "fresh-replay":
            if (marker or "").startswith("shoppilot_phase610_"):
                parser.error("Fresh replay requires an unmarked disposable database.")
            migrations = Path(__file__).resolve().parents[3] / "supabase" / "migrations"
            expected = {path.name.split("_")[0] for path in migrations.glob("*.sql")}
            actual = {row[0] for row in conn.execute("SELECT version FROM supabase_migrations.schema_migrations")}
            assert actual == expected
            check_claim_schema(conn)
            check_phase11_schema(conn)
            check_clean_database(conn, audit_count=0)
            print(f"Fresh replay verified all {len(actual)} migration versions and both claim constraints.")
        elif marker != stack_id:
            parser.error("Disposable database marker does not match this stage.")
        elif args.stage == "before-claims":
            before_claims(conn, args.snapshot)
        elif args.stage == "after-claims":
            after_claims(conn, args.snapshot)
        elif args.stage in ("before-phase8", "after-phase8"):
            phase8_upgrade(conn, args.stage, args.snapshot)
        elif args.stage in ("before-phase9", "after-phase9"):
            phase9_upgrade(conn, args.stage, args.snapshot)
        elif args.stage in ("before-phase11", "after-phase11"):
            phase11_upgrade(conn, args.stage, args.snapshot)
        elif args.stage == "after-migrations":
            events = conn.execute(
                "SELECT count(*) FROM public.audit_logs "
                "WHERE action = 'role.demoted_legacy_support_agent'"
            ).fetchone()
            if events != (len(LEGACY_USERS),):
                raise SystemExit("M4 did not create the expected disposable audit history.")
            repo = Path(__file__).resolve().parents[3]
            conn.execute((repo / "supabase" / "seed.sql").read_text(encoding="utf-8"))
            conn.execute(
                sql.SQL("ALTER ROLE shoppilot_api PASSWORD {}").format(sql.Literal(api.password))
            )
            check_clean_database(conn)
        else:
            check_clean_database(conn)


if __name__ == "__main__":
    main()
