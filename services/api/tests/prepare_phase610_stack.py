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
PHASE18_LABELS = "shoppilot_ticket.admin_commerce_customer_labels(uuid,text,uuid[])"
PHASE18_TABLES = {
    "public": ("audit_logs", "conversations", "document_chunks", "documents", "escalations",
               "feedback", "messages", "order_items", "orders", "products", "profiles", "tickets",
               "ticket_messages", "tool_runs"),
    "shoppilot_checkpoint": ("checkpoint_blobs", "checkpoint_migrations", "checkpoint_writes",
                             "checkpoints", "threads"),
    "shoppilot_guardrail": ("concurrency_policy", "provider_budget", "provider_permits",
                           "queue_policy", "request_leases", "request_policy", "request_windows"),
    "shoppilot_ticket": ("escalation_decisions", "jobs", "knowledge_answers", "order_facts",
                         "refund_decisions", "return_policies", "synthetic_activation", "ticket_operations"),
}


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


def check_clean_database(conn, *, audit_count=len(LEGACY_USERS), expected_public_tables=14):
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
        if counts != (0, 0, 0, audit_count, 0, 0, 0, 0) or rls != (expected_public_tables, expected_public_tables):
            raise SystemExit("Disposable database has fixture residue or unexpected RLS state.")
        if conn.execute("select to_regnamespace('shoppilot_ticket')").fetchone()[0]:
            private_tables = [
                "jobs","knowledge_answers","order_facts","refund_decisions","return_policies","synthetic_activation",
                "ticket_operations",
            ]
            if conn.execute("select to_regclass('shoppilot_ticket.escalation_decisions')").fetchone()[0]:
                private_tables.insert(0, "escalation_decisions")
                assert conn.execute("select count(*) from shoppilot_ticket.escalation_decisions").fetchone() == (0,)
            assert conn.execute(
                """
                select array_agg(relname order by relname),bool_and(relrowsecurity)
                from pg_class where relnamespace='shoppilot_ticket'::regnamespace and relkind='r'
                """
            ).fetchone() == (private_tables, True)
            for role in ("anon","authenticated","service_role"):
                assert not conn.execute(
                    "select has_schema_privilege(%s,'shoppilot_ticket','USAGE')", (role,),
                ).fetchone()[0]
            assert conn.execute(
                """
                select count(*) from shoppilot_ticket.jobs
                """
            ).fetchone() == (0,)
            print(f"Ticket private tables: {len(private_tables)}/{len(private_tables)} RLS; no client schema access or job residue.")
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


def check_phase13_schema(conn, *, decisions=False, handoff=False):
    labels = {row[0] for row in conn.execute(
        "SELECT unnest(enum_range(null::public.escalation_status))::text"
    )}
    expected = {"pending", "approved", "rejected", "superseded", "resolved"}
    assert labels == (expected | {"acknowledged"} if decisions else expected)
    definition = conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'escalations_admin_queue'"
    ).fetchone()[0]
    assert definition.endswith("WHERE (ticket_id IS NOT NULL)")
    assert "created_at DESC" in definition
    routines = {
        "admin_escalation_queue": ["postgres", "shoppilot_api"],
        "escalation_review_facts": ["postgres", "shoppilot_api"],
    }
    if decisions:
        routines.update({
            "admin_escalation_decision": ["postgres", "shoppilot_api"],
            "decide_escalation": ["postgres", "shoppilot_api"],
            "supersede_stale_escalation": ["postgres"],
        })
        assert conn.execute(
            "select relrowsecurity from pg_class where oid='shoppilot_ticket.escalation_decisions'::regclass"
        ).fetchone() == (True,)
        assert not conn.execute(
            "select has_table_privilege('shoppilot_api','shoppilot_ticket.escalation_decisions',"
            "'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')"
        ).fetchone()[0]
    if handoff:
        routines.update({
            "admin_ticket_handoff_state": ["postgres", "shoppilot_api"],
            "admin_takeover": ["postgres", "shoppilot_api"],
            "admin_ticket_message": ["postgres", "shoppilot_api"],
            "admin_return_to_ai": ["postgres", "shoppilot_api"],
            "admin_ticket_operation": ["postgres", "shoppilot_api"],
            "ticket_resolution_block": ["postgres", "shoppilot_api"],
            "ticket_state_marker": ["postgres"],
            "handoff_request_digest": ["postgres"],
            "normalize_message_body": ["postgres"],
            "latest_customer_input": ["postgres"],
            "inherit_work_scope": ["postgres"],
            "reject_job_scope_change": ["postgres"],
            "load_context": ["postgres", "shoppilot_ticket_worker"],
            "read_return_facts": ["postgres", "shoppilot_ticket_worker"],
            "complete": ["postgres", "shoppilot_ticket_worker"],
            "submit_reply": ["postgres", "shoppilot_api"],
        })
        assert conn.execute(
            "select relrowsecurity from pg_class where oid='shoppilot_ticket.ticket_operations'::regclass"
        ).fetchone() == (True,)
        assert not conn.execute(
            "select has_table_privilege('shoppilot_api','shoppilot_ticket.ticket_operations',"
            "'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')"
        ).fetchone()[0]
        assert conn.execute(
            "select count(*) from shoppilot_ticket.ticket_operations"
        ).fetchone() == (0,)
        assert conn.execute(
            "select column_default, is_nullable from information_schema.columns "
            "where table_schema='shoppilot_ticket' and table_name='jobs' and column_name='work_scope'"
        ).fetchone() == ("'standard'::text", "NO")
        for trigger in ("jobs_inherit_work_scope", "jobs_work_scope_immutable"):
            assert conn.execute(
                "select tgenabled from pg_trigger where tgrelid='shoppilot_ticket.jobs'::regclass "
                "and tgname=%s", (trigger,),
            ).fetchone() == ("O",)
        assert conn.execute(
            "select tgenabled from pg_trigger where tgrelid='public.tickets'::regclass "
            "and tgname='tickets_enforce_human_clarification'"
        ).fetchone() == ("O",)
        assert conn.execute(
            "select pg_get_constraintdef(oid) from pg_constraint "
            "where conrelid='shoppilot_ticket.jobs'::regclass and conname='jobs_predecessor_shape'"
        ).fetchone()[0].find("return_to_ai") > 0
    rows = conn.execute(
        """
        SELECT p.proname, p.prosecdef, p.proconfig, pg_get_userbyid(p.proowner),
               ARRAY(SELECT coalesce(r.rolname, 'PUBLIC')::text
                     FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                     LEFT JOIN pg_roles r ON r.oid = a.grantee
                     WHERE a.privilege_type = 'EXECUTE' ORDER BY r.rolname)
        FROM pg_proc p WHERE p.pronamespace = 'shoppilot_ticket'::regnamespace
          AND p.proname=ANY(%s)
        ORDER BY p.proname
        """, (list(routines),),
    ).fetchall()
    expected = [
        (name, name not in {"normalize_message_body", "reject_job_scope_change", "handoff_request_digest"},
         ['search_path=""'], "postgres", routines[name])
        for name in sorted(routines)
    ]
    assert rows == expected, (
        "unexpected: ", [row for row in rows if row not in expected],
        "missing: ", [row for row in expected if row not in rows],
    )
    assert not conn.execute(
        "SELECT has_table_privilege('shoppilot_api', 'public.escalations', 'SELECT')"
    ).fetchone()[0]


