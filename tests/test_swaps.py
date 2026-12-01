"""Volunteer swap requests and coordinator approval."""
import threading

import psycopg
import pytest

from volunteerconnect import attendance_rules, create_app, db
from tests.helpers import (
    coordinator_id,
    login_as,
    make_clearance,
    make_school,
    make_shift,
    make_signup,
    make_user,
    one,
    run_sql,
)
from volunteerconnect import swaps
from volunteerconnect import signup_rules as rules

pytestmark = pytest.mark.usefixtures("cleanup_test_data")


@pytest.fixture
def csrf_client():
    app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": True})
    client = app.test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    return client


def new_swap_pair():
    school_a = make_school(required=["tb_test"])
    school_b = make_school(required=["tb_test"])
    requester = make_user("volunteer", status="active", display_name="Swap Requester")
    recipient = make_user("volunteer", status="active", display_name="Swap Recipient")
    make_clearance(requester["id"])
    make_clearance(recipient["id"])
    shift_a = make_shift(school_a["id"])
    shift_b = make_shift(school_b["id"])
    source = make_signup(shift_a["id"], requester["id"])
    target = make_signup(shift_b["id"], recipient["id"])
    return requester, recipient, source, target, shift_a, shift_b


def post_request(client, requester, source, target):
    login_as(client, requester["id"])
    return client.post(
        f"/swaps/request/{source['id']}",
        data={"target_signup_id": str(target["id"])},
    )


def create_pending_request(client, requester, source, target):
    response = post_request(client, requester, source, target)
    assert response.status_code == 302
    return one(
        """SELECT * FROM swap_requests
           WHERE from_signup_id = %s AND to_signup_id = %s
           ORDER BY id DESC LIMIT 1""",
        (source["id"], target["id"]),
    )


def accept_request(client, recipient, request):
    login_as(client, recipient["id"])
    return client.post(f"/swaps/{request['id']}/accept")


def test_request_binds_exact_target_and_volunteer_views_hide_emails(client):
    requester, recipient, source, target, _, _ = new_swap_pair()

    response = post_request(client, requester, source, target)

    assert response.status_code == 302
    request = one(
        "SELECT to_signup_id, status FROM swap_requests WHERE from_signup_id = %s",
        (source["id"],),
    )
    assert request == {"to_signup_id": target["id"], "status": "pending_recipient"}

    login_as(client, requester["id"])
    page = client.get("/swaps")
    assert b"Swap Recipient" in page.data
    assert recipient["email"].encode() not in page.data
    selection_page = client.get(f"/swaps/request/{source['id']}")
    assert selection_page.status_code == 200
    assert recipient["email"].encode() not in selection_page.data


def test_only_bound_target_owner_can_accept_or_decline(client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    request = create_pending_request(client, requester, source, target)

    login_as(client, requester["id"])
    assert client.post(f"/swaps/{request['id']}/accept").status_code == 403
    outsider = make_user("volunteer", status="active")
    login_as(client, outsider["id"])
    assert client.post(f"/swaps/{request['id']}/decline").status_code == 403

    response = accept_request(client, recipient, request)
    assert response.status_code == 302
    assert one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))["status"] == "pending_coordinator"


def test_unbound_recipient_cannot_be_staled_by_an_unrelated_volunteer(client):
    requester, _, source, target, _, _ = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    run_sql("UPDATE swap_requests SET to_signup_id = NULL WHERE id = %s", (request["id"],))
    outsider = make_user("volunteer")
    login_as(client, outsider["id"])

    assert client.post(f"/swaps/{request['id']}/accept").status_code == 403
    assert one("SELECT status FROM swap_requests WHERE id = %s",
               (request["id"],))["status"] == "pending_recipient"


def test_volunteer_cannot_start_request_from_another_volunteers_signup(client):
    requester, recipient, source, target, _, _ = new_swap_pair()

    login_as(client, recipient["id"])
    response = client.get(f"/swaps/request/{source['id']}")

    assert response.status_code == 403


