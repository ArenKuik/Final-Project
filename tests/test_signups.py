"""Volunteer sign-ups: PRD business rules 1, 2, 3, 5, 7, 11 and 12."""
import os
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg.rows import dict_row

from volunteerconnect import attendance_rules, db, signups as signup_routes
from volunteerconnect import signup_rules as rules
from volunteerconnect.db import transaction
from tests.helpers import (assert_forbidden_everywhere, coordinator_id, counts, future, login_as,
                           make_clearance, make_school, make_shift, make_signup, make_user, one,
                           run_sql)
from volunteerconnect.db import today_la

pytestmark = pytest.mark.usefixtures("cleanup_test_data")


# ---------- helpers ----------

@pytest.fixture
def school():
    """A school that requires a TB test."""
    return make_school(required=["tb_test"])


def cleared_volunteer(expires_on=None):
    """An active volunteer with a TB clearance (valid for a year by default)."""
    volunteer = make_user("volunteer", status="active")
    make_clearance(volunteer["id"], "tb_test", expires_on=expires_on)
    return volunteer


def new_client(app):
    client = app.test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    return client


def sign_up(client, volunteer, shift):
    login_as(client, volunteer["id"])
    return client.post(f"/shifts/{shift['id']}/signup")


def signup_of(volunteer, shift):
    return one("SELECT * FROM signups WHERE volunteer_id = %s AND shift_id = %s",
               (volunteer["id"], shift["id"]))


def status_of(volunteer, shift):
    row = signup_of(volunteer, shift)
    return row["status"] if row else None


def shift_status(shift):
    return one("SELECT status FROM shifts WHERE id = %s", (shift["id"],))["status"]


def place_shift_after(shift, previous_shift, gap_minutes, duration_minutes=120):
    """Set an exact gap using the previous shift's stored end timestamp."""
    return one(
        """UPDATE shifts AS target
           SET start_at = previous.end_at + make_interval(mins => %s),
               end_at = previous.end_at + make_interval(mins => %s)
                   + make_interval(mins => %s)
           FROM shifts AS previous
           WHERE target.id = %s AND previous.id = %s
           RETURNING target.*""",
        (gap_minutes, gap_minutes, duration_minutes, shift["id"], previous_shift["id"]),
    )


def cancel(client, volunteer, signup):
    login_as(client, volunteer["id"])
    return client.post(f"/signups/{signup['id']}/cancel")


def strikes_for(volunteer):
    return run_sql("SELECT * FROM strikes WHERE volunteer_id = %s", (volunteer["id"],))


def no_show_strikes(signup):
    return run_sql(
        "SELECT * FROM strikes WHERE signup_id = %s AND reason = 'no_show'",
        (signup["id"],),
    )


def add_strike(volunteer_id, reason, age_days=0):
    return one(
        """INSERT INTO strikes (volunteer_id, reason, created_at)
           VALUES (%s, %s, now() - make_interval(days => %s))
           RETURNING *""",
        (volunteer_id, reason, age_days),
    )


def blocked_until(volunteer):
    return one("SELECT blocked_until FROM users WHERE id = %s", (volunteer["id"],))["blocked_until"]


def block_timestamps(volunteer):
    return one("SELECT blocked_at, blocked_until FROM users WHERE id = %s", (volunteer["id"],))


def mark_no_show(client, volunteer, shift):
    signup = make_signup(shift["id"], volunteer["id"])
    login_as(client, coordinator_id())
    response = client.post(f"/signups/{signup['id']}/attendance", data={"outcome": "no_show"})
    return signup, response


# ---------- rule 8: strike threshold and temporary signup block ----------

def test_one_or_two_no_show_strikes_do_not_block(client, school):
    volunteer = cleared_volunteer()
    shifts = [make_shift(school["id"], start_in=timedelta(minutes=-30)) for _ in range(2)]

    for shift in shifts:
        _, response = mark_no_show(client, volunteer, shift)
        assert response.status_code == 302
        assert blocked_until(volunteer) is None

    assert len(strikes_for(volunteer)) == 2


def test_third_qualifying_strike_triggers_fourteen_day_block(client, school):
    volunteer = cleared_volunteer()
    for _ in range(2):
        add_strike(volunteer["id"], "no_show")
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))

    _, response = mark_no_show(client, volunteer, shift)

    assert response.status_code == 302
    assert one(
        "SELECT blocked_until > now() + interval '13 days' "
        "AND blocked_until <= now() + interval '14 days' "
        "AND blocked_at <= now() "
        "AND blocked_until - blocked_at = interval '14 days' AS blocked_for_14_days "
        "FROM users WHERE id = %s",
        (volunteer["id"],),
    )["blocked_for_14_days"]


def test_mixed_strike_reasons_count_toward_threshold(client, school):
    volunteer = cleared_volunteer()
    add_strike(volunteer["id"], "late_cancel")
    add_strike(volunteer["id"], "no_show")
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))

    _, response = mark_no_show(client, volunteer, shift)

    assert response.status_code == 302
    assert blocked_until(volunteer) is not None
    assert len(strikes_for(volunteer)) == 3


def test_strikes_older_than_sixty_days_do_not_count(client, school):
    volunteer = cleared_volunteer()
    add_strike(volunteer["id"], "late_cancel", age_days=61)
    add_strike(volunteer["id"], "no_show", age_days=61)
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))

    _, response = mark_no_show(client, volunteer, shift)

    assert response.status_code == 302
    assert blocked_until(volunteer) is None


@pytest.mark.parametrize(
    ("boundary_age", "should_block"),
    [
        (timedelta(days=60), True),
        (timedelta(days=60, microseconds=1), False),
        (timedelta(days=60) - timedelta(microseconds=1), True),
    ],
)
def test_strike_window_sixty_day_boundary_is_deterministic(
        app, client, school, monkeypatch, boundary_age, should_block):
    volunteer = cleared_volunteer()

    # All strike timestamps and the count use the same PostgreSQL transaction time.
    with app.app_context():
        with transaction() as cur:
            cur.execute("SELECT now() AS block_time")
            block_time = cur.fetchone()["block_time"]
            monkeypatch.setattr(rules, "_block_time", lambda _cur: block_time)
            cur.execute(
                """INSERT INTO strikes (volunteer_id, reason, created_at)
                   VALUES (%s, 'late_cancel', now()), (%s, 'no_show', now())""",
                (volunteer["id"], volunteer["id"]),
            )
            cur.execute(
                """INSERT INTO strikes (volunteer_id, reason, created_at)
                   VALUES (%s, 'late_cancel', now() - %s)""",
                (volunteer["id"], boundary_age),
            )
            rules.apply_strike_block(cur, volunteer["id"])

    assert (blocked_until(volunteer) is not None) is should_block


def test_late_cancel_strike_can_trigger_block(client, school):
    volunteer = cleared_volunteer()
    add_strike(volunteer["id"], "no_show")
    add_strike(volunteer["id"], "no_show")
    shift = make_shift(school["id"], start_in=timedelta(hours=10))
    signup = make_signup(shift["id"], volunteer["id"])

    response = cancel(client, volunteer, signup)

    assert response.status_code == 302
    assert len(strikes_for(volunteer)) == 3
    assert blocked_until(volunteer) is not None


def test_active_block_rejects_new_signup(client, school):
    volunteer = cleared_volunteer()
    run_sql("UPDATE users SET blocked_until = now() + interval '2 days' WHERE id = %s",
            (volunteer["id"],))
    shift = make_shift(school["id"])

    response = sign_up(client, volunteer, shift)

    assert response.status_code == 400
    assert b"temporarily blocked until" in response.data
    assert signup_of(volunteer, shift) is None


def test_signup_reports_both_travel_buffer_and_signup_block(client, school, monkeypatch):
    monkeypatch.setitem(client.application.config, "TRAVEL_BUFFER_MINUTES", 30)
    other_school = make_school(required=["tb_test"])
    volunteer = cleared_volunteer()
    existing = make_shift(school["id"], start_in=timedelta(days=5))
    requested = place_shift_after(make_shift(other_school["id"]), existing, 15)
    make_signup(existing["id"], volunteer["id"])
    run_sql("UPDATE users SET blocked_until = now() + interval '2 days' WHERE id = %s",
            (volunteer["id"],))

    response = sign_up(client, volunteer, requested)

    assert response.status_code == 400
    assert b"temporarily blocked until" in response.data
    assert b"Insufficient travel time between shifts." in response.data
    assert signup_of(volunteer, requested) is None


