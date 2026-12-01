"""Checks that startup creates the schema and seeds exactly one coordinator."""
import os

import pytest

from volunteerconnect import create_app
from volunteerconnect.db import get_conn
from tests.helpers import (
    make_school, make_shift, make_signup, make_user, one, run_sql,
)

TABLES = {
    "users", "schools", "clearances", "help_requests",
    "shifts", "signups", "swap_requests", "swap_request_assignments", "strikes",
    "login_attempts",
}


def _fetch(sql, params=()):
    with get_conn(os.environ["DATABASE_URL"]) as conn:
        return conn.execute(sql, params).fetchall()


def test_all_required_tables_exist():
    create_app()
    rows = _fetch(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    )
    found = {row["table_name"] for row in rows}
    assert TABLES <= found, f"missing tables: {TABLES - found}"


def test_swap_schema_supports_consent_and_assignment_reservations():
    create_app()
    rows = _fetch(
        """SELECT column_name FROM information_schema.columns
           WHERE table_schema = 'public' AND table_name = 'swap_requests'"""
    )
    columns = {row["column_name"] for row in rows}
    assert {
        "to_signup_id", "from_shift_id", "recipient_responded_at",
        "decided_at", "closed_at", "rejection_reason",
    } <= columns

    indexes = _fetch(
        """SELECT tablename FROM pg_indexes
           WHERE schemaname = 'public' AND indexname = 'swap_request_assignments_pkey'"""
    )
    assert indexes


@pytest.mark.usefixtures("cleanup_test_data")
def test_schema_migration_preserves_final_swap_decisions_and_missing_consent():
    create_app()
    school_a, school_b = make_school(), make_school()
    requester = make_user("volunteer", display_name="Migration Requester")
    recipient = make_user("volunteer", display_name="Migration Recipient")
    source_shift = make_shift(school_a["id"])
    target_shift = make_shift(school_b["id"])
    source = make_signup(source_shift["id"], requester["id"])
    target = make_signup(target_shift["id"], recipient["id"])
    ids = run_sql(
        """INSERT INTO swap_requests
               (from_signup_id, to_signup_id, from_shift_id, to_shift_id, status)
           VALUES (%s, %s, %s, %s, 'approved'),
                  (%s, %s, %s, %s, 'rejected')
           RETURNING id, status""",
        (source["id"], target["id"], source_shift["id"], target_shift["id"],
         source["id"], target["id"], source_shift["id"], target_shift["id"]),
    )
    expected_statuses = {row["id"]: row["status"] for row in ids}

    create_app()

    persisted = run_sql(
        "SELECT id, status, recipient_responded_at FROM swap_requests WHERE id = ANY(%s) ORDER BY id",
        ([row["id"] for row in ids],),
    )
    assert {row["id"]: row["status"] for row in persisted} == expected_statuses
    assert all(row["recipient_responded_at"] is None for row in persisted)


@pytest.mark.usefixtures("cleanup_test_data")
def test_schema_migration_closes_all_legacy_pending_rows_idempotently():
    create_app()
    school_a, school_b = make_school(), make_school()
    requester = make_user("volunteer", display_name="Legacy Requester")
    recipient = make_user("volunteer", display_name="Legacy Recipient")
    source_shift = make_shift(school_a["id"])
    target_shift = make_shift(school_b["id"])
    source = make_signup(source_shift["id"], requester["id"])
    target = make_signup(target_shift["id"], recipient["id"])

    run_sql("ALTER TABLE swap_requests DROP CONSTRAINT IF EXISTS swap_requests_status_check")
    try:
        legacy = run_sql(
            """INSERT INTO swap_requests
                   (from_signup_id, to_shift_id, status)
               VALUES (%s, %s, 'pending') RETURNING id""",
            (source["id"], target_shift["id"]),
        )[0]
        partially_bound = run_sql(
            """INSERT INTO swap_requests
                   (from_signup_id, to_shift_id, to_signup_id, from_shift_id, status)
               VALUES (%s, %s, %s, %s, 'pending') RETURNING id""",
            (source["id"], target_shift["id"], target["id"], source_shift["id"]),
        )[0]
        final_rows = run_sql(
            """INSERT INTO swap_requests
                   (from_signup_id, to_shift_id, to_signup_id, from_shift_id, status)
               VALUES (%s, %s, %s, %s, 'approved'),
                      (%s, %s, %s, %s, 'rejected')
               RETURNING id, status""",
            (source["id"], target_shift["id"], target["id"], source_shift["id"],
             source["id"], target_shift["id"], target["id"], source_shift["id"]),
        )

        create_app()
        ids = [legacy["id"], partially_bound["id"]]
        migrated = run_sql(
            """SELECT id, status, to_signup_id, recipient_responded_at, closed_at
               FROM swap_requests WHERE id = ANY(%s) ORDER BY id""",
            (ids,),
        )
        assert [row["status"] for row in migrated] == ["stale", "stale"]
        assert migrated[0]["to_signup_id"] is None
        assert migrated[1]["to_signup_id"] == target["id"]
        assert all(row["recipient_responded_at"] is None for row in migrated)
        assert all(row["closed_at"] is not None for row in migrated)
        closed_at = [row["closed_at"] for row in migrated]

        create_app()
        repeated = run_sql(
            "SELECT id, status, closed_at FROM swap_requests WHERE id = ANY(%s) ORDER BY id",
            (ids,),
        )
        assert [row["status"] for row in repeated] == ["stale", "stale"]
        assert [row["closed_at"] for row in repeated] == closed_at

        persisted_final = run_sql(
            """SELECT id, status, recipient_responded_at
               FROM swap_requests WHERE id = ANY(%s) ORDER BY id""",
            ([row["id"] for row in final_rows],),
        )
        assert [(row["id"], row["status"]) for row in persisted_final] == [
            (row["id"], row["status"]) for row in final_rows
        ]
        assert all(row["recipient_responded_at"] is None for row in persisted_final)
    finally:
        create_app()


def test_coordinator_seeded_exactly_once():
    # Starting the app twice re-runs schema.sql and the seed step.
    # That must not fail and must not create a second coordinator.
    create_app()
    create_app()
    rows = _fetch("SELECT count(*) AS n FROM users WHERE role = 'coordinator'")
    assert rows[0]["n"] == 1


def test_signup_block_start_column_is_timestamptz_after_repeated_startup():
    create_app()
    create_app()
    rows = _fetch(
        """SELECT data_type FROM information_schema.columns
           WHERE table_schema = 'public' AND table_name = 'users'
             AND column_name = 'blocked_at'"""
    )
    assert len(rows) == 1
    assert rows[0]["data_type"] == "timestamp with time zone"


def test_coordinator_password_is_hashed():
    create_app()
    rows = _fetch("SELECT password_hash FROM users WHERE role = 'coordinator'")
    assert rows, "no coordinator found"
    stored = rows[0]["password_hash"]
    assert stored != os.environ.get("COORDINATOR_PASSWORD")
    assert stored.startswith(("scrypt:", "pbkdf2:"))