@pytest.mark.parametrize("restriction", ["inactive", "missing", "expires_before_shift"])
def test_target_options_hide_assignments_without_required_clearance(client, restriction):
    requester, recipient, source, target, _, shift_b = new_swap_pair()
    if restriction == "inactive":
        run_sql("DELETE FROM clearances WHERE volunteer_id = %s", (requester["id"],))
    elif restriction == "missing":
        run_sql("UPDATE schools SET required_clearances = %s WHERE id = %s",
                (["tb_test", "background_check"], shift_b["school_id"]))
    else:
        run_sql(
            """UPDATE clearances SET expires_on = (now() AT TIME ZONE 'America/Los_Angeles')::date + 1
               WHERE volunteer_id = %s""",
            (requester["id"],),
        )

    login_as(client, requester["id"])
    response = client.get(f"/swaps/request/{source['id']}")

    assert response.status_code == 200
    assert b"Swap Recipient" not in response.data
    assert recipient["email"].encode() not in response.data
    assert client.post(f"/swaps/request/{source['id']}",
                       data={"target_signup_id": str(target["id"])}).status_code == 200
    assert one("SELECT count(*) AS n FROM swap_requests WHERE from_signup_id = %s",
               (source["id"],))["n"] == 0


def test_teacher_cannot_mark_assignment_moved_to_another_school(client, monkeypatch):
    requester, _, source, _, shift_a, shift_b = new_swap_pair()
    run_sql(
        "UPDATE shifts SET start_at = now() - interval '1 hour' WHERE id = ANY(%s)",
        ([shift_a["id"], shift_b["id"]],),
    )
    teacher = make_user("teacher", school_id=shift_a["school_id"])
    original_mark = attendance_rules.mark

    def move_before_mark(cur, signup_id, outcome, **kwargs):
        run_sql("UPDATE signups SET shift_id = %s WHERE id = %s",
                (shift_b["id"], signup_id))
        return original_mark(cur, signup_id, outcome, **kwargs)

    monkeypatch.setattr(attendance_rules, "mark", move_before_mark)
    login_as(client, teacher["id"])
    response = client.post(f"/signups/{source['id']}/attendance", data={"outcome": "no_show"})

    assert response.status_code == 403
    assert one("SELECT status FROM signups WHERE id = %s", (source["id"],))["status"] == "confirmed"
    assert one("SELECT count(*) AS n FROM strikes WHERE volunteer_id = %s",
               (requester["id"],))["n"] == 0


def test_request_rejects_assignment_moved_before_shift_lock(app, monkeypatch):
    requester, _, source, target, _, _ = new_swap_pair()
    destination = make_shift(make_school(required=["tb_test"])["id"])
    original_lock = swaps._lock_ids
    moved = []

    def move_before_lock(cur, table, ids):
        if table == "shifts" and not moved:
            run_sql("UPDATE signups SET shift_id = %s WHERE id = %s",
                    (destination["id"], source["id"]))
            moved.append(True)
        return original_lock(cur, table, ids)

    monkeypatch.setattr(swaps, "_lock_ids", move_before_lock)
    with app.app_context(), pytest.raises(swaps.SwapConflict, match="assignment changed"):
        swaps.create_swap_request(source["id"], target["id"], requester["id"])
    assert one("SELECT count(*) AS n FROM swap_requests WHERE from_signup_id = %s",
               (source["id"],))["n"] == 0
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE signup_id = ANY(%s)",
               ([source["id"], target["id"]],))["n"] == 0