def test_expired_block_allows_new_signup(client, school):
    volunteer = cleared_volunteer()
    run_sql("UPDATE users SET blocked_until = now() - interval '1 second' WHERE id = %s",
            (volunteer["id"],))
    shift = make_shift(school["id"])

    assert sign_up(client, volunteer, shift).status_code == 302
    assert status_of(volunteer, shift) == "confirmed"


def test_waitlist_promotion_skips_blocked_volunteer_and_preserves_position(client, school):
    shift = make_shift(school["id"], capacity=1)
    holder, blocked, next_waiter = (cleared_volunteer() for _ in range(3))
    for volunteer in (holder, blocked, next_waiter):
        assert sign_up(client, volunteer, shift).status_code == 302
    run_sql("UPDATE users SET blocked_until = now() + interval '2 days' WHERE id = %s",
            (blocked["id"],))
    original_created_at = signup_of(blocked, shift)["created_at"]

    assert cancel(client, holder, signup_of(holder, shift)).status_code == 302

    assert status_of(blocked, shift) == "waitlisted"
    assert signup_of(blocked, shift)["created_at"] == original_created_at
    assert status_of(next_waiter, shift) == "confirmed"


def test_correcting_no_show_removes_strike_and_reverses_threshold_block(client, school):
    volunteer = cleared_volunteer()
    add_strike(volunteer["id"], "late_cancel")
    add_strike(volunteer["id"], "no_show")
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    signup = make_signup(shift["id"], volunteer["id"])
    login_as(client, coordinator_id())

    assert client.post(f"/signups/{signup['id']}/attendance",
                       data={"outcome": "no_show"}).status_code == 302
    assert blocked_until(volunteer) is not None
    assert client.post(f"/signups/{signup['id']}/attendance",
                       data={"outcome": "present"}).status_code == 302

    assert blocked_until(volunteer) is None
    assert block_timestamps(volunteer)["blocked_at"] is None
    assert one("SELECT status FROM signups WHERE id = %s", (signup["id"],))["status"] == "present"
    assert len(strikes_for(volunteer)) == 2


def test_correcting_original_strike_retains_block_when_later_strike_qualifies(client, school):
    volunteer = cleared_volunteer()
    add_strike(volunteer["id"], "late_cancel")
    add_strike(volunteer["id"], "late_cancel")
    original_shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    original_signup, response = mark_no_show(client, volunteer, original_shift)
    assert response.status_code == 302
    original_block = block_timestamps(volunteer)

    later_shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    later_signup, response = mark_no_show(client, volunteer, later_shift)
    assert response.status_code == 302
    login_as(client, coordinator_id())
    assert client.post(f"/signups/{original_signup['id']}/attendance",
                       data={"outcome": "present"}).status_code == 302
    assert block_timestamps(volunteer) == original_block

    future_shift = make_shift(school["id"], start_in=timedelta(days=5))
    assert sign_up(client, volunteer, future_shift).status_code == 400
    assert signup_of(volunteer, future_shift) is None

    login_as(client, coordinator_id())
    assert client.post(f"/signups/{later_signup['id']}/attendance",
                       data={"outcome": "present"}).status_code == 302
    assert block_timestamps(volunteer) == {"blocked_at": None, "blocked_until": None}


def test_later_qualifying_strikes_preserve_block_after_they_age_out(client, school):
    volunteer = cleared_volunteer()
    add_strike(volunteer["id"], "late_cancel", age_days=63)
    add_strike(volunteer["id"], "late_cancel", age_days=63)
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    signup = make_signup(shift["id"], volunteer["id"], status="no_show")
    run_sql(
        """INSERT INTO strikes (volunteer_id, signup_id, reason, created_at)
           VALUES (%s, %s, 'no_show', now() - interval '5 days')""",
        (volunteer["id"], signup["id"]),
    )
    add_strike(volunteer["id"], "late_cancel", age_days=4)
    expected_block = one(
        """UPDATE users SET blocked_at = now() - interval '5 days',
                            blocked_until = now() + interval '9 days'
           WHERE id = %s RETURNING blocked_at, blocked_until""",
        (volunteer["id"],),
    )
    login_as(client, coordinator_id())

    assert client.post(f"/signups/{signup['id']}/attendance",
                       data={"outcome": "present"}).status_code == 302
    assert block_timestamps(volunteer) == expected_block
    assert no_show_strikes(signup) == []


def test_block_reversal_uses_recorded_start_after_duration_changes(
        client, school, monkeypatch):
    volunteer = cleared_volunteer()
    add_strike(volunteer["id"], "late_cancel", age_days=58)
    add_strike(volunteer["id"], "late_cancel", age_days=58)
    original_shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    original_signup, response = mark_no_show(client, volunteer, original_shift)
    assert response.status_code == 302
    original_block = block_timestamps(volunteer)
    assert original_block["blocked_at"] is not None

    unrelated_shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    unrelated_signup, response = mark_no_show(client, volunteer, unrelated_shift)
    assert response.status_code == 302
    monkeypatch.setattr(rules, "SIGNUP_BLOCK_DAYS", 7)
    login_as(client, coordinator_id())
    assert client.post(f"/signups/{unrelated_signup['id']}/attendance",
                       data={"outcome": "present"}).status_code == 302
    assert block_timestamps(volunteer) == original_block

    assert client.post(f"/signups/{original_signup['id']}/attendance",
                       data={"outcome": "present"}).status_code == 302
    assert block_timestamps(volunteer) == {"blocked_at": None, "blocked_until": None}


def test_legacy_block_without_start_is_retained_on_correction(client, school, caplog):
    volunteer = cleared_volunteer()
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    signup = make_signup(shift["id"], volunteer["id"], status="no_show")
    run_sql(
        "INSERT INTO strikes (volunteer_id, signup_id, reason) VALUES (%s, %s, 'no_show')",
        (volunteer["id"], signup["id"]),
    )
    run_sql("UPDATE users SET blocked_until = now() + interval '2 days' WHERE id = %s",
            (volunteer["id"],))
    original_block = block_timestamps(volunteer)
    login_as(client, coordinator_id())

    assert client.post(f"/signups/{signup['id']}/attendance",
                       data={"outcome": "present"}).status_code == 302

    assert block_timestamps(volunteer) == original_block
    assert no_show_strikes(signup) == []
    assert "block start is unknown; retaining until expiry" in caplog.text


def test_correction_uses_current_time_when_block_expires_after_transaction_start(school):
    volunteer = cleared_volunteer()
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    signup = make_signup(shift["id"], volunteer["id"], status="no_show")
    run_sql(
        "INSERT INTO strikes (volunteer_id, signup_id, reason) VALUES (%s, %s, 'no_show')",
        (volunteer["id"], signup["id"]),
    )
    run_sql("UPDATE users SET blocked_at = now() - interval '1 day' WHERE id = %s",
            (volunteer["id"],))

    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT now() AS started_at")
            started_at = cur.fetchone()["started_at"]
            expired_block = one(
                """UPDATE users SET blocked_until = clock_timestamp()
                   WHERE id = %s RETURNING blocked_at, blocked_until""",
                (volunteer["id"],),
            )
            assert expired_block["blocked_until"] > started_at
            attendance_rules.mark(cur, signup["id"], "present")

    assert block_timestamps(volunteer) == expired_block
    assert no_show_strikes(signup) == []


def test_correcting_unrelated_no_show_preserves_active_block(client, school):
    volunteer = cleared_volunteer()
    add_strike(volunteer["id"], "late_cancel")
    add_strike(volunteer["id"], "late_cancel")
    late_shift = make_shift(school["id"], start_in=timedelta(hours=10))
    late_signup = make_signup(late_shift["id"], volunteer["id"])
    assert cancel(client, volunteer, late_signup).status_code == 302
    expected_expiry = blocked_until(volunteer)

    attendance_shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    signup, response = mark_no_show(client, volunteer, attendance_shift)
    assert response.status_code == 302
    login_as(client, coordinator_id())
    assert client.post(f"/signups/{signup['id']}/attendance",
                       data={"outcome": "present"}).status_code == 302

    assert blocked_until(volunteer) == expected_expiry
    assert no_show_strikes(signup) == []