def phase13_upgrade(conn, stage, path):
    before = stage == "before-phase13"
    customer = LEGACY_USERS[0][0]
    if before:
        conn.execute("CREATE TYPE pg_temp.escalation_enum_probe AS ENUM ('pending')")
        with conn.transaction():
            conn.execute("ALTER TYPE pg_temp.escalation_enum_probe ADD VALUE 'acknowledged'")
            try:
                with conn.transaction():
                    conn.execute("SELECT 'acknowledged'::pg_temp.escalation_enum_probe")
            except errors.UnsafeNewEnumValueUsage:
                pass
            else:
                raise AssertionError("Expected PostgreSQL to reject same-transaction enum use")
        assert conn.execute("SELECT 'acknowledged'::pg_temp.escalation_enum_probe").fetchone() == (
            "acknowledged",
        )
        print("PostgreSQL rejects same-transaction enum use and accepts it after commit.")
    with conn.transaction():
        if before:
            order = conn.execute(
                "INSERT INTO public.orders(customer_id, status, total) "
                "VALUES (%s, 'delivered', 100.00) RETURNING id", (customer,),
            ).fetchone()[0]
            ticket = conn.execute(
                "INSERT INTO public.tickets(customer_id, order_id, subject, status) "
                "VALUES (%s, %s, 'Phase 13 upgrade', 'escalated') RETURNING id",
                (customer, order),
            ).fetchone()[0]
            job = conn.execute(
                "INSERT INTO shoppilot_ticket.jobs(ticket_id, generation, source, "
                "status, outcome, outcome_digest, completed_at) VALUES "
                "(%s, 1, 'created', 'succeeded', 'escalated', %s, clock_timestamp()) "
                "RETURNING id", (ticket, b"\x03" * 32),
            ).fetchone()[0]
            escalation = conn.execute(
                "INSERT INTO public.escalations(ticket_id, ticket_job_id, type, "
                "proposed_action) VALUES (%s, %s, 'verify_facts', "
                "'{\"reason\":\"unsupported_or_incomplete\","
                "\"required_decision\":\"verify_facts\"}'::jsonb) RETURNING id",
                (ticket, job),
            ).fetchone()[0]
        rows = conn.execute(
            "SELECT to_jsonb(e)::text, to_jsonb(j)::text FROM public.escalations e "
            "JOIN shoppilot_ticket.jobs j ON j.id = e.ticket_job_id "
            "WHERE e.ticket_id = (SELECT id FROM public.tickets "
            "WHERE subject = 'Phase 13 upgrade')"
        ).fetchall()
        version_count = conn.execute(
            "SELECT count(*) FROM supabase_migrations.schema_migrations"
        ).fetchone()[0]
        assert version_count == (23 if before else 24)
        if before:
            path.write_text(
                json.dumps({"rows": rows, "escalation": str(escalation)}),
                encoding="utf-8",
            )
            return
        old = json.loads(path.read_text(encoding="utf-8"))
        assert [list(row) for row in rows] == old["rows"] and len(rows) == 1
        facts = conn.execute(
            "SELECT shoppilot_ticket.escalation_review_facts(%s)", (old["escalation"],)
        ).fetchone()[0]
        assert facts["escalation_id"] == old["escalation"]
        assert facts["scope"] == "ticket" and facts["proposal_is_object"]
        check_phase13_schema(conn)
        ticket = conn.execute(
            "SELECT id, order_id FROM public.tickets WHERE subject = 'Phase 13 upgrade'"
        ).fetchone()
        conn.execute("DELETE FROM public.escalations WHERE ticket_id = %s", (ticket[0],))
        conn.execute("DELETE FROM shoppilot_ticket.jobs WHERE ticket_id = %s", (ticket[0],))
        conn.execute("DELETE FROM public.tickets WHERE id = %s", (ticket[0],))
        conn.execute("DELETE FROM public.orders WHERE id = %s", (ticket[1],))
    print("Populated Phase 12 upgrade preserved the escalation and exposed it through the projection.")