@pytest.mark.parametrize("action", ["create", "accept", "approve"])
def test_swap_cutoff_uses_wall_clock_after_locks(app, client, monkeypatch, action):
    requester, recipient, source, target, shift_a, _ = new_swap_pair()
    request = None
    if action != "create":
        request = create_pending_request(client, requester, source, target)
        if action == "approve":
            assert accept_request(client, recipient, request).status_code == 302
    original_lock = swaps._lock_ids
    crossed = []

    def cross_cutoff(cur, table, ids):
        result = original_lock(cur, table, ids)
        if table == "users" and not crossed:
            cur.execute(
                """UPDATE shifts SET start_at = now() + (clock_timestamp() - now()) / 2
                   WHERE id = %s RETURNING start_at > now() AS after_transaction_start,
                   start_at < clock_timestamp() AS already_started""",
                (shift_a["id"],),
            )
            crossed.append(cur.fetchone())
        return result

    monkeypatch.setattr(swaps, "_lock_ids", cross_cutoff)
    with app.app_context():
        if action == "create":
            with pytest.raises(swaps.SwapConflict, match="future shifts"):
                swaps.create_swap_request(source["id"], target["id"], requester["id"])
        elif action == "accept":
            assert swaps._respond(request["id"], recipient["id"], "accept") == "stale"
        else:
            assert swaps.coordinator_approve(request["id"], coordinator_id()) == "stale"

    assert crossed == [{"after_transaction_start": True, "already_started": True}]
    assert one("SELECT shift_id FROM signups WHERE id = %s", (source["id"],))["shift_id"] == shift_a["id"]


def test_recipient_can_decline_and_withdraw_consent(client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    request = create_pending_request(client, requester, source, target)

    login_as(client, recipient["id"])
    assert client.post(f"/swaps/{request['id']}/decline").status_code == 302
    assert one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))["status"] == "declined"
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 0

    request = create_pending_request(client, requester, source, target)
    assert accept_request(client, recipient, request).status_code == 302
    assert client.post(f"/swaps/{request['id']}/consent/withdraw").status_code == 302
    assert one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))["status"] == "declined"


def test_requester_can_withdraw_before_coordinator_decision(client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    request = create_pending_request(client, requester, source, target)

    login_as(client, requester["id"])
    response = client.post(f"/swaps/{request['id']}/withdraw")

    assert response.status_code == 302
    assert one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))["status"] == "withdrawn"
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 0