def test_aged_out_strikes_do_not_expire_an_active_block(client, school):
    volunteer = cleared_volunteer()
    add_strike(volunteer["id"], "late_cancel")
    add_strike(volunteer["id"], "late_cancel")
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    signup = make_signup(shift["id"], volunteer["id"])
    run_sql(
        "UPDATE signups SET status = 'no_show' WHERE id = %s",
        (signup["id"],),
    )
    run_sql(
        "INSERT INTO strikes (volunteer_id, signup_id, reason) "
        "VALUES (%s, %s, 'no_show')",
        (volunteer["id"], signup["id"]),
    )
    run_sql(
        "UPDATE strikes SET created_at = now() - interval '71 days' "
        "WHERE volunteer_id = %s",
        (volunteer["id"],),
    )
    run_sql(
        "UPDATE users SET blocked_at = now() - interval '12 days', "
        "blocked_until = now() + interval '2 days' WHERE id = %s",
        (volunteer["id"],),
    )
    shift_for_new_signup = make_shift(school["id"], start_in=timedelta(days=5))

    response = sign_up(client, volunteer, shift_for_new_signup)

    assert response.status_code == 400
    assert signup_of(volunteer, shift_for_new_signup) is None
    assert blocked_until(volunteer) is not None


def test_correcting_unrelated_strike_preserves_block_after_original_strikes_age_out(
        client, school):
    volunteer = cleared_volunteer()
    for _ in range(3):
        add_strike(volunteer["id"], "late_cancel", age_days=71)
    original_block = one(
        """UPDATE users SET blocked_at = now() - interval '12 days',
                            blocked_until = now() + interval '2 days'
           WHERE id = %s RETURNING blocked_at, blocked_until""",
        (volunteer["id"],),
    )
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    signup, response = mark_no_show(client, volunteer, shift)
    assert response.status_code == 302
    login_as(client, coordinator_id())

    assert client.post(f"/signups/{signup['id']}/attendance",
                       data={"outcome": "present"}).status_code == 302
    assert block_timestamps(volunteer) == original_block


def test_correcting_original_strike_reverses_aged_out_block(client, school):
    volunteer = cleared_volunteer()
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    signup = make_signup(shift["id"], volunteer["id"])
    run_sql("UPDATE signups SET status = 'no_show' WHERE id = %s", (signup["id"],))
    run_sql(
        "INSERT INTO strikes (volunteer_id, signup_id, reason) "
        "VALUES (%s, %s, 'no_show')",
        (volunteer["id"], signup["id"]),
    )
    add_strike(volunteer["id"], "late_cancel")
    add_strike(volunteer["id"], "late_cancel")
    run_sql(
        "UPDATE strikes SET created_at = now() - interval '71 days' "
        "WHERE volunteer_id = %s",
        (volunteer["id"],),
    )
    run_sql(
        "UPDATE users SET blocked_at = now() - interval '12 days', "
        "blocked_until = now() + interval '2 days' WHERE id = %s",
        (volunteer["id"],),
    )
    login_as(client, coordinator_id())

    assert client.post(f"/signups/{signup['id']}/attendance",
                       data={"outcome": "present"}).status_code == 302

    assert block_timestamps(volunteer) == {"blocked_at": None, "blocked_until": None}
    assert no_show_strikes(signup) == []


def test_additional_strike_does_not_extend_active_block(client, school):
    volunteer = cleared_volunteer()
    for _ in range(3):
        add_strike(volunteer["id"], "late_cancel")
    expected_block = run_sql(
        "UPDATE users SET blocked_at = now() - interval '7 days', "
        "blocked_until = now() + interval '7 days' "
        "WHERE id = %s RETURNING blocked_at, blocked_until",
        (volunteer["id"],),
    )[0]
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))

    _, response = mark_no_show(client, volunteer, shift)

    assert response.status_code == 302
    assert block_timestamps(volunteer) == expected_block
    assert len(strikes_for(volunteer)) == 4


def test_new_block_after_expiry_records_new_start(client, school):
    volunteer = cleared_volunteer()
    old_block = one(
        "UPDATE users SET blocked_at = now() - interval '15 days', "
        "blocked_until = now() - interval '1 day' "
        "WHERE id = %s RETURNING blocked_at, blocked_until",
        (volunteer["id"],),
    )
    add_strike(volunteer["id"], "late_cancel")
    add_strike(volunteer["id"], "late_cancel")
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))

    _, response = mark_no_show(client, volunteer, shift)

    assert response.status_code == 302
    new_block = block_timestamps(volunteer)
    assert new_block["blocked_at"] > old_block["blocked_at"]
    assert new_block["blocked_at"] > old_block["blocked_until"]
    assert new_block["blocked_until"] - new_block["blocked_at"] == timedelta(days=14)


def test_no_show_marked_twice_does_not_duplicate_strike_or_extend_block(client, school):
    volunteer = cleared_volunteer()
    shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    signup = make_signup(shift["id"], volunteer["id"])
    login_as(client, coordinator_id())

    assert client.post(f"/signups/{signup['id']}/attendance",
                       data={"outcome": "no_show"}).status_code == 302
    expiry_after_first_mark = blocked_until(volunteer)
    assert client.post(f"/signups/{signup['id']}/attendance",
                       data={"outcome": "no_show"}).status_code == 302

    assert len(strikes_for(volunteer)) == 1
    assert blocked_until(volunteer) == expiry_after_first_mark


def test_cancellation_exactly_twenty_four_hours_ahead_is_not_late(app, client, school):
    volunteer = cleared_volunteer()
    shift = make_shift(school["id"], start_in=timedelta(hours=30))
    signup = make_signup(shift["id"], volunteer["id"])

    # Use one transaction timestamp for both the boundary setup and cancellation.
    with app.app_context():
        with transaction() as cur:
            cur.execute(
                "UPDATE shifts SET start_at = now() + interval '24 hours' WHERE id = %s",
                (shift["id"],),
            )
            result = rules.cancel_signup(cur, signup["id"])

    assert result["late"] is False
    assert strikes_for(volunteer) == []


def test_blocked_volunteer_keeps_existing_signup_and_can_cancel(client, school):
    volunteer = cleared_volunteer()
    shift = make_shift(school["id"])
    assert sign_up(client, volunteer, shift).status_code == 302
    signup = signup_of(volunteer, shift)
    run_sql("UPDATE users SET blocked_until = now() + interval '2 days' WHERE id = %s",
            (volunteer["id"],))

    assert status_of(volunteer, shift) == "confirmed"
    assert cancel(client, volunteer, signup).status_code == 302
    assert status_of(volunteer, shift) == "cancelled"


@pytest.mark.parametrize("first_operation", ["signup", "attendance"])
def test_concurrent_signup_and_strike_recording_keep_block_consistent(app, school,
                                                                       first_operation):
    volunteer = cleared_volunteer()
    add_strike(volunteer["id"], "late_cancel")
    add_strike(volunteer["id"], "no_show")
    attendance_shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    attendance_signup = make_signup(attendance_shift["id"], volunteer["id"])
    other_school = make_school(required=["tb_test"])
    signup_shift = make_shift(other_school["id"], start_in=timedelta(days=5))
    signup_response = {}
    attendance_response = {}
    errors = []

    def submit_signup():
        try:
            client = new_client(app)
            login_as(client, volunteer["id"])
            signup_response["status"] = client.post(
                f"/shifts/{signup_shift['id']}/signup"
            ).status_code
        except Exception as error:
            errors.append(error)

    def record_strike():
        try:
            client = new_client(app)
            login_as(client, coordinator_id())
            attendance_response["status"] = client.post(
                f"/signups/{attendance_signup['id']}/attendance",
                data={"outcome": "no_show"},
            ).status_code
        except Exception as error:
            errors.append(error)

    operations = {
        "signup": threading.Thread(target=submit_signup),
        "attendance": threading.Thread(target=record_strike),
    }
    with app.app_context():
        blocker = psycopg.connect(os.environ["DATABASE_URL"])
        blocker.execute(
            "SELECT id FROM users WHERE id = %s FOR UPDATE",
            (volunteer["id"],),
        )
        first = operations[first_operation]
        second = operations["attendance" if first_operation == "signup" else "signup"]
        first_waiting = False
        second_waiting = False
        try:
            first.start()
            first_waiting = wait_for_volunteer_lock_waiters(1)
            if first_waiting:
                second.start()
                second_waiting = wait_for_volunteer_lock_waiters(2)
        finally:
            blocker.rollback()
            blocker.close()

    for thread in operations.values():
        if thread.ident is not None:
            thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in operations.values())
    assert first_waiting, "first request did not queue on volunteer lock"
    assert second_waiting, "second request did not queue on volunteer lock"
    assert errors == []
    assert attendance_response["status"] == 302
    assert signup_response["status"] in (302, 400)
    assert blocked_until(volunteer) is not None
    signup = signup_of(volunteer, signup_shift)
    if first_operation == "signup":
        assert signup_response["status"] == 302
        assert signup["status"] == "confirmed"
        assert len(strikes_for(volunteer)) == 3
    else:
        assert signup_response["status"] == 400
        assert signup is None
        assert len(strikes_for(volunteer)) == 3

    later_shift = make_shift(other_school["id"], start_in=timedelta(days=6))
    response = sign_up(new_client(app), volunteer, later_shift)
    assert response.status_code == 400
    assert signup_of(volunteer, later_shift) is None