def phase13_decisions_upgrade(conn, stage, path, *, retain_reservation=False):
    before = stage == "before-phase13-decisions"
    with conn.transaction():
        if before:
            customer = LEGACY_USERS[0][0]
            order = conn.execute(
                "insert into public.orders(customer_id,status,total) values (%s,'delivered',100) returning id",
                (customer,),
            ).fetchone()[0]
            ticket = conn.execute(
                "insert into public.tickets(customer_id,order_id,subject,status) "
                "values (%s,%s,'Phase 13 decision upgrade','escalated') returning id", (customer, order),
            ).fetchone()[0]
            job = conn.execute(
                "insert into shoppilot_ticket.jobs(ticket_id,generation,source,status,outcome,outcome_digest,completed_at) "
                "values (%s,1,'created','succeeded','escalated',%s,clock_timestamp()) returning id",
                (ticket, b"\x09" * 32),
            ).fetchone()[0]
            message = conn.execute(
                "insert into public.ticket_messages(ticket_id,ai_job_id,sender_type,content) "
                "values (%s,%s,'ai','Upgrade fixture') returning id", (ticket, job),
            ).fetchone()[0]
            policy = conn.execute(
                "insert into shoppilot_ticket.return_policies(origin,version,currency,effective_from,effective_until,"
                "timezone_name,window_days,eligible_status,scope,exclude_final_sale,require_condition,require_packaging,"
                "include_tax,include_shipping,auto_approval_limit,approval_ref,approval_digest) values "
                "('synthetic',1,'USD',now()-interval '2 days',now()+interval '2 days','UTC',30,'delivered','whole_order',"
                "true,false,false,false,false,100,'upgrade fixture',%s) returning id", (b"\x01" * 32,),
            ).fetchone()[0]
            conn.execute(
                "insert into shoppilot_ticket.order_facts(order_id,revision,origin,source_ref,policy_id,purchased_at) "
                "values (%s,1,'synthetic','upgrade',%s,now())", (order, policy),
            )
            conn.execute(
                "insert into shoppilot_ticket.refund_decisions(ticket_id,job_id,order_id,facts_revision,policy_id,"
                "confirmation_message_id,calculated_amount,disposition,reason,reserved_amount) "
                "values (%s,%s,%s,1,%s,%s,100,'internally_approved','within_limit',100)",
                (ticket, job, order, policy, message),
            )
            conn.execute(
                "insert into public.escalations(ticket_id,ticket_job_id,type,proposed_action) "
                "values (%s,%s,'fulfillment_review','{\"required_decision\":\"fulfillment_review\"}')", (ticket, job),
            )
            old_job = conn.execute(
                "insert into shoppilot_ticket.jobs(ticket_id,generation,source,status,outcome,outcome_digest,completed_at) "
                "values (%s,2,'created','succeeded','escalated',%s,clock_timestamp()) returning id",
                (ticket, b"\x0c" * 32),
            ).fetchone()[0]
            conn.execute(
                "insert into public.escalations(ticket_id,ticket_job_id,type,status) "
                "values (%s,%s,'verify_facts','approved')", (ticket, old_job),
            )
            conversation = conn.execute(
                "insert into public.conversations(user_id,title) values (%s,'Phase 13 legacy decision') returning id",
                (customer,),
            ).fetchone()[0]
            conn.execute(
                "insert into public.escalations(conversation_id,type,status) values (%s,'legacy','resolved')",
                (conversation,),
            )
        row = conn.execute(
            "select e.id,t.id,j.id,d.id,d.order_id,d.policy_id,d.confirmation_message_id,"
            "to_jsonb(e)::text,to_jsonb(t)::text,to_jsonb(j)::text,to_jsonb(d)::text "
            "from public.tickets t join public.escalations e on e.ticket_id=t.id "
            "join shoppilot_ticket.jobs j on j.id=e.ticket_job_id "
            "join shoppilot_ticket.refund_decisions d on d.id=e.refund_decision_id "
            "where t.subject='Phase 13 decision upgrade'"
        ).fetchone()
        assert row is not None
        assert conn.execute("select count(*) from supabase_migrations.schema_migrations").fetchone() == (
            24 if before else 25,
        )
        old_rows = conn.execute(
            "select e.id,to_jsonb(e)::text,e.ticket_job_id,e.conversation_id from public.escalations e "
            "left join public.conversations c on c.id=e.conversation_id "
            "where (e.ticket_id=%s and e.type='verify_facts') or c.title='Phase 13 legacy decision' "
            "order by e.status",
            (row[1],),
        ).fetchall()
        assert len(old_rows) == 2
        snapshot = [[str(value) for value in row], [[str(value) for value in old] for old in old_rows]]
        if before:
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            return
        assert snapshot == json.loads(path.read_text(encoding="utf-8"))
        check_phase13_schema(conn, decisions=True)
        assert escalation_shape_failures(conn) == [("approved", 1)]
        escalation, ticket, job, decision, order, policy, message = row[:7]
        facts = conn.execute("select shoppilot_ticket.escalation_review_facts(%s)", (escalation,)).fetchone()[0]
        assert re.fullmatch(r"[0-9a-f]{64}", facts["fingerprint"])
        assert facts["decision_disposition"] == "internally_approved"
        assert conn.execute("select count(*) from shoppilot_ticket.escalation_decisions").fetchone() == (0,)
        conn.execute("delete from public.escalations where id=%s", (escalation,))
        for old_id, _, old_job, conversation in old_rows:
            conn.execute("delete from public.escalations where id=%s", (old_id,))
            if old_job:
                conn.execute("delete from shoppilot_ticket.jobs where id=%s", (old_job,))
            if conversation:
                conn.execute("delete from public.conversations where id=%s", (conversation,))
        if retain_reservation:
            print("Verified the 24-to-25 upgrade; retained the synthetic historical reservation for the rehearsal.")
            return
        conn.execute("delete from shoppilot_ticket.refund_decisions where id=%s", (decision,))
        conn.execute("delete from public.ticket_messages where id=%s", (message,))
        conn.execute("delete from shoppilot_ticket.jobs where id=%s", (job,))
        conn.execute("delete from public.tickets where id=%s", (ticket,))
        for table, trigger, field, value in (
            ("order_facts", "order_facts_immutable", "order_id", order),
            ("return_policies", "return_policies_immutable", "id", policy),
        ):
            relation = sql.Identifier("shoppilot_ticket", table)
            conn.execute(sql.SQL("alter table {} disable trigger {}").format(relation, sql.Identifier(trigger)))
            conn.execute(sql.SQL("delete from {} where {}=%s").format(relation, sql.Identifier(field)), (value,))
            conn.execute(sql.SQL("alter table {} enable trigger {}").format(relation, sql.Identifier(trigger)))
        conn.execute("delete from public.orders where id=%s", (order,))
    print("Populated 24-to-25 upgrade preserved escalation, ticket, job, reservation, legacy resolution "
          "and one synthetic historical ticket-linked approval without a resolution timestamp.")