def test_teacher_cannot_access_swap_routes(client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    teacher = make_user("teacher", school_id=make_school()["id"])
    login_as(client, teacher["id"])

    assert client.get("/swaps").status_code == 403
    assert client.get("/swaps/coordinator").status_code == 403
    assert client.post(f"/swaps/{request['id']}/accept").status_code == 403


def test_unauthenticated_and_volunteer_users_cannot_access_coordinator_actions(client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    with client.session_transaction() as session:
        session.clear()

    assert client.get("/swaps").status_code == 302
    assert client.get("/swaps/coordinator").status_code == 302
    assert client.post(f"/swaps/{request['id']}/coordinator/approve").status_code == 302

    login_as(client, requester["id"])
    assert client.get("/swaps/coordinator").status_code == 403
    assert client.post(f"/swaps/{request['id']}/coordinator/reject",
                       data={"reason": "Not authorized."}).status_code == 403


@pytest.mark.parametrize("path,data", [
    ("/swaps/request/1", {"target_signup_id": "1"}),
    ("/swaps/1/accept", {}),
    ("/swaps/1/decline", {}),
    ("/swaps/1/withdraw", {}),
    ("/swaps/1/consent/withdraw", {}),
    ("/swaps/cleanup", {}),
    ("/swaps/1/coordinator/approve", {}),
    ("/swaps/1/coordinator/reject", {"reason": "No token."}),
])
def test_csrf_is_required_for_swap_mutations(csrf_client, path, data):
    response = csrf_client.post(path, data=data)

    assert response.status_code == 400


def test_coordinator_rejection_requires_reason_and_releases_assignments(client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    accept_request(client, recipient, request)
    login_as(client, coordinator_id())

    assert client.post(f"/swaps/{request['id']}/coordinator/reject", data={}).status_code == 400
    response = client.post(
        f"/swaps/{request['id']}/coordinator/reject",
        data={"reason": "The requested schedule cannot be approved."},
    )
    assert response.status_code == 302
    saved = one("SELECT status, rejection_reason FROM swap_requests WHERE id = %s",
                (request["id"],))
    assert saved["status"] == "rejected"
    assert saved["rejection_reason"] == "The requested schedule cannot be approved."
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 0


def test_unavailable_validators_preserve_pending_request_and_reservations(client, monkeypatch):
    requester, recipient, source, target, shift_a, shift_b = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    accept_request(client, recipient, request)
    monkeypatch.setattr(swaps.rules, "check_travel_buffer", None)
    login_as(client, coordinator_id())

    response = client.post(f"/swaps/{request['id']}/coordinator/approve")

    assert response.status_code == 302
    assert one("SELECT shift_id FROM signups WHERE id = %s", (source["id"],))["shift_id"] == shift_a["id"]
    assert one("SELECT shift_id FROM signups WHERE id = %s", (target["id"],))["shift_id"] == shift_b["id"]
    assert one("SELECT status FROM swap_requests WHERE id = %s",
               (request["id"],))["status"] == "pending_coordinator"
    assert one("SELECT recipient_responded_at FROM swap_requests WHERE id = %s",
               (request["id"],))["recipient_responded_at"] is not None
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 2


def test_approval_exchange_preserves_capacity_status_and_signup_history(client):
    requester, recipient, source, target, shift_a, shift_b = new_swap_pair()
    waitlist_a = make_signup(source["shift_id"], make_user("volunteer")["id"],
                             status="waitlisted")
    waitlist_b = make_signup(target["shift_id"], make_user("volunteer")["id"],
                             status="waitlisted")
    request = create_pending_request(client, requester, source, target)
    accept_request(client, recipient, request)
    before = run_sql(
        """SELECT id, shift_id, status, created_at FROM signups
           WHERE id = ANY(%s) ORDER BY id""",
        ([source["id"], target["id"]],),
    )
    before_waitlist = run_sql(
        """SELECT id, shift_id, status, created_at FROM signups
           WHERE id = ANY(%s) ORDER BY id""",
        ([waitlist_a["id"], waitlist_b["id"]],),
    )
    login_as(client, coordinator_id())

    response = client.post(f"/swaps/{request['id']}/coordinator/approve")

    assert response.status_code == 302
    after = run_sql(
        """SELECT id, shift_id, status, created_at FROM signups
           WHERE id = ANY(%s) ORDER BY id""",
        ([source["id"], target["id"]],),
    )
    assert [(row["id"], row["shift_id"]) for row in after] == [
        (source["id"], shift_b["id"]), (target["id"], shift_a["id"])
    ]
    assert [(row["id"], row["status"], row["created_at"]) for row in after] == [
        (row["id"], row["status"], row["created_at"]) for row in before
    ]
    after_waitlist = run_sql(
        """SELECT id, shift_id, status, created_at FROM signups
           WHERE id = ANY(%s) ORDER BY id""",
        ([waitlist_a["id"], waitlist_b["id"]],),
    )
    assert after_waitlist == before_waitlist
    assert one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))["status"] == "approved"
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 0
    for shift in (shift_a, shift_b):
        assert one(
            "SELECT count(*) AS n FROM signups WHERE shift_id = %s AND status = 'confirmed'",
            (shift["id"],),
        )["n"] == 1


@pytest.mark.parametrize("side", ["requester", "recipient"])
@pytest.mark.parametrize("restriction", ["block", "clearance", "overlap", "travel"])
def test_approval_rechecks_real_eligibility_for_both_volunteers(client, side, restriction):
    requester, recipient, source, target, shift_a, shift_b = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    assert accept_request(client, recipient, request).status_code == 302
    volunteer = requester if side == "requester" else recipient
    destination = shift_b if side == "requester" else shift_a

    if restriction == "block":
        run_sql("UPDATE users SET blocked_until = clock_timestamp() + interval '1 day' WHERE id = %s",
                (volunteer["id"],))
    elif restriction == "clearance":
        run_sql("DELETE FROM clearances WHERE volunteer_id = %s", (volunteer["id"],))
    else:
        other = make_shift(make_school(required=["tb_test"])["id"])
        if restriction == "overlap":
            run_sql(
                """UPDATE shifts extra SET start_at = destination.start_at, end_at = destination.end_at
                   FROM shifts destination WHERE extra.id = %s AND destination.id = %s""",
                (other["id"], destination["id"]),
            )
        else:
            run_sql(
                """UPDATE shifts extra SET start_at = destination.end_at + interval '15 minutes',
                   end_at = destination.end_at + interval '45 minutes'
                   FROM shifts destination WHERE extra.id = %s AND destination.id = %s""",
                (other["id"], destination["id"]),
            )
        make_signup(other["id"], volunteer["id"])

    login_as(client, coordinator_id())
    response = client.post(f"/swaps/{request['id']}/coordinator/approve")

    assert response.status_code == 302
    assert one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))["status"] == "stale"
    assert one("SELECT shift_id FROM signups WHERE id = %s", (source["id"],))["shift_id"] == shift_a["id"]
    assert one("SELECT shift_id FROM signups WHERE id = %s", (target["id"],))["shift_id"] == shift_b["id"]
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 0


