"""Phase 6.9.10: seed safety, authentication and frontend compatibility.

The seed is replayed on a throwaway database. The development database
is never modified. A re-seed must never promote, demote, rename or reset
an existing account, ticket or assignment; a fresh seed must still
produce the documented roles.
"""

import re
import uuid
from pathlib import Path

import pytest

from tests.test_phase_6_9_5_migrations import (
    ADMIN_A,
    MIGRATIONS_DIR,
    SEED_PATH,
    _apply,
    _apply_seed,
    _assert_cluster_roles_exist,
    _bootstrap,
    _connect,
    _enum_labels,
    _migration_names,
    _scratch_database,
)

ALICE = "64a8fb47-6be3-4755-9157-f05a30b1c1d0"
BOB = "d7cc6c41-6dee-4ae0-a9a1-e1997c2ac6fe"
DEMOTED_AGENT = "7a23da22-763c-4d79-a03d-70d044c44f38"

TICKET_1 = "30000000-0000-0000-0000-000000000001"
TICKET_3 = "30000000-0000-0000-0000-000000000003"

WEB_ROOT = Path(__file__).resolve().parents[3] / "apps" / "web"
LEGACY_SURFACE = re.compile(
    r"\bsupport_agent\b|\bassigned_to\b|\bassigned_agent_id\b"
)
SKIPPED_DIRS = {"node_modules", ".next", "dist", "build", ".git"}


def _seed_section(conn, start_marker: str, end_marker: str) -> None:
    text = SEED_PATH.read_text(encoding="utf-8")
    start = text.index(start_marker)
    end = text.index(end_marker, start) + len(end_marker)
    conn.execute(text[start:end])


def _apply_seed_profiles(conn) -> None:
    _seed_section(conn, "DO $$", "$$;")


def _apply_seed_tickets(conn) -> None:
    _seed_section(
        conn,
        "INSERT INTO public.tickets (",
        "ON CONFLICT (id) DO NOTHING;",
    )


def _profiles(conn) -> dict[str, tuple[str, str]]:
    return {
        str(row[0]): (row[1], row[2])
        for row in conn.execute(
            "select id, role::text, full_name from public.profiles order by id"
        )
    }


def _tickets(conn) -> dict[str, tuple]:
    return {
        str(row[0]): row
        for row in conn.execute(
            "select id, subject, status::text, priority::text, "
            "assigned_to_type::text, assigned_admin_id "
            "from public.tickets order by id"
        )
    }


def test_fresh_seed_applies_the_documented_roles():
    _assert_cluster_roles_exist()

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())
        _apply_seed(conn)

        profiles = _profiles(conn)
        assert len(profiles) == 8
        assert profiles[ADMIN_A][0] == "admin"
        assert profiles[ALICE][0] == "admin"
        assert profiles[DEMOTED_AGENT][0] == "customer"
        assert sum(1 for role, _ in profiles.values() if role == "admin") == 2

        assert _enum_labels(conn, "user_role") == ["customer", "admin"]


def test_reseed_cannot_change_roles_names_tickets_or_assignments():
    _assert_cluster_roles_exist()

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())
        _apply_seed(conn)

        # Live changes a re-seed must preserve.
        conn.execute(
            "update public.profiles set role = 'admin' where id = %s", (BOB,)
        )
        conn.execute(
            "update public.profiles set role = 'customer', "
            "full_name = 'Renamed Alice' where id = %s",
            (ALICE,),
        )
        conn.execute(
            "update public.tickets set assigned_to_type = 'admin', "
            "assigned_admin_id = %s, status = 'in_progress' where id = %s",
            (BOB, TICKET_3),
        )
        conn.execute(
            "update public.tickets set subject = 'Live subject', "
            "description = 'Live description' where id = %s",
            (TICKET_1,),
        )

        profiles_before = _profiles(conn)
        tickets_before = _tickets(conn)

        _apply_seed_profiles(conn)
        _apply_seed_tickets(conn)

        assert _profiles(conn) == profiles_before
        assert _tickets(conn) == tickets_before

        # The seeded admin is still admin, the promoted customer is still
        # admin, and the demoted admin is still a customer.
        assert profiles_before[ADMIN_A][0] == "admin"
        assert _profiles(conn)[BOB][0] == "admin"
        assert _profiles(conn)[ALICE] == ("customer", "Renamed Alice")


def test_signup_still_creates_a_customer_profile():
    _assert_cluster_roles_exist()

    with _scratch_database() as dsn, _connect(dsn) as conn:
        _bootstrap(conn)
        _apply(conn, _migration_names())

        user_id = uuid.uuid4()
        conn.execute(
            "insert into auth.users (id, email, raw_user_meta_data) "
            "values (%s, %s, %s)",
            (
                user_id,
                f"p6910_{user_id}@local.test",
                '{"full_name": "Signup Probe"}',
            ),
        )

        assert conn.execute(
            "select role::text, full_name from public.profiles where id = %s",
            (user_id,),
        ).fetchone() == ("customer", "Signup Probe")


def test_frontend_has_no_legacy_role_surface():
    assert WEB_ROOT.is_dir(), f"frontend not found at {WEB_ROOT}"

    offenders: list[str] = []
    for path in WEB_ROOT.rglob("*"):
        if not path.is_file() or path.suffix not in {".ts", ".tsx", ".js", ".jsx"}:
            continue
        if SKIPPED_DIRS & set(path.parts):
            continue
        if LEGACY_SURFACE.search(path.read_text(encoding="utf-8", errors="ignore")):
            offenders.append(str(path.relative_to(WEB_ROOT)))

    assert offenders == [], f"legacy role surface in the frontend: {offenders}"