def phase13_handoff_upgrade(conn, stage, path):
    before = stage == "before-phase13-handoff"
    with conn.transaction():
        if before:
            customer = LEGACY_USERS[0][0]
            order = conn.execute(
                "insert into public.orders(customer_id,status,total) values (%s,'delivered',100) returning id",
                (customer,),
            ).fetchone()[0]
            ticket = conn.execute(
                "insert into public.tickets(customer_id,order_id,subject,status) "
                "values (%s,%s,'Phase 13 handoff upgrade','resolved') returning id", (customer, order),
            ).fetchone()[0]
            job = conn.execute(
                "insert into shoppilot_ticket.jobs(ticket_id,generation,source,status,outcome,outcome_digest,completed_at) "
                "values (%s,1,'created','succeeded','resolved',%s,clock_timestamp()) returning id",
                (ticket, b"\x0b" * 32),
            ).fetchone()[0]
            message = conn.execute(
                "insert into public.ticket_messages(ticket_id,ai_job_id,sender_type,content) "
                "values (%s,%s,'ai','Legacy phase twelve answer') returning id", (ticket, job),
            ).fetchone()[0]
        row = conn.execute(
            "select t.id,t.status,t.assigned_to_type,t.order_id,j.id,j.generation,j.source,j.status,"
            "j.outcome,j.completed_at::text,m.id,m.content "
            "from public.tickets t join shoppilot_ticket.jobs j on j.ticket_id=t.id "
            "join public.ticket_messages m on m.ai_job_id=j.id "
            "where t.subject='Phase 13 handoff upgrade'"
        ).fetchone()
        assert row is not None
        version_count = conn.execute(
            "select count(*) from supabase_migrations.schema_migrations"
        ).fetchone()[0]
        assert version_count == (25 if before else 26)
        snapshot = [str(value) for value in row]
        if before:
            path.write_text(json.dumps(snapshot), encoding="utf-8")
            return
        assert snapshot == json.loads(path.read_text(encoding="utf-8"))
        check_phase13_schema(conn, decisions=True, handoff=True)
        assert conn.execute(
            "select work_scope, return_input_id from shoppilot_ticket.jobs where id=%s", (row[4],)
        ).fetchone() == ("standard", None)
        conn.execute("delete from public.ticket_messages where id=%s", (row[10],))
        conn.execute("delete from shoppilot_ticket.jobs where id=%s", (row[4],))
        conn.execute("delete from public.tickets where id=%s", (row[0],))
        conn.execute("delete from public.orders where id=%s", (row[3],))
    print("Populated 25-to-26 upgrade preserved the legacy job and backfilled standard scope.")


def escalation_shape_failures(conn):
    validated, predicate = conn.execute(
        "select convalidated, pg_get_expr(conbin,conrelid) from pg_constraint "
        "where conrelid='public.escalations'::regclass and conname='escalations_decision_shape'"
    ).fetchone()
    assert not validated
    return conn.execute(sql.SQL(
        "select status::text, count(*) from public.escalations where ({}) is false group by status order by status"
    ).format(sql.SQL(predicate))).fetchall()


def check_final_phase13(conn, *, fresh_replay=False):
    migrations = Path(__file__).resolve().parents[3] / "supabase" / "migrations"
    expected = {
        version for path in migrations.glob("*.sql")
        if (version := path.name.split("_")[0]) <= "20261201180000"
    }
    assert len(expected) == 27
    actual = {row[0] for row in conn.execute("select version from supabase_migrations.schema_migrations")}
    if fresh_replay:
        # The fresh caller also verifies the complete migration inventory.
        actual = {version for version in actual if version <= "20261201180000"}
    assert actual == expected
    assert escalation_shape_failures(conn) == []
    assert conn.execute(
        "select p.prosecdef,p.proconfig,pg_get_userbyid(p.proowner),array("
        " select coalesce(r.rolname,'PUBLIC') from aclexplode(p.proacl) a "
        " left join pg_roles r on r.oid=a.grantee where a.privilege_type='EXECUTE' order by r.rolname"
        ") from pg_proc p where p.oid='shoppilot_ticket.processing_status(uuid,uuid)'::regprocedure"
    ).fetchone() == (True, ['search_path=""'], "postgres", ["postgres", "shoppilot_api"])
    print("Phase 13 final schema: 27 versions; processing signature, owner, search path and EXECUTE ACL "
          "preserved; escalation shape NOT VALID, no remaining violations in this disposable inventory.")


def phase16_snapshot(conn):
    inventory = {
        "public": ("profiles", "orders", "tickets", "ticket_messages", "escalations",
                   "documents", "document_chunks", "conversations", "audit_logs"),
        "shoppilot_ticket": ("jobs", "ticket_operations", "escalation_decisions",
                             "refund_decisions", "order_facts", "return_policies"),
        "shoppilot_guardrail": ("provider_budget", "provider_permits"),
        "shoppilot_checkpoint": ("threads", "checkpoints", "checkpoint_blobs", "checkpoint_writes"),
    }
    state = {
        f"{schema}.{table}": [
            row[0] for row in conn.execute(
                sql.SQL("select to_jsonb(t)::text from {} t order by 1").format(sql.Identifier(schema, table))
            )
        ]
        for schema, tables in inventory.items() for table in tables
    }
    state["relation ACL and RLS"] = conn.execute(
        "select coalesce(jsonb_agg(to_jsonb(q) order by nspname,relname), '[]') from ("
        "  select nspname, relname, relacl::text, relrowsecurity, relforcerowsecurity from pg_class c"
        "  join pg_namespace n on n.oid=c.relnamespace where nspname in"
        "  ('public','shoppilot_ticket','shoppilot_guardrail','shoppilot_checkpoint') and relkind in ('r','p')) q"
    ).fetchone()[0]
    state["column and schema ACLs"] = conn.execute(
        "select jsonb_agg(to_jsonb(q) order by nspname, object_name, column_name) from ("
        "  select nspname, relname::text as object_name, attname::text as column_name, attacl::text as acl"
        "  from pg_attribute a join pg_class c on c.oid=a.attrelid join pg_namespace n on n.oid=c.relnamespace"
        "  where attacl is not null"
        "  union all select nspname, '', '', nspacl::text from pg_namespace"
        ") q where nspname in ('public','shoppilot_ticket','shoppilot_guardrail','shoppilot_checkpoint')"
    ).fetchone()[0]
    state["prior routine ACLs"] = conn.execute(
        "select jsonb_agg(to_jsonb(q) order by signature) from ("
        "  select p.oid::regprocedure::text as signature, proacl::text from pg_proc p"
        "  join pg_namespace n on n.oid=p.pronamespace where nspname in"
        "  ('shoppilot_ticket','shoppilot_guardrail','shoppilot_checkpoint')"
        "  and proname not in ('admin_overview','admin_document_list','admin_ai_operations','account_is_active')) q"
    ).fetchone()[0]
    return state


