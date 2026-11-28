"""Phase 7.1 migration: chat persistence shape, integrity and privileges.

Runs against the disposable stack (the Phase 7 migration is never applied
to the development database). Every write is rolled back, so the module
leaves no chat residue.
"""

import uuid

import psycopg
import pytest

from tests.conftest import ADMIN_DATABASE_URL, API_DATABASE_URL


pytestmark = pytest.mark.isolated_rag_corpus

APP_ROLE = "shoppilot_api"

# Seeded customer from supabase/seed.sql.
CUSTOMER_ID = "a8add1a9-697d-405d-9870-1b7dd5ea4e3b"


def _admin():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)


def _api():
    return psycopg.connect(API_DATABASE_URL, connect_timeout=5)


def _conversation(conn) -> uuid.UUID:
    return conn.execute(
        "INSERT INTO public.conversations (user_id, title) "
        "VALUES (%s, 'phase 7 migration probe') RETURNING id",
        (CUSTOMER_ID,),
    ).fetchone()[0]


def _user_message(conn, conversation_id, client_id=None) -> uuid.UUID:
    return conn.execute(
        "INSERT INTO public.messages "
        "(conversation_id, role, content, client_message_id) "
        "VALUES (%s, 'user', 'probe', %s) RETURNING id",
        (conversation_id, client_id or uuid.uuid4()),
    ).fetchone()[0]


def _assistant_message(conn, conversation_id, reply_to) -> uuid.UUID:
    return conn.execute(
        "INSERT INTO public.messages "
        "(conversation_id, role, content, reply_to_message_id) "
        "VALUES (%s, 'assistant', 'answer', %s) RETURNING id",
        (conversation_id, reply_to),
    ).fetchone()[0]


def _expect(conn, exc_type, sql, params=()):
    with pytest.raises(exc_type) as exc:
        with conn.transaction():
            conn.execute(sql, params)
    return exc.value


def test_columns_checks_indexes_and_trigger_are_installed():
    with _admin() as conn:
        columns = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT column_name, is_nullable FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'messages' "
                "AND column_name IN ('client_message_id', 'reply_to_message_id')"
            ).fetchall()
        }
        assert columns == {
            "client_message_id": "YES",
            "reply_to_message_id": "YES",
        }

        checks = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT conname, convalidated FROM pg_constraint "
                "WHERE conrelid = 'public.messages'::regclass AND contype = 'c'"
            ).fetchall()
        }
        for name in (
            "messages_content_not_blank",
            "messages_client_message_id_role",
            "messages_reply_to_message_id_role",
            "messages_user_message_has_client_id",
            "messages_assistant_has_reply",
            "messages_reply_not_self",
        ):
            # NOT VALID keeps legacy rows insertable while still
            # enforcing every new row.
            assert checks[name] is False

        indexes = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = 'public' AND tablename = 'messages'"
            ).fetchall()
        }
        assert "client_message_id IS NOT NULL" in indexes[
            "messages_conversation_client_message_id_key"
        ]
        assert "reply_to_message_id IS NOT NULL" in indexes[
            "messages_reply_to_message_id_key"
        ]
        assert "(conversation_id, created_at, id)" in indexes[
            "idx_messages_conversation_id_created_at_id"
        ]

        foreign_key = conn.execute(
            "SELECT confdeltype FROM pg_constraint "
            "WHERE conname = 'messages_reply_same_conversation_fkey'"
        ).fetchone()
        assert foreign_key == ("c",)

        trigger = conn.execute(
            "SELECT tgname FROM pg_trigger "
            "WHERE tgrelid = 'public.messages'::regclass AND NOT tgisinternal"
        ).fetchall()
        assert ("messages_enforce_reply_target",) in trigger

        function = conn.execute(
            "SELECT prosecdef, proconfig FROM pg_proc "
            "WHERE proname = 'enforce_message_reply_target'"
        ).fetchone()
        assert function[0] is True
        assert 'search_path=""' in function[1]

        assert conn.execute(
            "SELECT has_function_privilege(%s, "
            "'private.enforce_message_reply_target()', 'EXECUTE')",
            (APP_ROLE,),
        ).fetchone()[0] is False


def test_new_rows_enforce_the_chat_shape():
    with _api() as conn:
        conversation_id = _conversation(conn)

        error = _expect(
            conn,
            psycopg.errors.CheckViolation,
            "INSERT INTO public.messages (conversation_id, role, content) "
            "VALUES (%s, 'user', 'no id')",
            (conversation_id,),
        )
        assert error.diag.constraint_name == "messages_user_message_has_client_id"

        error = _expect(
            conn,
            psycopg.errors.CheckViolation,
            "INSERT INTO public.messages (conversation_id, role, content) "
            "VALUES (%s, 'assistant', 'no reply')",
            (conversation_id,),
        )
        assert error.diag.constraint_name == "messages_assistant_has_reply"

        user_message_id = _user_message(conn, conversation_id)

        _assistant_message(conn, conversation_id, user_message_id)

        # The same reply target cannot be answered twice.
        error = _expect(
            conn,
            psycopg.errors.UniqueViolation,
            "INSERT INTO public.messages "
            "(conversation_id, role, content, reply_to_message_id) "
            "VALUES (%s, 'assistant', 'again', %s)",
            (conversation_id, user_message_id),
        )
        assert error.diag.constraint_name == "messages_reply_to_message_id_key"

        conn.rollback()