def wait_for_volunteer_lock_waiters(expected):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        waiting = one(
            """SELECT count(*) AS n FROM pg_stat_activity
               WHERE datname = current_database()
                 AND wait_event_type = 'Lock'
                 AND query ILIKE '%%FROM users WHERE id =%%'
                 AND query ILIKE '%%FOR UPDATE%%'"""
        )["n"]
        if waiting >= expected:
            return True
        time.sleep(0.05)
    return False


def test_concurrent_no_shows_count_strikes_committed_after_transaction_start(school):
    volunteer = cleared_volunteer()
    add_strike(volunteer["id"], "late_cancel")
    owner_shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    waiter_shift = make_shift(school["id"], start_in=timedelta(minutes=-30))
    owner_signup = make_signup(owner_shift["id"], volunteer["id"])
    waiter_signup = make_signup(waiter_shift["id"], volunteer["id"])
    ready = threading.Event()
    proceed = threading.Event()
    waiter_details = {}
    errors = []

    def record_waiting_no_show():
        try:
            with psycopg.connect(
                    os.environ["DATABASE_URL"], row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    cur.execute("SET statement_timeout = 15000")
                    cur.execute("SET lock_timeout = 15000")
                    cur.execute("SELECT now() AS started_at, pg_backend_pid() AS pid")
                    waiter_details.update(cur.fetchone())
                    ready.set()
                    if not proceed.wait(timeout=30):
                        raise TimeoutError("The lock-holding transaction did not start.")
                    attendance_rules.mark(cur, waiter_signup["id"], "no_show")
        except Exception as error:
            errors.append(error)
        finally:
            ready.set()

    waiter = threading.Thread(target=record_waiting_no_show)
    waiter.start()
    try:
        assert ready.wait(timeout=30), "waiting transaction did not start"
        assert not errors
        with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as owner:
            with owner.cursor() as cur:
                cur.execute("SELECT pg_backend_pid() AS pid")
                owner_pid = cur.fetchone()["pid"]
                attendance_rules.mark(cur, owner_signup["id"], "no_show")
                proceed.set()
                deadline = time.monotonic() + 10
                waiting = False
                while time.monotonic() < deadline:
                    waiting = one(
                        "SELECT %s = ANY(pg_blocking_pids(%s)) AS waiting",
                        (owner_pid, waiter_details["pid"]),
                    )["waiting"]
                    if waiting:
                        break
                    time.sleep(0.05)
                assert waiting, "second no-show did not wait for the volunteer lock"
                cur.execute("SELECT clock_timestamp() AS released_after")
                released_after = cur.fetchone()["released_after"]
            owner.commit()
    finally:
        proceed.set()
        waiter.join(timeout=30)

    assert not waiter.is_alive()
    assert not errors
    owner_strikes = no_show_strikes(owner_signup)
    assert len(owner_strikes) == len(no_show_strikes(waiter_signup)) == 1
    owner_strike = owner_strikes[0]
    assert owner_strike["created_at"] > waiter_details["started_at"]
    assert len(strikes_for(volunteer)) == 3
    block = block_timestamps(volunteer)
    observed_at = one("SELECT clock_timestamp() AS observed_at")["observed_at"]
    assert released_after <= block["blocked_at"] <= observed_at
    assert block["blocked_until"] - block["blocked_at"] == timedelta(days=14)


def test_deadlock_retry_restarts_the_whole_transaction(monkeypatch):
    transaction_ids = []
    rollbacks = []
    commits = []
    calls = []

    @contextmanager
    def fake_transaction():
        transaction_id = object()
        transaction_ids.append(transaction_id)
        try:
            yield transaction_id
        except Exception:
            rollbacks.append(transaction_id)
            raise
        else:
            commits.append(transaction_id)

    monkeypatch.setattr(db, "transaction", fake_transaction)
    monkeypatch.setattr(db.time, "sleep", lambda delay: None)

    def action(cur):
        calls.append(cur)
        if len(calls) == 1:
            raise psycopg.errors.DeadlockDetected("simulated deadlock")
        return "committed"

    assert db.run_transaction_with_retry(action) == "committed"
    assert calls == transaction_ids
    assert len(set(transaction_ids)) == 2
    assert len(rollbacks) == 1
    assert commits == [transaction_ids[1]]


def test_deadlock_retry_stops_after_three_transactions(monkeypatch):
    attempts = []
    rollbacks = []
    delays = []

    @contextmanager
    def fake_transaction():
        transaction_id = object()
        attempts.append(transaction_id)
        try:
            yield transaction_id
        except Exception:
            rollbacks.append(transaction_id)
            raise

    monkeypatch.setattr(db, "transaction", fake_transaction)
    monkeypatch.setattr(db.time, "sleep", delays.append)
    monkeypatch.setattr(db.random, "uniform", lambda minimum, maximum: minimum)

    def always_deadlock(_cur):
        raise psycopg.errors.DeadlockDetected("simulated deadlock")

    with pytest.raises(db.TransactionRetriesExhausted):
        db.run_transaction_with_retry(always_deadlock)

    assert len(attempts) == 3
    assert rollbacks == attempts
    assert delays == [0.01, 0.01]


def test_retry_rolls_back_first_cancel_before_single_strike_and_promotion(
        client, school, monkeypatch):
    volunteer = cleared_volunteer()
    waiter = cleared_volunteer()
    shift = make_shift(school["id"], start_in=timedelta(hours=10), capacity=1)
    signup = make_signup(shift["id"], volunteer["id"])
    waitlisted_signup = make_signup(shift["id"], waiter["id"], status="waitlisted")
    original_cancel = rules.cancel_signup
    attempts = []

    def fail_first_attempt(cur, signup_id, by_coordinator=False):
        attempts.append(signup_id)
        if len(attempts) == 1:
            cur.execute(
                "INSERT INTO strikes (volunteer_id, signup_id, reason) "
                "VALUES (%s, %s, 'late_cancel')",
                (volunteer["id"], signup_id),
            )
            raise psycopg.errors.DeadlockDetected("simulated deadlock")
        return original_cancel(cur, signup_id, by_coordinator)

    monkeypatch.setattr(rules, "cancel_signup", fail_first_attempt)
    response = cancel(client, volunteer, signup)

    assert response.status_code == 302
    assert attempts == [signup["id"], signup["id"]]
    assert status_of(volunteer, shift) == "cancelled"
    assert status_of(waiter, shift) == "confirmed"
    assert len(strikes_for(volunteer)) == 1
    assert strikes_for(volunteer)[0]["signup_id"] == signup["id"]
    assert signup_of(waiter, shift)["id"] == waitlisted_signup["id"]
    assert len(run_sql(
        "SELECT id FROM signups WHERE shift_id = %s AND volunteer_id = %s",
        (shift["id"], waiter["id"]),
    )) == 1


def test_exhausted_cancel_retries_returns_friendly_error(client, school, monkeypatch):
    volunteer = cleared_volunteer()
    shift = make_shift(school["id"])
    signup = make_signup(shift["id"], volunteer["id"])

    def exhausted(_action):
        raise db.TransactionRetriesExhausted

    monkeypatch.setattr(signup_routes, "run_transaction_with_retry", exhausted)
    response = cancel(client, volunteer, signup)

    assert response.status_code == 503
    assert b"No changes were saved" in response.data
    assert status_of(volunteer, shift) == "confirmed"


def test_concurrent_cross_shift_cancellations_preserve_waitlist_consistency(app, school):
    volunteer_a = cleared_volunteer()
    volunteer_b = cleared_volunteer()
    shift_a = make_shift(school["id"], start_in=timedelta(days=5), capacity=1)
    shift_b = make_shift(school["id"], start_in=timedelta(days=6), capacity=1)
    signup_a = make_signup(shift_a["id"], volunteer_a["id"])
    waitlist_b_on_a = make_signup(shift_a["id"], volunteer_b["id"], status="waitlisted")
    signup_b = make_signup(shift_b["id"], volunteer_b["id"])
    waitlist_a_on_b = make_signup(shift_b["id"], volunteer_a["id"], status="waitlisted")
    waitlist_b_joined = waitlist_b_on_a["created_at"]
    waitlist_a_joined = waitlist_a_on_b["created_at"]
    barrier = threading.Barrier(2)
    responses = {}
    errors = []
    synchronized_threads = set()
    synchronized_lock = threading.Lock()
    retry_attempts = {}
    retry_lock = threading.Lock()
    retry_backoffs = []
    real_promote = rules.promote_from_waitlist
    real_retry = db.run_transaction_with_retry
    real_sleep = time.sleep

    def cancel_confirmed(volunteer, signup, key):
        try:
            client = new_client(app)
            login_as(client, volunteer["id"])
            responses[key] = client.post(f"/signups/{signup['id']}/cancel").status_code
        except Exception as error:
            errors.append(error)

    def wait_before_first_promotion(cur, shift):
        thread_id = threading.get_ident()
        with synchronized_lock:
            first_attempt = thread_id not in synchronized_threads
            synchronized_threads.add(thread_id)
        if first_attempt:
            barrier.wait(timeout=20)
        return real_promote(cur, shift)

    def count_attempts(action):
        def counted_action(cur):
            thread_id = threading.get_ident()
            with retry_lock:
                retry_attempts[thread_id] = retry_attempts.get(thread_id, 0) + 1
            return action(cur)

        return real_retry(counted_action)

    def track_retry_backoff(delay):
        if threading.current_thread() is not threading.main_thread():
            with retry_lock:
                retry_backoffs.append(delay)
        real_sleep(delay)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(rules, "promote_from_waitlist", wait_before_first_promotion)
    monkeypatch.setattr(signup_routes, "run_transaction_with_retry", count_attempts)
    monkeypatch.setattr(db.time, "sleep", track_retry_backoff)

    threads = [
        threading.Thread(target=cancel_confirmed, args=(volunteer_a, signup_a, "a")),
        threading.Thread(target=cancel_confirmed, args=(volunteer_b, signup_b, "b")),
    ]
    try:
        threads[0].start()
        threads[1].start()
        for thread in threads:
            thread.join(timeout=30)

        assert all(not thread.is_alive() for thread in threads)
        assert errors == []
        assert barrier.n_waiting == 0
        assert responses == {"a": 302, "b": 302}
        assert len(retry_backoffs) >= 1, "no PostgreSQL deadlock retry was observed"
        assert max(retry_attempts.values()) >= 2
        assert status_of(volunteer_a, shift_a) == "cancelled"
        assert status_of(volunteer_b, shift_b) == "cancelled"
        assert status_of(volunteer_a, shift_b) == "confirmed"
        assert status_of(volunteer_b, shift_a) == "confirmed"
        assert len(run_sql(
            "SELECT id FROM signups WHERE volunteer_id = ANY(%s)",
            ([volunteer_a["id"], volunteer_b["id"]],),
        )) == 4
        assert run_sql(
            "SELECT id FROM strikes WHERE volunteer_id = ANY(%s)",
            ([volunteer_a["id"], volunteer_b["id"]],),
        ) == []
        assert one(
            """SELECT count(*) AS n FROM signups
               WHERE shift_id = %s AND status = 'confirmed'""",
            (shift_a["id"],),
        )["n"] == 1
        assert one(
            """SELECT count(*) AS n FROM signups
               WHERE shift_id = %s AND status = 'confirmed'""",
            (shift_b["id"],),
        )["n"] == 1
        assert waitlist_b_on_a["id"] == signup_of(volunteer_b, shift_a)["id"]
        assert waitlist_a_on_b["id"] == signup_of(volunteer_a, shift_b)["id"]
        assert signup_of(volunteer_b, shift_a)["created_at"] == waitlist_b_joined
        assert signup_of(volunteer_a, shift_b)["created_at"] == waitlist_a_joined
    finally:
        monkeypatch.undo()


# ---------- what volunteers can see ----------

def test_cleared_volunteer_sees_shift_with_spots_left(client, school):
    shift = make_shift(school["id"], capacity=3)
    login_as(client, cleared_volunteer()["id"])
    page = client.get("/shifts")
    assert page.status_code == 200
    assert f"/shifts/{shift['id']}/signup".encode() in page.data
    assert b"3 of 3 left" in page.data


def test_clearance_expiry_warning_does_not_change_signup_eligibility(app, client, school):
    with app.app_context():
        today = today_la()
    volunteer = cleared_volunteer(expires_on=today + timedelta(days=1))
    shift = one(
        """INSERT INTO shifts (school_id, start_at, end_at, capacity, status)
           VALUES (
               %s,
               ((%s::date + 1) + time '09:00') AT TIME ZONE 'America/Los_Angeles',
               ((%s::date + 1) + time '10:00') AT TIME ZONE 'America/Los_Angeles',
               1, 'open'
           )
           RETURNING *""",
        (school["id"], today, today),
    )

    response = sign_up(client, volunteer, shift)

    assert response.status_code == 302
    assert status_of(volunteer, shift) == "confirmed"


def test_uncleared_volunteer_does_not_see_shift(client, school):
    shift = make_shift(school["id"])
    volunteer = make_user("volunteer", status="active")
    make_clearance(volunteer["id"], "background_check")  # wrong type
    login_as(client, volunteer["id"])
    assert f"/shifts/{shift['id']}/signup".encode() not in client.get("/shifts").data


def test_pending_volunteer_sees_no_shifts(client):
    open_school = make_school(required=[])  # requires nothing
    shift = make_shift(open_school["id"])
    login_as(client, make_user("volunteer")["id"])  # pending
    page = client.get("/shifts")
    assert page.status_code == 200
    assert f"/shifts/{shift['id']}/signup".encode() not in page.data
    assert b"pending" in page.data


def test_full_shift_shown_as_full(client, school):
    shift = make_shift(school["id"], capacity=1)
    make_signup(shift["id"], cleared_volunteer()["id"])
    run_sql("UPDATE shifts SET status = 'full' WHERE id = %s", (shift["id"],))
    login_as(client, cleared_volunteer()["id"])
    page = client.get("/shifts").data
    assert b"Full" in page and b"Join waitlist" in page


def test_signed_up_shift_still_listed_after_clearance_revoked(client, school):
    volunteer = cleared_volunteer()
    shift = make_shift(school["id"])
    assert sign_up(client, volunteer, shift).status_code == 302
    run_sql("DELETE FROM clearances WHERE volunteer_id = %s", (volunteer["id"],))
    page = client.get("/shifts").data
    assert b"Signed up" in page


# ---------- rule 1: clearance ----------

def test_not_cleared_refused(client, school):
    volunteer = make_user("volunteer", status="active")
    make_clearance(volunteer["id"], "background_check")
    shift = make_shift(school["id"])
    resp = sign_up(client, volunteer, shift)
    assert resp.status_code == 400
    assert b"requires a tb test clearance" in resp.data
    assert signup_of(volunteer, shift) is None


def test_clearance_expiring_before_shift_date_refused(client, school):
    shift = make_shift(school["id"])  # 30 days ahead
    volunteer = cleared_volunteer(expires_on=future(10))
    resp = sign_up(client, volunteer, shift)
    assert resp.status_code == 400
    assert signup_of(volunteer, shift) is None


def test_pending_volunteer_refused(client):
    open_school = make_school(required=[])
    shift = make_shift(open_school["id"])
    volunteer = make_user("volunteer")  # pending
    resp = sign_up(client, volunteer, shift)
    assert resp.status_code == 400
    assert b"pending" in resp.data
    assert signup_of(volunteer, shift) is None


def test_volunteer_whose_only_clearance_expired_yesterday_is_pending(client):
    """Status is derived from unexpired clearances, not the stored column.
    The school requires nothing, so only the derived status can block them."""
    open_school = make_school(required=[])
    shift = make_shift(open_school["id"])
    volunteer = cleared_volunteer()  # stored users.status is 'active'
    run_sql("UPDATE clearances SET expires_on = (now() AT TIME ZONE 'America/Los_Angeles')::date - 1 "
            "WHERE volunteer_id = %s", (volunteer["id"],))
    assert one("SELECT status FROM users WHERE id = %s", (volunteer["id"],))["status"] == "active"

    login_as(client, volunteer["id"])
    page = client.get("/shifts")
    assert f"/shifts/{shift['id']}/signup".encode() not in page.data
    assert b"pending" in page.data

    resp = sign_up(client, volunteer, shift)
    assert resp.status_code == 400
    assert b"pending" in resp.data
    assert signup_of(volunteer, shift) is None


# ---------- rule 2: capacity and waitlist ----------

def test_third_volunteer_on_two_person_shift_is_waitlisted(client, school):
    shift = make_shift(school["id"], capacity=2)
    a, b, c = cleared_volunteer(), cleared_volunteer(), cleared_volunteer()
    for v in (a, b):
        assert sign_up(client, v, shift).status_code == 302
    assert shift_status(shift) == "full"
    resp = sign_up(client, c, shift)
    assert resp.status_code == 302
    assert [status_of(v, shift) for v in (a, b, c)] == ["confirmed", "confirmed", "waitlisted"]


def test_cannot_sign_up_twice(client, school):
    shift = make_shift(school["id"])
    volunteer = cleared_volunteer()
    sign_up(client, volunteer, shift)
    resp = sign_up(client, volunteer, shift)
    assert resp.status_code == 400
    assert b"already confirmed" in resp.data


# ---------- rule 3: overlap ----------

def test_overlapping_shifts_second_refused(client, school):
    other_school = make_school(required=["tb_test"])
    first = make_shift(school["id"], start_in=timedelta(days=5), hours=2)
    second = make_shift(other_school["id"], start_in=timedelta(days=5, hours=1), hours=2)
    volunteer = cleared_volunteer()
    assert sign_up(client, volunteer, first).status_code == 302
    resp = sign_up(client, volunteer, second)
    assert resp.status_code == 400
    assert b"overlaps your shift" in resp.data
    assert signup_of(volunteer, second) is None


def test_overlap_with_waitlisted_signup_also_refused(client, school):
    first = make_shift(school["id"], start_in=timedelta(days=5), capacity=1)
    make_signup(first["id"], cleared_volunteer()["id"])  # fills it
    second = make_shift(school["id"], start_in=timedelta(days=5, hours=1))
    volunteer = cleared_volunteer()
    sign_up(client, volunteer, first)
    assert status_of(volunteer, first) == "waitlisted"
    assert sign_up(client, volunteer, second).status_code == 400


def test_back_to_back_shifts_allowed(client, school):
    first = make_shift(school["id"], start_in=timedelta(days=5), hours=2)
    second = make_shift(school["id"], hours=2)
    second = place_shift_after(second, first, 0)
    volunteer = cleared_volunteer()
    assert sign_up(client, volunteer, first).status_code == 302
    assert sign_up(client, volunteer, second).status_code == 302
    assert status_of(volunteer, second) == "confirmed"


@pytest.mark.parametrize(("gap_minutes", "expected_status"), [
    (0, 400),
    (29, 400),
    (30, 302),
    (45, 302),
])
def test_different_school_travel_buffer(client, school, gap_minutes, expected_status):
    other_school = make_school(required=["tb_test"])
    first = make_shift(school["id"], start_in=timedelta(days=5), hours=2)
    second = make_shift(other_school["id"], hours=2)
    second = place_shift_after(second, first, gap_minutes)
    assert (second["start_at"] - first["end_at"]).total_seconds() == gap_minutes * 60
    volunteer = cleared_volunteer()
    assert sign_up(client, volunteer, first).status_code == 302

    response = sign_up(client, volunteer, second)
    assert response.status_code == expected_status
    if expected_status == 400:
        assert b"Insufficient travel time between shifts." in response.data
        assert b"requires at least 30 minutes of travel time" in response.data
        assert signup_of(volunteer, second) is None
    else:
        assert status_of(volunteer, second) == "confirmed"


def test_insufficient_travel_time_before_existing_shift_is_rejected(client, school):
    other_school = make_school(required=["tb_test"])
    requested = make_shift(school["id"], start_in=timedelta(days=5), hours=2)
    existing = make_shift(other_school["id"], hours=2)
    existing = place_shift_after(existing, requested, 15)
    volunteer = cleared_volunteer()
    assert sign_up(client, volunteer, existing).status_code == 302

    response = sign_up(client, volunteer, requested)
    assert response.status_code == 400
    assert b"Insufficient travel time between shifts." in response.data
    assert b"requires at least 30 minutes of travel time" in response.data
    assert signup_of(volunteer, requested) is None


@pytest.mark.parametrize(("existing_first", "buffer_minutes"), [(True, 30), (False, 45)])
def test_travel_buffer_error_identifies_conflicting_shift(
        client, school, monkeypatch, existing_first, buffer_minutes):
    monkeypatch.setitem(client.application.config, "TRAVEL_BUFFER_MINUTES", buffer_minutes)
    other_school = make_school(required=["tb_test"])
    existing = make_shift(school["id"])
    requested = make_shift(other_school["id"])
    if existing_first:
        requested = place_shift_after(requested, existing, 15)
    else:
        existing = place_shift_after(existing, requested, 15)
    volunteer = cleared_volunteer()
    assert sign_up(client, volunteer, existing).status_code == 302

    response = sign_up(client, volunteer, requested)

    la = ZoneInfo("America/Los_Angeles")
    starts = existing["start_at"].astimezone(la).strftime("%b %d, %H:%M")
    ends = existing["end_at"].astimezone(la).strftime("%H:%M")
    message = (
        f"Insufficient travel time between shifts. Your shift at {school['name']} "
        f"({starts}–{ends}) requires at least {buffer_minutes} "
        "minutes of travel time between shifts at different schools."
    )
    assert response.status_code == 400
    assert message.encode() in response.data
    assert signup_of(volunteer, requested) is None


def test_travel_buffer_ignores_cancelled_signup(client, school):
    other_school = make_school(required=["tb_test"])
    existing = make_shift(school["id"], start_in=timedelta(days=5), hours=2)
    requested = make_shift(other_school["id"], start_in=timedelta(days=5, hours=2))
    volunteer = cleared_volunteer()
    make_signup(existing["id"], volunteer["id"], status="cancelled")

    assert sign_up(client, volunteer, requested).status_code == 302
    assert status_of(volunteer, requested) == "confirmed"


def test_travel_buffer_ignores_cancelled_shift(client, school):
    other_school = make_school(required=["tb_test"])
    existing = make_shift(school["id"], status="cancelled",
                          start_in=timedelta(days=5), hours=2)
    requested = make_shift(other_school["id"], start_in=timedelta(days=5, hours=2))
    volunteer = cleared_volunteer()
    make_signup(existing["id"], volunteer["id"])

    assert sign_up(client, volunteer, requested).status_code == 302
    assert status_of(volunteer, requested) == "confirmed"


def test_waitlist_promotion_skips_travel_buffer_conflict(client, school):
    other_school = make_school(required=["tb_test"])
    shift = make_shift(school["id"], start_in=timedelta(days=5), capacity=1)
    holder, waiter = cleared_volunteer(), cleared_volunteer()
    assert sign_up(client, holder, shift).status_code == 302
    assert sign_up(client, waiter, shift).status_code == 302

    nearby = make_shift(other_school["id"],
                        start_in=timedelta(days=5, hours=2, minutes=15))
    make_signup(nearby["id"], waiter["id"])
    assert cancel(client, holder, signup_of(holder, shift)).status_code == 302

    assert status_of(waiter, shift) == "waitlisted"
    assert shift_status(shift) == "open"


def test_waitlisted_commitment_at_another_school_blocks_signup(client, school):
    other_school = make_school(required=["tb_test"])
    holder, waiter = cleared_volunteer(), cleared_volunteer()
    existing = make_shift(other_school["id"], capacity=1)
    assert sign_up(client, holder, existing).status_code == 302
    assert sign_up(client, waiter, existing).status_code == 302
    assert status_of(waiter, existing) == "waitlisted"

    requested = make_shift(school["id"], hours=2)
    requested = place_shift_after(requested, existing, 15)
    response = sign_up(client, waiter, requested)

    assert response.status_code == 400
    assert b"Insufficient travel time between shifts." in response.data
    assert signup_of(waiter, requested) is None


def test_configured_travel_buffer_uses_new_duration(client, school, monkeypatch):
    monkeypatch.setitem(client.application.config, "TRAVEL_BUFFER_MINUTES", 45)
    other_school = make_school(required=["tb_test"])
    first = make_shift(school["id"], start_in=timedelta(days=5), hours=2)
    too_close = place_shift_after(make_shift(other_school["id"], hours=2), first, 44)
    just_enough = place_shift_after(make_shift(other_school["id"], hours=2), first, 45)
    assert (too_close["start_at"] - first["end_at"]).total_seconds() == 44 * 60
    assert (just_enough["start_at"] - first["end_at"]).total_seconds() == 45 * 60
    rejected_volunteer, accepted_volunteer = cleared_volunteer(), cleared_volunteer()
    assert sign_up(client, rejected_volunteer, first).status_code == 302
    assert sign_up(client, accepted_volunteer, first).status_code == 302

    response = sign_up(client, rejected_volunteer, too_close)
    assert response.status_code == 400
    assert b"Insufficient travel time between shifts." in response.data
    assert b"requires at least 45 minutes of travel time" in response.data
    assert signup_of(rejected_volunteer, too_close) is None
    assert sign_up(client, accepted_volunteer, just_enough).status_code == 302
    assert status_of(accepted_volunteer, just_enough) == "confirmed"


def test_concurrent_signups_cannot_violate_travel_buffer(app, school):
    other_school = make_school(required=["tb_test"])
    first = make_shift(school["id"], start_in=timedelta(days=5), hours=2)
    second = place_shift_after(make_shift(other_school["id"], hours=2), first, 15)
    volunteer = cleared_volunteer()
    barrier = threading.Barrier(2)
    results = []

    def go(shift):
        client = new_client(app)
        login_as(client, volunteer["id"])
        barrier.wait()
        results.append(client.post(f"/shifts/{shift['id']}/signup").status_code)

    threads = [threading.Thread(target=go, args=(shift,)) for shift in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert all(not thread.is_alive() for thread in threads)
    assert sorted(results) == [302, 400]
    signups = run_sql(
        "SELECT shift_id, status FROM signups WHERE volunteer_id = %s AND shift_id IN (%s, %s)",
        (volunteer["id"], first["id"], second["id"]),
    )
    assert len(signups) == 1
    assert signups[0]["status"] == "confirmed"


# ---------- rule 5: waitlist promotion ----------

def test_cancel_promotes_first_waitlisted(client, school):
    shift = make_shift(school["id"], capacity=1)
    a, b, c = cleared_volunteer(), cleared_volunteer(), cleared_volunteer()
    for v in (a, b, c):
        sign_up(client, v, shift)
    assert cancel(client, a, signup_of(a, shift)).status_code == 302
    assert [status_of(v, shift) for v in (a, b, c)] == ["cancelled", "confirmed", "waitlisted"]
    assert shift_status(shift) == "full"


def test_ineligible_first_waitlisted_is_skipped_and_keeps_place(client, school):
    shift = make_shift(school["id"], start_in=timedelta(days=5), capacity=1)
    holder, first, second = cleared_volunteer(), cleared_volunteer(), cleared_volunteer()
    for v in (holder, first, second):
        sign_up(client, v, shift)
    # Since joining the waitlist, `first` got a confirmed place on an
    # overlapping shift (inserted directly, as if by a later change).
    clash = make_shift(school["id"], start_in=timedelta(days=5, minutes=30))
    make_signup(clash["id"], first["id"])
    first_joined = signup_of(first, shift)["created_at"]

    cancel(client, holder, signup_of(holder, shift))
    assert status_of(second, shift) == "confirmed"
    assert status_of(first, shift) == "waitlisted"
    assert signup_of(first, shift)["created_at"] == first_joined  # place kept


def test_promotion_follows_join_order(client, school):
    shift = make_shift(school["id"], capacity=1)
    holder = cleared_volunteer()
    waiters = [cleared_volunteer() for _ in range(3)]
    for v in [holder] + waiters:
        sign_up(client, v, shift)

    current = holder
    for expected in waiters:
        cancel(client, current, signup_of(current, shift))
        assert status_of(expected, shift) == "confirmed"
        current = expected


def test_no_eligible_waitlisted_leaves_spot_open(client, school):
    shift = make_shift(school["id"], capacity=1)
    holder, waiter = cleared_volunteer(), cleared_volunteer()
    sign_up(client, holder, shift)
    sign_up(client, waiter, shift)
    run_sql("DELETE FROM clearances WHERE volunteer_id = %s", (waiter["id"],))  # no longer cleared
    cancel(client, holder, signup_of(holder, shift))
    assert status_of(waiter, shift) == "waitlisted"
    assert shift_status(shift) == "open"


def test_coordinator_remove_promotes_next(client, school):
    shift = make_shift(school["id"], capacity=1)
    holder, waiter = cleared_volunteer(), cleared_volunteer()
    sign_up(client, holder, shift)
    sign_up(client, waiter, shift)
    login_as(client, coordinator_id())
    resp = client.post(f"/signups/{signup_of(holder, shift)['id']}/remove")
    assert resp.status_code == 302
    assert status_of(holder, shift) == "cancelled"
    assert status_of(waiter, shift) == "confirmed"


# ---------- rule 11: rejoin ----------

def test_cancel_then_rejoin_goes_to_the_back(client, school):
    shift = make_shift(school["id"], capacity=1)
    holder, a, b = cleared_volunteer(), cleared_volunteer(), cleared_volunteer()
    for v in (holder, a, b):
        sign_up(client, v, shift)
    original = signup_of(a, shift)

    cancel(client, a, original)
    assert sign_up(client, a, shift).status_code == 302
    rejoined = signup_of(a, shift)
    assert rejoined["id"] == original["id"]               # same row reused
    assert rejoined["created_at"] > original["created_at"]
    assert rejoined["status"] == "waitlisted"

    # b joined after a originally, but is now ahead of a.
    cancel(client, holder, signup_of(holder, shift))
    assert status_of(b, shift) == "confirmed"
    assert status_of(a, shift) == "waitlisted"


# ---------- rule 7: late cancel ----------

def test_late_cancel_recorded_within_24_hours(client, school):
    shift = make_shift(school["id"], start_in=timedelta(hours=10))
    volunteer = cleared_volunteer()
    sign_up(client, volunteer, shift)
    resp = cancel(client, volunteer, signup_of(volunteer, shift))
    assert resp.status_code == 302
    (strike,) = strikes_for(volunteer)
    assert strike["reason"] == "late_cancel"
    assert strike["signup_id"] == signup_of(volunteer, shift)["id"]


def test_cancel_more_than_24_hours_ahead_is_not_late(client, school):
    shift = make_shift(school["id"], start_in=timedelta(hours=30))
    volunteer = cleared_volunteer()
    sign_up(client, volunteer, shift)
    cancel(client, volunteer, signup_of(volunteer, shift))
    assert strikes_for(volunteer) == []


def test_cancelling_waitlist_place_is_not_late(client, school):
    shift = make_shift(school["id"], start_in=timedelta(hours=10), capacity=1)
    holder, waiter = cleared_volunteer(), cleared_volunteer()
    sign_up(client, holder, shift)
    sign_up(client, waiter, shift)
    cancel(client, waiter, signup_of(waiter, shift))
    assert strikes_for(waiter) == []


def test_coordinator_removal_is_not_late_cancel(client, school):
    shift = make_shift(school["id"], start_in=timedelta(hours=10))
    volunteer = cleared_volunteer()
    sign_up(client, volunteer, shift)
    login_as(client, coordinator_id())
    client.post(f"/signups/{signup_of(volunteer, shift)['id']}/remove")
    assert strikes_for(volunteer) == []


# ---------- rule 12 and started shifts ----------

def test_waitlist_expires_when_shift_starts(client, school):
    shift = make_shift(school["id"], capacity=1)
    holder, waiter = cleared_volunteer(), cleared_volunteer()
    sign_up(client, holder, shift)
    sign_up(client, waiter, shift)
    run_sql("UPDATE shifts SET start_at = now() - interval '5 minutes', end_at = now() + interval '1 hour' "
            "WHERE id = %s", (shift["id"],))
    login_as(client, waiter["id"])
    client.get("/shifts")
    assert status_of(waiter, shift) == "cancelled"
    assert status_of(holder, shift) == "confirmed"


def test_cannot_sign_up_for_started_or_cancelled_shift(client, school):
    started = make_shift(school["id"], start_in=timedelta(minutes=-10))
    cancelled = make_shift(school["id"], status="cancelled")
    volunteer = cleared_volunteer()
    resp = sign_up(client, volunteer, started)
    assert resp.status_code == 400 and b"already started" in resp.data
    resp = sign_up(client, volunteer, cancelled)
    assert resp.status_code == 400 and b"isn&#39;t taking sign-ups" in resp.data
    assert signup_of(volunteer, started) is None and signup_of(volunteer, cancelled) is None


def test_volunteer_cannot_cancel_after_shift_started(client, school):
    shift = make_shift(school["id"], start_in=timedelta(minutes=-10))
    volunteer = cleared_volunteer()
    signup = make_signup(shift["id"], volunteer["id"])
    resp = cancel(client, volunteer, signup)
    assert resp.status_code == 400
    assert b"already started" in resp.data
    assert status_of(volunteer, shift) == "confirmed"
    assert strikes_for(volunteer) == []

    # The coordinator can still remove them.
    login_as(client, coordinator_id())
    assert client.post(f"/signups/{signup['id']}/remove").status_code == 302
    assert status_of(volunteer, shift) == "cancelled"


def test_cancelling_shift_cancels_its_signups(client, school):
    shift = make_shift(school["id"], capacity=1)
    holder, waiter = cleared_volunteer(), cleared_volunteer()
    sign_up(client, holder, shift)
    sign_up(client, waiter, shift)
    login_as(client, coordinator_id())
    assert client.post(f"/shifts/{shift['id']}/cancel").status_code == 302
    assert status_of(holder, shift) == "cancelled" and status_of(waiter, shift) == "cancelled"


# ---------- permissions ----------

def test_volunteer_cannot_cancel_someone_elses_signup(client, school):
    shift = make_shift(school["id"])
    owner, other = cleared_volunteer(), cleared_volunteer()
    sign_up(client, owner, shift)
    resp = cancel(client, other, signup_of(owner, shift))
    assert resp.status_code == 403
    assert status_of(owner, shift) == "confirmed"


def test_teacher_cannot_sign_up(client, school):
    shift = make_shift(school["id"])
    teacher = make_user("teacher", school_id=school["id"])
    login_as(client, teacher["id"])
    before = counts()
    assert client.post(f"/shifts/{shift['id']}/signup").status_code == 403
    assert client.get("/shifts").status_code == 403
    assert client.get("/my-signups").status_code == 403
    assert counts() == before


def test_volunteer_cannot_see_shift_page_or_remove(client, school):
    shift = make_shift(school["id"])
    owner = cleared_volunteer()
    signup = make_signup(shift["id"], owner["id"])
    login_as(client, cleared_volunteer()["id"])
    before = counts()
    assert client.get(f"/shifts/{shift['id']}").status_code == 403
    assert client.post(f"/signups/{signup['id']}/remove").status_code == 403
    assert counts() == before


def test_teacher_sees_own_school_signups_read_only(client, school):
    shift = make_shift(school["id"], capacity=1)
    holder, waiter = cleared_volunteer(), cleared_volunteer()
    make_signup(shift["id"], holder["id"])
    make_signup(shift["id"], waiter["id"], status="waitlisted")
    login_as(client, make_user("teacher", school_id=school["id"])["id"])
    page = client.get(f"/shifts/{shift['id']}")
    assert page.status_code == 200
    # "Volunteer #<id>" (no display name is set), never the email or its prefix.
    for v in (holder, waiter):
        assert f"Volunteer #{v['id']}".encode() in page.data
        assert v["email"].split("@")[0].encode() not in page.data
    assert b"/remove" not in page.data  # read-only


def test_teacher_at_other_school_gets_403(client, school):
    shift = make_shift(school["id"])
    other_school = make_school()
    login_as(client, make_user("teacher", school_id=other_school["id"])["id"])
    assert client.get(f"/shifts/{shift['id']}").status_code == 403


def test_coordinator_sees_waitlist_in_order(client, school):
    shift = make_shift(school["id"], capacity=1)
    holder = cleared_volunteer()
    waiters = [cleared_volunteer() for _ in range(2)]
    for v in [holder] + waiters:
        sign_up(client, v, shift)
    login_as(client, coordinator_id())
    page = client.get(f"/shifts/{shift['id']}").data
    assert page.index(waiters[0]["email"].encode()) < page.index(waiters[1]["email"].encode())


# ---------- concurrency ----------

@pytest.mark.parametrize("attempt", range(3))
def test_two_signups_for_last_spot_at_once(app, school, attempt):
    shift = make_shift(school["id"], capacity=1)
    volunteers = [cleared_volunteer(), cleared_volunteer()]
    barrier = threading.Barrier(2)
    results = []

    def go(volunteer):
        client = new_client(app)
        login_as(client, volunteer["id"])
        barrier.wait()  # both threads send their request at the same moment
        results.append(client.post(f"/shifts/{shift['id']}/signup").status_code)

    threads = [threading.Thread(target=go, args=(v,)) for v in volunteers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert results == [302, 302]
    statuses = sorted(status_of(v, shift) for v in volunteers)
    assert statuses == ["confirmed", "waitlisted"]
    confirmed = one("SELECT count(*) AS n FROM signups WHERE shift_id = %s AND status = 'confirmed'",
                    (shift["id"],))["n"]
    assert confirmed == 1  # never over capacity
    assert shift_status(shift) == "full"


def test_signup_waits_for_the_shift_lock(app, school):
    """Proves sign-up really uses SELECT ... FOR UPDATE: while another
    transaction holds the shift's lock, the sign-up waits."""
    import os
    shift = make_shift(school["id"], capacity=1)
    volunteer = cleared_volunteer()
    holder = psycopg.connect(os.environ["DATABASE_URL"])  # not autocommit: keeps the lock
    holder.execute("SELECT id FROM shifts WHERE id = %s FOR UPDATE", (shift["id"],))

    result = {}

    def go():
        client = new_client(app)
        login_as(client, volunteer["id"])
        result["status"] = client.post(f"/shifts/{shift['id']}/signup").status_code

    thread = threading.Thread(target=go)
    thread.start()
    try:
        # Wait until some backend is blocked waiting for a lock (our sign-up).
        deadline = time.time() + 30
        waiting = 0
        while time.time() < deadline and not waiting:
            waiting = one("SELECT count(*) AS n FROM pg_stat_activity "
                          "WHERE wait_event_type = 'Lock' AND datname = current_database()")["n"]
            if not waiting:
                time.sleep(0.5)
        assert waiting, "the sign-up never waited for the shift lock"
        assert thread.is_alive()
        assert signup_of(volunteer, shift) is None
    finally:
        holder.rollback()  # release the lock
        holder.close()
    thread.join(timeout=30)
    assert result["status"] == 302
    assert status_of(volunteer, shift) == "confirmed"


# ---------- route-level 403 sweep ----------

def test_teacher_gets_403_on_every_volunteer_route(app, client, school):
    """Teachers can view /shifts/<id> for their school, but every volunteer
    action is forbidden."""
    shift = make_shift(school["id"])
    signup = make_signup(shift["id"], cleared_volunteer()["id"])
    login_as(client, make_user("teacher", school_id=school["id"])["id"])
    before = counts()
    for method, url in [("GET", "/shifts"), ("GET", "/my-signups"),
                        ("POST", f"/shifts/{shift['id']}/signup"),
                        ("POST", f"/signups/{signup['id']}/cancel"),
                        ("POST", f"/signups/{signup['id']}/remove")]:
        assert client.open(url, method=method).status_code == 403, url
    assert counts() == before