def phase16_upgrade(conn, stage, path):
    versions = conn.execute("select count(*) from supabase_migrations.schema_migrations").fetchone()[0]
    actor = "4447a78a-8b83-4982-8e1e-18f894115645"
    customer = "a8add1a9-697d-405d-9870-1b7dd5ea4e3b"
    if stage == "before-phase16":
        assert versions == 28
        ticket = conn.execute(
            "insert into public.tickets(customer_id,subject) values (%s,'Overview legacy fixture') returning id",
            (customer,),
        ).fetchone()[0]
        conn.execute(
            "insert into shoppilot_ticket.jobs(ticket_id,generation,source,status,completed_at,failure_code) "
            "values (%s,1,'historical','failed',now(),'internal_error')", (ticket,),
        )
        document = conn.execute(
            "insert into public.documents(title,storage_path,status,visibility) "
            "values ('Workspace legacy fixture',%s,'ready','internal') returning id",
            (f"workspace-legacy-{ticket}.pdf",),
        ).fetchone()[0]
        conn.execute("insert into public.document_chunks(document_id,content,chunk_index) values (%s,'Upgrade evidence',0)", (document,))
        active = conn.execute(
            "insert into public.tickets(customer_id,subject) values (%s,'Upgrade active job') returning id", (customer,)
        ).fetchone()[0]
        conn.execute("insert into shoppilot_ticket.jobs(ticket_id,generation,source,status) values (%s,1,'created','queued')", (active,))
        handoff = conn.execute(
            "insert into public.tickets(customer_id,subject) values (%s,'Upgrade human receipt') returning id", (customer,)
        ).fetchone()[0]
        marker = conn.execute("select shoppilot_ticket.admin_ticket_handoff_state(%s,%s)", (actor, handoff)).fetchone()[0]
        result = conn.execute(
            "select shoppilot_ticket.admin_takeover(%s,%s,gen_random_uuid(),%s,null)",
            (actor, handoff, marker["expected_state"]),
        ).fetchone()[0]
        assert result["assignment"]["type"] == "admin"
        review = conn.execute(
            "insert into public.tickets(customer_id,subject,status) values (%s,'Upgrade review','escalated') returning id",
            (customer,),
        ).fetchone()[0]
        job = conn.execute(
            "insert into shoppilot_ticket.jobs(ticket_id,generation,source,status,outcome,outcome_digest,completed_at) "
            "values (%s,1,'created','succeeded','escalated',%s,now()) returning id", (review, b"\x02" * 32),
        ).fetchone()[0]
        conn.execute(
            "insert into public.escalations(ticket_id,ticket_job_id,type,proposed_action) "
            "values (%s,%s,'verify_facts','{\"required_decision\":\"verify_facts\",\"reason\":\"unsupported_or_incomplete\"}')",
            (review, job),
        )
        conn.execute(
            "insert into shoppilot_guardrail.provider_budget(quota_group,model,rpm,tpm,max_active) "
            "values ('generation','upgrade-synthetic',5,500,2)"
        )
        conn.execute(
            "insert into shoppilot_guardrail.provider_permits(quota_group,minute_start,reserved_tokens,expires_at) "
            "values ('generation',date_trunc('minute',now()),100,now()+interval '1 day')"
        )
        conversation = conn.execute(
            "insert into public.conversations(user_id,title) values (%s,'Upgrade checkpoint') returning id", (customer,),
        ).fetchone()[0]
        thread = conn.execute(
            "insert into shoppilot_checkpoint.threads(conversation_id) values (%s) returning thread_id", (conversation,),
        ).fetchone()[0]
        conn.execute(
            "insert into shoppilot_checkpoint.checkpoints(thread_id,checkpoint_id,checkpoint) "
            "values (%s,'phase15-representative','{\"v\":4,\"channel_values\":{}}')", (thread,),
        )
    else:
        assert versions == 29
    state = phase16_snapshot(conn)
    if stage == "before-phase16":
        for relation in ("public.escalations", "public.document_chunks", "shoppilot_ticket.ticket_operations",
                         "shoppilot_ticket.refund_decisions", "shoppilot_guardrail.provider_permits",
                         "shoppilot_checkpoint.checkpoints"):
            assert state[relation], relation
        path.write_text(json.dumps(state), encoding="utf-8")
    else:
        assert state == json.loads(path.read_text(encoding="utf-8"))
        overview = conn.execute("select shoppilot_ticket.admin_overview(%s)", (actor,)).fetchone()[0]
        assert overview["jobs"]["paused"] == 1
        print("Phase 16 populated 28-to-29 upgrade preserved ticket, job and document rows "
              "and projected the legacy pause.")


def phase16_workspaces_upgrade(conn, path):
    versions = conn.execute("select count(*) from supabase_migrations.schema_migrations").fetchone()[0]
    assert versions == 30
    assert phase16_snapshot(conn) == json.loads(path.read_text(encoding="utf-8"))
    actor = "4447a78a-8b83-4982-8e1e-18f894115645"
    overview = conn.execute("select shoppilot_ticket.admin_overview(%s)", (actor,)).fetchone()[0]
    assert overview["jobs"]["paused"] == 1
    document = conn.execute(
        "select id from public.documents where title='Workspace legacy fixture'"
    ).fetchone()[0]
    page = conn.execute(
        "select shoppilot_ticket.admin_document_list(%s,20,0,null,null,%s)", (actor, document)
    ).fetchone()[0]
    assert page["total"] == 1
    assert page["items"][0]["id"] == str(document)
    assert page["items"][0]["title"] == "Workspace legacy fixture"
    assert page["items"][0]["ingestion_claim"] is None
    operations = conn.execute(
        "select shoppilot_ticket.admin_ai_operations(%s)", (actor,)
    ).fetchone()[0]
    assert set(operations) == {"as_of", "queue", "budgets"}
    assert set(operations["queue"]) == {
        "active", "due_queued", "delayed_queued", "running_live", "running_expired",
        "paused", "global_limit", "available_slots", "diagnostics",
    }
    assert operations["queue"]["paused"] == 1
    for function in (
        "shoppilot_ticket.admin_document_list(uuid,integer,integer,"
        "public.document_status,public.document_visibility,uuid)",
        "shoppilot_ticket.admin_ai_operations(uuid)",
        "shoppilot_ticket.account_is_active(uuid)",
    ):
        assert conn.execute(
            "select prosecdef, provolatile, proconfig, pg_get_userbyid(proowner) "
            "from pg_proc where oid=%s::regprocedure", (function,),
        ).fetchone() == (True, "s", ['search_path=""'], "postgres")
        assert conn.execute(
            "select array_agg(rolname order by rolname) from pg_roles "
            "where not rolsuper and rolname <> 'postgres' "
            "and has_function_privilege(oid,%s,'EXECUTE')", (function,),
        ).fetchone() == (["shoppilot_api"],)
    print("Phase 16 populated 28-to-30 upgrade preserved representative records, ACLs and RLS; "
          "workspace projections and account-state probe have API-only runtime EXECUTE.")