def test_approval_rejects_destination_already_over_capacity(client):
    requester, recipient, source, target, shift_a, shift_b = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    assert accept_request(client, recipient, request).status_code == 302
    for _ in range(2):
        make_signup(shift_b["id"], make_user("volunteer")["id"])
    login_as(client, coordinator_id())

    assert client.post(f"/swaps/{request['id']}/coordinator/approve").status_code == 302
    assert one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))["status"] == "stale"
    assert one("SELECT shift_id FROM signups WHERE id = %s", (source["id"],))["shift_id"] == shift_a["id"]
    assert one("SELECT shift_id FROM signups WHERE id = %s", (target["id"],))["shift_id"] == shift_b["id"]


def test_historical_cancelled_destination_signup_is_not_reactivated(client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    old = make_signup(target["shift_id"], requester["id"], status="cancelled")
    strike = run_sql(
        """INSERT INTO strikes (volunteer_id, signup_id, reason)
           VALUES (%s, %s, 'late_cancel') RETURNING id""",
        (requester["id"], old["id"]),
    )[0]
    before = one("SELECT * FROM signups WHERE id = %s", (old["id"],))

    response = post_request(client, requester, source, target)

    assert response.status_code == 200
    after = one("SELECT * FROM signups WHERE id = %s", (old["id"],))
    assert after == before
    assert one("SELECT signup_id FROM strikes WHERE id = %s", (strike["id"],)) == {
        "signup_id": old["id"]
    }
    assert one("SELECT count(*) AS n FROM swap_requests WHERE from_signup_id = %s",
               (source["id"],))["n"] == 0


def test_competing_requests_cannot_reserve_assignment_as_source_or_target(client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    first = create_pending_request(client, requester, source, target)
    other_school = make_school(required=["tb_test"])
    third = make_user("volunteer", status="active")
    make_clearance(third["id"])
    third_shift = make_shift(other_school["id"])
    third_signup = make_signup(third_shift["id"], third["id"])

    response = post_request(client, third, third_signup, source)

    assert response.status_code == 200
    assert one("SELECT count(*) AS n FROM swap_requests WHERE status IN "
               "('pending_recipient', 'pending_coordinator')")["n"] == 1
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (first["id"],))["n"] == 2


def test_simultaneous_competing_requests_reserve_shared_assignment_once(app):
    requester, recipient, source, target, _, _ = new_swap_pair()
    other_school = make_school(required=["tb_test"])
    third = make_user("volunteer", status="active")
    make_clearance(third["id"])
    third_shift = make_shift(other_school["id"])
    third_signup = make_signup(third_shift["id"], third["id"])
    barrier = threading.Barrier(2)
    results = []

    def create(source_id, target_id):
        with app.app_context():
            barrier.wait(timeout=5)
            try:
                results.append(swaps.create_swap_request(source_id, target_id, (
                    requester["id"] if source_id == source["id"] else third["id"]
                )))
            except swaps.SwapConflict:
                results.append("conflict")

    workers = [
        threading.Thread(target=create, args=(source["id"], target["id"])),
        threading.Thread(target=create, args=(third_signup["id"], source["id"])),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)

    assert all(not worker.is_alive() for worker in workers)
    assert sum(result != "conflict" for result in results) == 1
    assert results.count("conflict") == 1
    assert one(
        "SELECT count(*) AS n FROM swap_request_assignments WHERE signup_id = %s",
        (source["id"],),
    )["n"] == 1


def test_cancelled_assignment_marks_request_stale_and_releases_reservation(client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    request = create_pending_request(client, requester, source, target)

    login_as(client, requester["id"])
    response = client.post(f"/signups/{source['id']}/cancel")

    assert response.status_code == 302
    assert one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))["status"] == "stale"
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 0