def test_reply_must_target_a_user_message_in_the_same_conversation():
    with _api() as conn:
        conversation_id = _conversation(conn)
        other_conversation = _conversation(conn)

        user_message_id = _user_message(conn, conversation_id)

        # Reply to an assistant row.
        assistant_id = _assistant_message(conn, conversation_id, user_message_id)

        error = _expect(
            conn,
            psycopg.errors.CheckViolation,
            "INSERT INTO public.messages "
            "(conversation_id, role, content, reply_to_message_id) "
            "VALUES (%s, 'assistant', 'bad target', %s)",
            (conversation_id, assistant_id),
        )
        assert error.diag.constraint_name == "messages_reply_target_is_user"

        # Reply across conversations.
        error = _expect(
            conn,
            psycopg.errors.CheckViolation,
            "INSERT INTO public.messages "
            "(conversation_id, role, content, reply_to_message_id) "
            "VALUES (%s, 'assistant', 'wrong conversation', %s)",
            (other_conversation, user_message_id),
        )
        assert error.diag.constraint_name == "messages_reply_target_is_user"

        conn.rollback()


def test_idempotency_keys_are_scoped_to_one_conversation():
    with _api() as conn:
        conversation_id = _conversation(conn)
        other_conversation = _conversation(conn)
        client_id = uuid.uuid4()

        _user_message(conn, conversation_id, client_id)

        error = _expect(
            conn,
            psycopg.errors.UniqueViolation,
            "INSERT INTO public.messages "
            "(conversation_id, role, content, client_message_id) "
            "VALUES (%s, 'user', 'different', %s)",
            (conversation_id, client_id),
        )
        assert (
            error.diag.constraint_name
            == "messages_conversation_client_message_id_key"
        )

        # The same key in another conversation is a different message.
        _user_message(conn, other_conversation, client_id)

        conn.rollback()


def test_deleting_a_user_message_cascades_its_reply():
    # Cascade is a schema guarantee; the application role has no DELETE,
    # so the probe runs as the owner.
    with _admin() as conn:
        conversation_id = _conversation(conn)
        user_message_id = _user_message(conn, conversation_id)
        assistant_id = _assistant_message(conn, conversation_id, user_message_id)

        conn.execute(
            "DELETE FROM public.messages WHERE id = %s", (user_message_id,)
        )

        assert conn.execute(
            "SELECT count(*) FROM public.messages WHERE id = %s",
            (assistant_id,),
        ).fetchone() == (0,)

        conn.rollback()


def test_referenced_user_message_cannot_change_role():
    with _admin() as conn:
        conversation_id = _conversation(conn)
        user_message_id = _user_message(conn, conversation_id)
        _assistant_message(conn, conversation_id, user_message_id)

        error = _expect(
            conn,
            psycopg.errors.CheckViolation,
            "UPDATE public.messages SET role = 'system', client_message_id = NULL "
            "WHERE id = %s",
            (user_message_id,),
        )
        assert error.diag.constraint_name == "messages_reply_target_is_user"
        conn.rollback()


def test_history_is_append_only_for_the_application_role():
    with _api() as conn:
        conversation_id = _conversation(conn)
        user_message_id = _user_message(conn, conversation_id)
        assistant_id = _assistant_message(conn, conversation_id, user_message_id)

        for statement in (
            "UPDATE public.messages SET content = 'rewritten' WHERE id = %s",
            "DELETE FROM public.messages WHERE id = %s",
        ):
            _expect(
                conn,
                psycopg.errors.InsufficientPrivilege,
                statement,
                (user_message_id,),
            )

        # Recency is the single mutable conversation column.
        conn.execute(
            "UPDATE public.conversations SET updated_at = now() WHERE id = %s",
            (conversation_id,),
        )
        _expect(
            conn,
            psycopg.errors.InsufficientPrivilege,
            "UPDATE public.conversations SET title = 'renamed' WHERE id = %s",
            (conversation_id,),
        )

        # Feedback may only change its rating.
        conn.execute(
            "INSERT INTO public.feedback (message_id, rating) VALUES (%s, 1)",
            (assistant_id,),
        )
        conn.execute(
            "UPDATE public.feedback SET rating = -1 WHERE message_id = %s",
            (assistant_id,),
        )
        _expect(
            conn,
            psycopg.errors.InsufficientPrivilege,
            "UPDATE public.feedback SET message_id = %s WHERE message_id = %s",
            (user_message_id, assistant_id),
        )
        _expect(
            conn,
            psycopg.errors.InsufficientPrivilege,
            "DELETE FROM public.feedback WHERE message_id = %s",
            (assistant_id,),
        )

        conn.rollback()