def check_phase18_catalog(conn, *, version_count=31, include_cart=False):
    migrations = Path(__file__).resolve().parents[3] / "supabase" / "migrations"
    expected_tables = {
        schema: (
            names + ("cart_items", "order_cancellations", "payments", "pending_confirmations", "returns")
            if schema == "public" and include_cart
            else names
        )
        for schema, names in PHASE18_TABLES.items()
    }
    if include_cart:
        expected = sorted(path.name.split("_")[0] for path in migrations.glob("*.sql"))
        versions = conn.execute("select version from supabase_migrations.schema_migrations order by version").fetchall()
        assert len(expected) == 50 and versions == [(version,) for version in expected]
        expected_table_count = 39
    else:
        expected = sorted(path.name.split("_")[0] for path in migrations.glob("*.sql")
                          if path.name[:14] <= "20261206120000")
        versions = conn.execute("select version from supabase_migrations.schema_migrations order by version").fetchall()
        assert len(expected) == 31 and versions == [(version,) for version in expected[:version_count]]
        expected_table_count = 34
    tables = conn.execute(
        "select nspname,relname,relrowsecurity from pg_class join pg_namespace on pg_namespace.oid=relnamespace "
        "where nspname = any(%s) and relkind in ('r','p') order by 1,2", ([*expected_tables, "private"],),
    ).fetchall()
    assert tables == sorted((schema, table, True) for schema, names in expected_tables.items() for table in names)
    assert len(tables) == expected_table_count
    routines = conn.execute(
        """
        select p.oid = to_regprocedure(%s), p.prosecdef,p.provolatile,p.proconfig,pg_get_userbyid(p.proowner),
               array(select format('%%s:%%s:%%s:%%s', a.grantor::regrole, a.grantee::regrole,
                                   a.privilege_type, a.is_grantable)
                     from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a order by 1),
               array(select rolname from pg_roles
                     where not rolsuper and rolname <> 'postgres' and has_function_privilege(oid,p.oid,'EXECUTE')
                     order by rolname)
        from pg_proc p where p.pronamespace = 'shoppilot_ticket'::regnamespace
          and p.proname = 'admin_commerce_customer_labels'
        """, (PHASE18_LABELS,),
    ).fetchall()
    assert routines == ([] if version_count == 30 else [
        (True, True, "s", ['search_path=""'], "postgres",
         ["postgres:postgres:EXECUTE:f", "postgres:shoppilot_api:EXECUTE:f"], ["shoppilot_api"]),
    ]), routines
    assert not conn.execute(
        "select has_column_privilege('shoppilot_api','public.profiles','full_name','SELECT')"
    ).fetchone()[0]


def phase18_catalog_snapshot(conn, *, exclude_labels=False):
    schemas = [*PHASE18_TABLES, "private"]
    return {
        name: [row[0] for row in conn.execute(query, params)]
        for name, query, params in (
            ("relations", "select to_jsonb(q)::text from (select nspname,relname,relkind,relowner,relacl,"
             "relrowsecurity,relforcerowsecurity from pg_class c join pg_namespace n on n.oid=c.relnamespace "
             "where nspname=any(%s)) q order by 1", (schemas,)),
            ("columns", "select to_jsonb(q)::text from (select nspname,relname,attname,attacl "
             "from pg_attribute a join pg_class c on a.attrelid=c.oid "
             "join pg_namespace n on n.oid=c.relnamespace where nspname=any(%s) and attacl is not null) q order by 1",
             (schemas,)),
            ("schemas", "select to_jsonb(n)::text from pg_namespace n where nspname=any(%s) order by 1", (schemas,)),
            ("policies", "select to_jsonb(p)::text from pg_policies p where schemaname=any(%s) order by 1", (schemas,)),
            ("functions", "select to_jsonb(q)::text from (select p.oid::regprocedure::text as signature,proowner,proacl,"
             "pg_get_functiondef(p.oid) as definition from pg_proc p join pg_namespace n on n.oid=p.pronamespace "
             "where nspname=any(%s) and p.prokind in ('f','p','w') "
             "and (not %s or p.oid is distinct from to_regprocedure(%s))) q order by 1",
             (schemas, exclude_labels, PHASE18_LABELS)),
            ("defaults", "select to_jsonb(a)::text from pg_default_acl a order by 1", ()),
            ("roles", "select to_jsonb(r)::text from pg_roles r order by 1", ()),
            ("memberships", "select to_jsonb(m)::text from pg_auth_members m order by 1", ()),
        )
    }


def phase18_records(conn, *, rollback=False):
    def records(schema, table):
        rows = [row[0] for row in conn.execute(
            sql.SQL("select to_jsonb(t)::text from {} t order by 1").format(sql.Identifier(schema, table))
        )]
        if rollback and (schema, table) == ("public", "tool_runs"):
            # Replaying an idempotent create is recorded for observability; it changes no business record.
            rows = [row for row in rows if json.loads(row)["result"].get("outcome") != "replayed"]
        return rows

    return {
        f"{schema}.{table}": records(schema, table)
        for schema, names in (PHASE18_TABLES | {"storage": ("buckets", "objects")}).items() for table in names
        # Request admission legitimately charges replay/denial attempts without changing business records.
        if not (rollback and schema == "shoppilot_guardrail" and table == "request_windows")
    }