def test_stale_request_cleanup_does_not_hold_assignments_indefinitely(client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    run_sql("UPDATE signups SET status = 'cancelled' WHERE id = %s", (source["id"],))

    login_as(client, recipient["id"])
    response = client.post("/swaps/cleanup")
    assert response.status_code == 302
    assert one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))["status"] == "stale"
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 0

    third_school = make_school(required=["tb_test"])
    third_volunteer = make_user("volunteer", status="active")
    make_clearance(third_volunteer["id"])
    third_shift = make_shift(third_school["id"])
    third_signup = make_signup(third_shift["id"], third_volunteer["id"])
    replacement = post_request(client, recipient, target, third_signup)
    assert replacement.status_code == 302
    assert one(
        "SELECT to_signup_id FROM swap_requests WHERE from_signup_id = %s",
        (target["id"],),
    )["to_signup_id"] == third_signup["id"]


def test_get_requests_do_not_mutate_stale_requests_or_reservations(client):
    requester, recipient, source, target, _, shift_b = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    assert accept_request(client, recipient, request).status_code == 302
    run_sql("UPDATE shifts SET start_at = now() - interval '1 minute' WHERE id = %s",
            (shift_b["id"],))
    before = one(
        """SELECT sr.status,
                  (SELECT count(*) FROM swap_request_assignments WHERE request_id = sr.id) AS reservations
           FROM swap_requests sr WHERE sr.id = %s""",
        (request["id"],),
    )

    login_as(client, recipient["id"])
    assert client.get("/swaps").status_code == 200
    assert client.get(f"/swaps/request/{source['id']}").status_code == 403
    login_as(client, requester["id"])
    assert client.get(f"/swaps/request/{source['id']}").status_code == 200
    login_as(client, coordinator_id())
    assert client.get("/swaps/coordinator").status_code == 200

    after = one(
        """SELECT sr.status,
                  (SELECT count(*) FROM swap_request_assignments WHERE request_id = sr.id) AS reservations
           FROM swap_requests sr WHERE sr.id = %s""",
        (request["id"],),
    )
    assert after == before == {"status": "pending_coordinator", "reservations": 2}


