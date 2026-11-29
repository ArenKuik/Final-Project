"""Volunteer swap requests and coordinator approval."""
import threading

import pytest

from volunteerconnect import create_app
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


def test_volunteer_cannot_start_request_from_another_volunteers_signup(client):
    requester, recipient, source, target, _, _ = new_swap_pair()

    login_as(client, recipient["id"])
    response = client.get(f"/swaps/request/{source['id']}")

    assert response.status_code == 403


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


def test_unavailable_validators_preserve_pending_request_and_reservations(client):
    requester, recipient, source, target, shift_a, shift_b = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    accept_request(client, recipient, request)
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


def test_approval_exchange_preserves_capacity_status_and_signup_history(client, monkeypatch):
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
    monkeypatch.setattr(swaps.rules, "swap_eligibility_errors", lambda *args: [])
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
    monkeypatch.setattr(swaps.rules, "swap_eligibility_errors", lambda *args: [])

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


def test_concurrent_cancellation_and_approval_leave_one_consistent_outcome(
        app, client, monkeypatch):
    requester, recipient, source, target, shift_a, shift_b = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    accept_request(client, recipient, request)
    monkeypatch.setattr(swaps.rules, "swap_eligibility_errors", lambda *args: [])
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
        assert current_source["status"] == "confirmed"
        assert ("approval", "approved") in results
        assert ("cancel-refused", None) in results
    else:
        assert current_request["status"] == "stale"
        assert current_source["shift_id"] == shift_a["id"]
        assert current_source["status"] == "cancelled"
        assert ("approval", "conflict") in results
        assert ("cancelled", "cancelled") in results


def test_simultaneous_approvals_apply_exchange_only_once(app, client, monkeypatch):
    requester, recipient, source, target, _, _ = new_swap_pair()
    request = create_pending_request(client, requester, source, target)
    accept_request(client, recipient, request)
    monkeypatch.setattr(swaps.rules, "swap_eligibility_errors", lambda *args: [])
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