def phase18_upgrade(conn, stage, path):
    before = stage == "before-phase18"
    check_phase18_catalog(conn, version_count=30 if before else 31)
    actor = "4447a78a-8b83-4982-8e1e-18f894115645"
    with conn.transaction():
        if before:
            conversation = conn.execute(
                "select id from public.conversations where title='Upgrade checkpoint'"
            ).fetchone()[0]
            question = conn.execute(
                "insert into public.messages(conversation_id,role,content,client_message_id) "
                "values (%s,'user','Historical commerce question',gen_random_uuid()) returning id",
                (conversation,),
            ).fetchone()[0]
            conn.execute(
                "insert into public.messages(conversation_id,role,content,reply_to_message_id) "
                "values (%s,'assistant','Historical commerce answer',%s)", (conversation, question),
            )
            escalation, fingerprint = conn.execute(
                "select id,shoppilot_ticket.escalation_review_facts(id)->>'fingerprint' "
                "from public.escalations"
            ).fetchone()
            receipt = conn.execute(
                "select shoppilot_ticket.decide_escalation(%s,%s,'reject',%s,gen_random_uuid(),'Migration fixture')",
                (actor, escalation, fingerprint),
            ).fetchone()[0]
            assert receipt["outcome"] == "rejected"

        state = {"records": phase18_records(conn), "catalog": phase18_catalog_snapshot(conn, exclude_labels=True)}
        if before:
            for table in ("public.order_items", "public.messages", "public.audit_logs", "public.ticket_messages",
                          "shoppilot_ticket.jobs", "shoppilot_ticket.ticket_operations",
                          "shoppilot_ticket.escalation_decisions", "shoppilot_ticket.refund_decisions",
                          "shoppilot_checkpoint.checkpoints", "shoppilot_guardrail.provider_permits"):
                assert state["records"][table], table
            path.write_text(json.dumps(state), encoding="utf-8")
            return
        expected = json.loads(path.read_text(encoding="utf-8"))
        for section, snapshot in state.items():
            assert snapshot.keys() == expected[section].keys()
            assert not [key for key, value in snapshot.items() if value != expected[section][key]], section
        with connect(os.environ["TEST_DATABASE_URL"], connect_timeout=5) as api:
            for resource, table in (("order", "orders"), ("ticket", "tickets")):
                row = conn.execute(sql.SQL(
                    "select t.id,t.customer_id,p.full_name from {} t join public.profiles p on p.id=t.customer_id "
                    "where p.full_name is not null order by t.id limit 1"
                ).format(sql.Identifier("public", table))).fetchone()
                assert row is not None
                assert api.execute(
                    "select * from shoppilot_ticket.admin_commerce_customer_labels(%s,%s,%s)",
                    (actor, resource, [row[0]]),
                ).fetchall() == [row]
    print("Populated 30-to-31 migration preserved authoritative rows and catalog boundaries; "
          "exactly 34 application tables enforce RLS and only the approved label function was added.")


def _phase23_snapshot(conn, *, include_lifecycle: bool = False):
    order_cols = (
        "id::text, customer_id::text, status::text, total::text, currency, created_at::text"
        + (", expires_at::text, stock_restored_at::text" if include_lifecycle else "")
    )
    return {
        "orders": conn.execute(
            f"select {order_cols} from public.orders order by id"
        ).fetchall(),
        "products": conn.execute(
            "select id::text, sku, price::text, stock, currency from public.products order by id"
        ).fetchall(),
        "tickets": conn.execute(
            "select id::text, customer_id::text, order_id::text, status::text, subject "
            "from public.tickets order by id"
        ).fetchall(),
        "refund_decisions": conn.execute(
            "select id::text, ticket_id::text, job_id::text, order_id::text, currency, "
            "calculated_amount::text, disposition, reason, reserved_amount::text, settlement "
            "from shoppilot_ticket.refund_decisions order by id"
        ).fetchall(),
        "return_policies": conn.execute(
            "select id::text, origin, version, currency, auto_approval_limit::text "
            "from shoppilot_ticket.return_policies order by id"
        ).fetchall(),
        "conversations": conn.execute(
            "select id::text, user_id::text, title from public.conversations order by id"
        ).fetchall(),
    }