def test_historical_strike_reference_prevents_swap_without_changing_history(client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    strike = run_sql(
        """INSERT INTO strikes (volunteer_id, signup_id, reason)
           VALUES (%s, %s, 'late_cancel') RETURNING id, signup_id""",
        (requester["id"], source["id"]),
    )[0]
    before = one("SELECT * FROM signups WHERE id = %s", (source["id"],))

    response = post_request(client, requester, source, target)

    assert response.status_code == 200
    assert one("SELECT * FROM signups WHERE id = %s", (source["id"],)) == before
    assert one("SELECT signup_id FROM strikes WHERE id = %s", (strike["id"],)) == {
        "signup_id": source["id"]
    }


def test_started_shift_makes_request_stale_and_releases_assignments(client):
    requester, recipient, source, target, _, shift_b = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    run_sql("UPDATE shifts SET start_at = now() - interval '1 minute' WHERE id = %s",
            (shift_b["id"],))

    login_as(client, recipient["id"])
    assert client.get("/swaps").status_code == 200
    assert one("SELECT status FROM swap_requests WHERE id = %s",
               (request["id"],))["status"] == "pending_recipient"
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 2

    assert client.post("/swaps/cleanup").status_code == 302
    assert one("SELECT status FROM swap_requests WHERE id = %s",
               (request["id"],))["status"] == "stale"
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 0


def test_failed_exchange_rolls_back_both_signup_updates(app, client, monkeypatch):
    requester, recipient, source, target, shift_a, shift_b = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    accept_request(client, recipient, request)
    def fail_release(cur, request_id):
        raise RuntimeError("forced rollback")

    monkeypatch.setattr(swaps, "_release_reservations", fail_release)
    with pytest.raises(RuntimeError, match="forced rollback"):
        with app.app_context():
            swaps.coordinator_approve(request["id"], coordinator_id())

    assert one("SELECT shift_id FROM signups WHERE id = %s", (source["id"],))["shift_id"] == shift_a["id"]
    assert one("SELECT shift_id FROM signups WHERE id = %s", (target["id"],))["shift_id"] == shift_b["id"]
    assert one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))["status"] == "pending_coordinator"
    assert one(
        "SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
        (request["id"],),
    )["n"] == 2


@pytest.mark.parametrize("operation", ["create", "approve"])
def test_swap_transaction_retries_a_deadlock(app, client, monkeypatch, operation):
    requester, recipient, source, target, _, _ = new_swap_pair()
    request = None
    if operation == "approve":
        request = create_pending_request(client, requester, source, target)
        assert accept_request(client, recipient, request).status_code == 302
    original_lock = swaps._lock_ids
    attempts = []

    def fail_once(cur, table, ids):
        if table == "users":
            attempts.append(True)
            if len(attempts) == 1:
                raise psycopg.errors.DeadlockDetected("simulated deadlock")
        return original_lock(cur, table, ids)

    monkeypatch.setattr(swaps, "_lock_ids", fail_once)
    monkeypatch.setattr(db.time, "sleep", lambda delay: None)
    with app.app_context():
        if operation == "create":
            request_id = swaps.create_swap_request(source["id"], target["id"], requester["id"])
            assert one("SELECT status FROM swap_requests WHERE id = %s",
                       (request_id,))["status"] == "pending_recipient"
        else:
            assert swaps.coordinator_approve(request["id"], coordinator_id()) == "approved"
    assert len(attempts) == 2


def test_concurrent_attendance_and_approval_preserve_assignment_history(app, client, monkeypatch):
    requester, recipient, source, target, shift_a, shift_b = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    assert accept_request(client, recipient, request).status_code == 302
    run_sql("UPDATE shifts SET start_at = now() - interval '1 minute' WHERE id = %s",
            (shift_a["id"],))
    coordinator = coordinator_id()
    attendance_locked = threading.Event()
    approval_attempting = threading.Event()
    results = []
    errors = []
    original_lock = swaps._lock_ids

    def observe_approval_lock(cur, table, ids):
        if table == "shifts":
            approval_attempting.set()
        return original_lock(cur, table, ids)

    monkeypatch.setattr(swaps, "_lock_ids", observe_approval_lock)

    def mark_attendance():
        try:
            with app.app_context():
                with db.transaction() as cur:
                    swaps.rules.lock_shift(cur, shift_a["id"])
                    attendance_locked.set()
                    if not approval_attempting.wait(timeout=5):
                        raise TimeoutError("Approval did not attempt the shift lock")
                    attendance_rules.mark(cur, source["id"], "no_show")
                    swaps.mark_stale_for_signup(cur, source["id"])
                results.append("marked")
        except Exception as error:
            errors.append(error)

    def approve():
        try:
            with app.app_context():
                if not attendance_locked.wait(timeout=5):
                    raise TimeoutError("Attendance did not acquire the shift lock")
                try:
                    results.append(swaps.coordinator_approve(request["id"], coordinator))
                except swaps.SwapConflict:
                    results.append("conflict")
        except Exception as error:
            errors.append(error)

    workers = [threading.Thread(target=mark_attendance), threading.Thread(target=approve)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)

    assert all(not worker.is_alive() for worker in workers)
    assert not errors
    assert "marked" in results and any(result in ("stale", "conflict") for result in results)
    assert one("SELECT status, shift_id FROM signups WHERE id = %s", (source["id"],)) == {
        "status": "no_show", "shift_id": shift_a["id"]
    }
    assert one("SELECT shift_id FROM signups WHERE id = %s", (target["id"],))["shift_id"] == shift_b["id"]
    assert one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))["status"] == "stale"
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 0


def test_concurrent_cancellation_and_approval_leave_one_consistent_outcome(app, client):
    requester, recipient, source, target, shift_a, shift_b = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    accept_request(client, recipient, request)
    barrier = threading.Barrier(2)
    results = []

    def cancel_assignment():
        with app.app_context():
            barrier.wait(timeout=5)
            try:
                from volunteerconnect.db import transaction

                with transaction() as cur:
                    rules.cancel_signup(cur, source["id"])
                    swaps.mark_stale_for_signup(cur, source["id"])
                results.append(("cancelled", "cancelled"))
            except rules.SignupRefused:
                results.append(("cancel-refused", None))

    def approve_assignment():
        with app.app_context():
            barrier.wait(timeout=5)
            try:
                results.append(("approval", swaps.coordinator_approve(
                    request["id"], coordinator_id()
                )))
            except swaps.SwapConflict:
                results.append(("approval", "conflict"))

    workers = [threading.Thread(target=cancel_assignment),
               threading.Thread(target=approve_assignment)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)

    assert all(not worker.is_alive() for worker in workers)
    current_source = one("SELECT shift_id, status FROM signups WHERE id = %s", (source["id"],))
    current_request = one("SELECT status FROM swap_requests WHERE id = %s", (request["id"],))
    if current_request["status"] == "approved":
        assert current_source["shift_id"] == shift_b["id"]
        assert ("approval", "approved") in results
        if ("cancelled", "cancelled") in results:
            assert current_source["status"] == "cancelled"
        else:
            assert ("cancel-refused", None) in results
            assert current_source["status"] == "confirmed"
    else:
        assert current_request["status"] == "stale"
        assert current_source["shift_id"] == shift_a["id"]
        assert current_source["status"] == "cancelled"
        assert ("approval", "conflict") in results
        assert ("cancelled", "cancelled") in results
    assert one("SELECT shift_id FROM signups WHERE id = %s", (target["id"],))["shift_id"] == (
        shift_a["id"] if current_request["status"] == "approved" else shift_b["id"]
    )
    assert one("SELECT count(*) AS n FROM swap_request_assignments WHERE request_id = %s",
               (request["id"],))["n"] == 0


def test_simultaneous_approvals_apply_exchange_only_once(app, client):
    requester, recipient, source, target, _, _ = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    accept_request(client, recipient, request)
    barrier = threading.Barrier(2)
    results = []

    def approve_once():
        with app.app_context():
            barrier.wait(timeout=5)
            try:
                results.append(swaps.coordinator_approve(request["id"], coordinator_id()))
            except swaps.SwapConflict:
                results.append("conflict")

    workers = [threading.Thread(target=approve_once) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)

    assert all(not worker.is_alive() for worker in workers)
    assert sorted(results) == ["approved", "conflict"]