def phase23_upgrade(conn, stage, path):
    customer = LEGACY_USERS[0][0]
    if stage == "before-phase23":
        with conn.transaction():
            conn.execute(
                "insert into public.orders (customer_id, status, total, currency) values "
                "(%s, 'pending', 29.99, 'USD'), "
                "(%s, 'pending', 199.90, 'INR'), "
                "(%s, 'delivered', 790.00, 'INR')",
                (customer, customer, customer),
            )
            # Expired pending INR order with verified reservation provenance (stock deducted + order.created audit)
            tshirt_id, tshirt_price = conn.execute(
                "update public.products set stock = stock - 2 where sku = 'TSHIRT-001' returning id, price"
            ).fetchone()
            verified_expired_id = conn.execute(
                "insert into public.orders (customer_id, status, total, currency, created_at) "
                "values (%s, 'pending', %s, 'INR', pg_catalog.now() - interval '2 hours') returning id",
                (customer, tshirt_price * 2),
            ).fetchone()[0]
            conn.execute(
                "insert into public.order_items (order_id, product_id, quantity, price) values (%s, %s, 2, %s)",
                (verified_expired_id, tshirt_id, tshirt_price),
            )
            conn.execute(
                "insert into public.audit_logs (actor_id, actor_type, action, resource, metadata) "
                "values (%s, 'customer', 'order.created', 'public.orders', %s::jsonb)",
                (
                    customer,
                    json.dumps(
                        {
                            "order_id": str(verified_expired_id),
                            "status": "pending",
                            "mode": "cart",
                            "item_count": 1,
                        }
                    ),
                ),
            )
            # Expired legacy pending USD order without reservation provenance (stock not deducted)
            legacy_expired_id = conn.execute(
                "insert into public.orders (customer_id, status, total, currency, created_at) "
                "values (%s, 'pending', 49.99, 'USD', pg_catalog.now() - interval '3 hours') returning id",
                (customer,),
            ).fetchone()[0]
            inr_delivered = conn.execute(
                "select id from public.orders where customer_id = %s and currency = 'INR' and status = 'delivered' limit 1",
                (customer,),
            ).fetchone()[0]
            conn.execute(
                "insert into public.tickets (customer_id, order_id, subject) "
                "values (%s, %s, 'Phase 23 populated-upgrade INR ticket')",
                (customer, inr_delivered),
            )
        snap = _phase23_snapshot(conn)
        assert len(snap["orders"]) >= 6 and len(snap["products"]) >= 20
        assert len(snap["tickets"]) >= 2 and len(snap["refund_decisions"]) >= 1
        assert len(snap["return_policies"]) >= 1 and len(snap["conversations"]) >= 1
        payload = {
            **{k: [list(r) for r in v] for k, v in snap.items()},
            "verified_expired_order_id": str(verified_expired_id),
            "legacy_expired_order_id": str(legacy_expired_id),
            "verified_product_id": str(tshirt_id),
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        print(
            "Before Phase 23 upgrade snapshot: "
            f"orders={len(snap['orders'])}, products={len(snap['products'])}, "
            f"tickets={len(snap['tickets'])}, refund_decisions={len(snap['refund_decisions'])}, "
            f"return_policies={len(snap['return_policies'])}, conversations={len(snap['conversations'])}."
        )
        return

    before = json.loads(path.read_text(encoding="utf-8"))
    verified_expired_id = before["verified_expired_order_id"]
    legacy_expired_id = before["legacy_expired_order_id"]
    verified_product_id = before["verified_product_id"]
    after = {k: [list(r) for r in v] for k, v in _phase23_snapshot(conn).items()}
    after_lifecycle = {k: [list(r) for r in v] for k, v in _phase23_snapshot(conn, include_lifecycle=True).items()}

    # Non-reconciled orders must match before-snapshot 1:1; reconciled expired orders transition pending -> cancelled
    reconciled_ids = {verified_expired_id, legacy_expired_id}
    before_orders = {r[0]: r for r in before["orders"]}
    after_orders = {r[0]: r for r in after["orders"]}
    assert set(before_orders) == set(after_orders)
    for oid, b_row in before_orders.items():
        a_row = after_orders[oid]
        if oid in reconciled_ids:
            assert b_row[2] == "pending" and a_row[2] == "cancelled", (oid, b_row, a_row)
            assert (a_row[0], a_row[1], a_row[3], a_row[4], a_row[5]) == (
                b_row[0], b_row[1], b_row[3], b_row[4], b_row[5]
            ), (oid, b_row, a_row)
        else:
            assert a_row == b_row, f"Unexpected order modification for {oid}: before={b_row} after={a_row}"

    # Only verified_product_id stock changes (+2 restored); all other products unchanged
    before_products = {r[0]: r for r in before["products"]}
    after_products = {r[0]: r for r in after["products"]}
    assert set(before_products) == set(after_products)
    for pid, b_prod in before_products.items():
        a_prod = after_products[pid]
        if pid == verified_product_id:
            assert a_prod[3] == b_prod[3] + 2, (b_prod, a_prod)
            assert (a_prod[0], a_prod[1], a_prod[2], a_prod[4]) == (b_prod[0], b_prod[1], b_prod[2], b_prod[4])
        else:
            assert a_prod == b_prod, f"Unexpected product modification for {pid}: before={b_prod} after={a_prod}"

    for key in ("tickets", "refund_decisions", "return_policies", "conversations"):
        assert after[key] == before[key], f"Phase 23 upgrade altered {key}: before={before[key]} after={after[key]}"

    # Lifecycle invariants on orders
    for oid, _cid, ostatus, _total, _curr, created_at, expires_at, restored_at in after_lifecycle["orders"]:
        if oid in reconciled_ids:
            assert ostatus == "cancelled"
            assert expires_at is not None
            if oid == verified_expired_id:
                assert restored_at is not None
            else:
                assert restored_at is None
        elif ostatus == "pending":
            assert expires_at is not None and restored_at is None
        else:
            assert expires_at is None and restored_at is None

    reconciled_audits = conn.execute(
        "select metadata->>'order_id', actor_type::text, actor_id, (metadata->>'stock_restored')::boolean "
        "from public.audit_logs where action = 'order.expired_reconciled' order by created_at, id"
    ).fetchall()
    assert len(reconciled_audits) == 2, f"Expected 2 reconciled audit logs, got {reconciled_audits}"
    assert {(r[0], r[1], r[2], r[3]) for r in reconciled_audits} == {
        (verified_expired_id, "system", None, True),
        (legacy_expired_id, "system", None, False),
    }

    touched_refunds = conn.execute(
        "select count(*) from shoppilot_ticket.refund_decisions "
        "where settled_at is not null or settlement_ref is not null or settlement <> 'not_settled'"
    ).fetchone()[0]
    assert touched_refunds == 0, f"Expected 0 fabricated settlement events, got {touched_refunds}"
    check_phase18_catalog(conn, include_cart=True)
    print(
        "Populated 34-to-43 Phase 23/25 upgrade verified: "
        f"orders={len(after['orders'])} (2 expired pending reconciled to cancelled, 4 non-expired pending backfilled with 30m expiry, "
        f"all non-pending preserved), products={len(after['products'])} (+2 stock restored on verified order only), "
        f"tickets={len(after['tickets'])}, refund_decisions={len(after['refund_decisions'])}, "
        f"return_policies={len(after['return_policies'])}, conversations={len(after['conversations'])}; "
        "2 system audit events; 0 fabricated settlements; 39/39 application tables with RLS."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=(
        "before-m4", "before-claims", "after-claims", "after-migrations", "fresh-replay", "check",
        "before-phase8", "after-phase8",
        "before-phase9", "after-phase9",
        "before-phase11", "after-phase11",
        "before-phase13", "after-phase13", "before-phase13-decisions", "after-phase13-decisions",
        "before-phase13-handoff", "after-phase13-handoff", "check-final-phase13",
        "before-phase16", "after-phase16", "after-phase16-workspaces",
        "before-phase18", "after-phase18",
        "before-phase23", "after-phase23",
    ))
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--retain-reservation", action="store_true")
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
            check_phase13_schema(conn, decisions=True, handoff=True)
            check_final_phase13(conn, fresh_replay=True)
            check_clean_database(conn, audit_count=0, expected_public_tables=19)
            check_phase18_catalog(conn, include_cart=True)
            print("Fresh Phase 18+ catalog: exact 39 application tables with RLS; commerce function ACL verified.")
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
        elif args.stage in ("before-phase13", "after-phase13"):
            phase13_upgrade(conn, args.stage, args.snapshot)
        elif args.stage in ("before-phase13-decisions", "after-phase13-decisions"):
            phase13_decisions_upgrade(conn, args.stage, args.snapshot, retain_reservation=args.retain_reservation)
        elif args.stage in ("before-phase13-handoff", "after-phase13-handoff"):
            phase13_handoff_upgrade(conn, args.stage, args.snapshot)
        elif args.stage == "check-final-phase13":
            check_final_phase13(conn)
        elif args.stage in ("before-phase16", "after-phase16"):
            phase16_upgrade(conn, args.stage, args.snapshot)
        elif args.stage == "after-phase16-workspaces":
            phase16_workspaces_upgrade(conn, args.snapshot)
        elif args.stage in ("before-phase18", "after-phase18"):
            phase18_upgrade(conn, args.stage, args.snapshot)
        elif args.stage in ("before-phase23", "after-phase23"):
            phase23_upgrade(conn, args.stage, args.snapshot)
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
            check_clean_database(conn, expected_public_tables=19)
            check_phase18_catalog(conn, include_cart=True)
            print("Phase 18+ catalog: exact 39 application tables with RLS; commerce function ACL verified.")


if __name__ == "__main__":
    main()
