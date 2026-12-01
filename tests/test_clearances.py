"""Coordinator clearance management and volunteer pending/active status."""
import re
from datetime import date, timedelta

import pytest

from volunteerconnect import clearance_warnings
from volunteerconnect.clearance_warnings import expiry_status
from volunteerconnect.volunteer_status import VOLUNTEER_STATUS_SQL
from tests.helpers import (assert_forbidden_everywhere, coordinator_id, future, login_as,
                           make_clearance, make_school, make_user, one, past, run_sql)

pytestmark = pytest.mark.usefixtures("cleanup_test_data")


@pytest.fixture
def coordinator(client):
    login_as(client, coordinator_id())
    return client


def record(client, volunteer_id, type_="tb_test", expires_on=None):
    expires_on = expires_on or future()
    return client.post(f"/volunteers/{volunteer_id}/clearances",
                       data={"type": type_, "expires_on": expires_on.isoformat()})


def status_of(user_id):
    """The volunteer's derived status (the stored column is not authoritative)."""
    return one(VOLUNTEER_STATUS_SQL, ([user_id],))["status"]


def clearances_of(user_id):
    return run_sql("SELECT * FROM clearances WHERE volunteer_id = %s ORDER BY id", (user_id,))


def test_volunteer_list_shows_status_and_clearances(coordinator):
    volunteer = make_user("volunteer")
    record(coordinator, volunteer["id"], "background_check")
    resp = coordinator.get("/volunteers")
    assert resp.status_code == 200
    assert volunteer["email"].encode() in resp.data
    assert b"Background check" in resp.data
    assert b"Active" in resp.data


def test_recording_clearance_makes_volunteer_active(coordinator):
    volunteer = make_user("volunteer")
    assert status_of(volunteer["id"]) == "pending"

    resp = record(coordinator, volunteer["id"])
    assert resp.status_code == 302
    assert status_of(volunteer["id"]) == "active"

    (row,) = clearances_of(volunteer["id"])
    assert row["type"] == "tb_test"
    assert row["verified_by"] == coordinator_id()
    assert row["verified_at"] is not None


def test_same_type_twice_updates_expiry(coordinator):
    volunteer = make_user("volunteer")
    record(coordinator, volunteer["id"], expires_on=future(100))
    record(coordinator, volunteer["id"], expires_on=future(400))

    rows = clearances_of(volunteer["id"])
    assert len(rows) == 1
    assert rows[0]["expires_on"] == future(400)


def test_revoking_last_clearance_makes_volunteer_pending(coordinator):
    volunteer = make_user("volunteer")
    record(coordinator, volunteer["id"], "tb_test")
    record(coordinator, volunteer["id"], "background_check")
    tb, bg = clearances_of(volunteer["id"])

    coordinator.post(f"/volunteers/{volunteer['id']}/clearances/{tb['id']}/revoke")
    assert status_of(volunteer["id"]) == "active"  # one clearance still left

    resp = coordinator.post(f"/volunteers/{volunteer['id']}/clearances/{bg['id']}/revoke")
    assert resp.status_code == 302
    assert clearances_of(volunteer["id"]) == []
    assert status_of(volunteer["id"]) == "pending"


def test_past_expiry_rejected(coordinator):
    volunteer = make_user("volunteer")
    resp = record(coordinator, volunteer["id"], expires_on=past())
    assert resp.status_code == 400
    assert b"in the past" in resp.data
    assert clearances_of(volunteer["id"]) == []
    assert status_of(volunteer["id"]) == "pending"


def test_unknown_clearance_type_rejected(coordinator):
    volunteer = make_user("volunteer")
    resp = record(coordinator, volunteer["id"], type_="fingerprints")
    assert resp.status_code == 400
    assert clearances_of(volunteer["id"]) == []


def test_missing_expiry_rejected(coordinator):
    volunteer = make_user("volunteer")
    resp = coordinator.post(f"/volunteers/{volunteer['id']}/clearances", data={"type": "tb_test"})
    assert resp.status_code == 400
    assert clearances_of(volunteer["id"]) == []


def test_only_volunteers_can_hold_clearances(coordinator):
    school = make_school()
    teacher = make_user("teacher", school_id=school["id"])
    assert record(coordinator, teacher["id"]).status_code == 404
    assert coordinator.get(f"/volunteers/{teacher['id']}").status_code == 404


def test_cannot_revoke_another_volunteers_clearance_via_url(coordinator):
    a = make_user("volunteer")
    b = make_user("volunteer")
    record(coordinator, a["id"])
    (clearance,) = clearances_of(a["id"])
    resp = coordinator.post(f"/volunteers/{b['id']}/clearances/{clearance['id']}/revoke")
    assert resp.status_code == 404
    assert len(clearances_of(a["id"])) == 1


@pytest.mark.parametrize("role", ["teacher", "volunteer"])
def test_non_coordinators_get_403(app, client, coordinator, role):
    # Set up a real volunteer with a real clearance, so a successful
    # forbidden request would actually change something.
    target = make_user("volunteer")
    record(coordinator, target["id"])
    (clearance,) = clearances_of(target["id"])

    school = make_school()
    user = make_user(role, school_id=school["id"] if role == "teacher" else None)
    login_as(client, user["id"])
    assert_forbidden_everywhere(
        app, client, "volunteers",
        url_args={"volunteer_id": target["id"], "clearance_id": clearance["id"]},
        post_data={"type": "background_check", "expires_on": future().isoformat()},
    )
    assert status_of(target["id"]) == "active"


def test_expired_clearance_makes_volunteer_pending_without_any_action(client, coordinator):
    """Review feedback: status must not stay 'active' after the last clearance
    expires on its own, with no record or revoke."""
    volunteer = make_user("volunteer")
    record(coordinator, volunteer["id"])
    assert status_of(volunteer["id"]) == "active"

    # The clearance expires: yesterday in Los Angeles, set directly in the database.
    run_sql("UPDATE clearances SET expires_on = (now() AT TIME ZONE 'America/Los_Angeles')::date - 1 "
            "WHERE volunteer_id = %s", (volunteer["id"],))
    assert status_of(volunteer["id"]) == "pending"

    # Coordinator's volunteers list and detail page show Pending.
    rows = re.findall(rb"<tr>(.*?)</tr>", coordinator.get("/volunteers").data, flags=re.S)
    (row,) = [r for r in rows if volunteer["email"].encode() in r]
    assert b"status-pending" in row and b"status-active" not in row
    assert b"status-pending" in coordinator.get(f"/volunteers/{volunteer['id']}").data

    # The volunteer's own dashboard shows the pending note.
    login_as(client, volunteer["id"])
    assert b"Your account is pending" in client.get("/dashboard").data


@pytest.mark.parametrize(
    ("days_remaining", "expected_status", "expected_label"),
    [
        (31, "valid", "Valid"),
        (30, "expiring-soon", "Expiring soon"),
        (8, "expiring-soon", "Expiring soon"),
        (7, "urgent", "Urgent renewal"),
        (1, "urgent", "Urgent renewal"),
        (0, "expires-today", "Expires today"),
        (-1, "expired", "Expired"),
    ],
)
def test_clearance_expiry_status_thresholds(days_remaining, expected_status,
                                            expected_label):
    today = date(2026, 11, 29)

    result = expiry_status(today + timedelta(days=days_remaining), today)

    assert result["days_remaining"] == days_remaining
    assert result["expiry_status"] == expected_status
    assert result["expiry_label"] == expected_label


@pytest.mark.parametrize(
    ("days_remaining", "expected_message"),
    [
        (21, "Expires in 21 days."),
        (7, "Expires in 7 days."),
        (1, "Expires in 1 day."),
        (0, "Expires today."),
        (-1, "Expired."),
    ],
)
def test_clearance_warning_uses_singular_or_plural_day_wording(
        days_remaining, expected_message):
    today = date(2026, 11, 29)

    result = expiry_status(today + timedelta(days=days_remaining), today)

    assert result["expiry_message"] == expected_message
    expected_guidance = (
        "Contact the coordinator about renewal."
        if days_remaining < 0 else
        "Contact the coordinator to renew."
    )
    assert result["expiry_guidance"] == expected_guidance


def test_renewed_clearance_outside_warning_window_is_valid(coordinator, monkeypatch):
    today = date(2026, 11, 29)
    monkeypatch.setattr(clearance_warnings, "today_la", lambda: today)
    volunteer = make_user("volunteer")
    make_clearance(volunteer["id"], expires_on=today + timedelta(days=10))

    assert record(
        coordinator, volunteer["id"], expires_on=today + timedelta(days=31)
    ).status_code == 302

    response = coordinator.get(f"/volunteers/{volunteer['id']}")
    assert b"Valid" in response.data
    assert b"31 days remaining" in response.data
    assert b"Urgent renewal" not in response.data


def test_dashboard_shows_only_logged_in_volunteers_clearances(client, monkeypatch):
    today = date(2026, 11, 29)
    monkeypatch.setattr(clearance_warnings, "today_la", lambda: today)
    own = make_user("volunteer")
    other = make_user("volunteer")
    make_clearance(own["id"], "tb_test", today + timedelta(days=7))
    make_clearance(other["id"], "background_check", today + timedelta(days=1))
    login_as(client, own["id"])

    response = client.get("/dashboard")

    assert response.status_code == 200
    assert b"TB test" in response.data
    assert b"Urgent renewal" in response.data
    assert (today + timedelta(days=7)).isoformat().encode() in response.data
    assert b"Contact the coordinator to renew" in response.data
    assert b"Background check" not in response.data
    assert (today + timedelta(days=1)).isoformat().encode() not in response.data


def test_dashboard_handles_missing_or_revoked_clearances(client, coordinator):
    volunteer = make_user("volunteer")
    login_as(client, volunteer["id"])
    assert b"No clearances are recorded" in client.get("/dashboard").data

    login_as(coordinator, coordinator_id())
    record(coordinator, volunteer["id"])
    clearance = one(
        "SELECT id FROM clearances WHERE volunteer_id = %s",
        (volunteer["id"],),
    )
    coordinator.post(
        f"/volunteers/{volunteer['id']}/clearances/{clearance['id']}/revoke"
    )
    login_as(client, volunteer["id"])
    response = client.get("/dashboard")
    assert b"No clearances are recorded" in response.data
    assert b"Expiring soon" not in response.data


def test_coordinator_list_and_detail_show_all_clearance_warning_states(
        coordinator, monkeypatch):
    today = date(2026, 11, 29)
    monkeypatch.setattr(clearance_warnings, "today_la", lambda: today)
    volunteers = [make_user("volunteer") for _ in range(6)]
    for volunteer, days in zip(volunteers, (60, 15, 7, 0, -1, 31)):
        make_clearance(
            volunteer["id"],
            expires_on=today + timedelta(days=days),
        )

    listing = coordinator.get("/volunteers")
    assert listing.status_code == 200
    for label in (b"Valid", b"Expiring soon", b"Urgent renewal", b"Expires today", b"Expired"):
        assert label in listing.data

    detail = coordinator.get(f"/volunteers/{volunteers[2]['id']}")
    assert detail.status_code == 200
    assert b"Urgent renewal" in detail.data
    assert b"Expires in 7 days." in detail.data


def test_multiple_clearance_types_are_reported_independently(client, monkeypatch):
    today = date(2026, 11, 29)
    monkeypatch.setattr(clearance_warnings, "today_la", lambda: today)
    volunteer = make_user("volunteer")
    make_clearance(volunteer["id"], "tb_test", today + timedelta(days=30))
    make_clearance(volunteer["id"], "background_check", today + timedelta(days=1))
    login_as(client, volunteer["id"])

    response = client.get("/dashboard")

    assert response.status_code == 200
    assert b"TB test" in response.data
    assert b"Expiring soon" in response.data
    assert b"Background check" in response.data
    assert b"Urgent renewal" in response.data


@pytest.mark.parametrize("page", ["dashboard", "volunteer-list", "volunteer-detail"])
def test_clearance_status_and_warning_share_one_date_across_midnight(
        app, client, coordinator, monkeypatch, page):
    before_midnight = date(2026, 11, 29)
    after_midnight = before_midnight + timedelta(days=1)
    volunteer = make_user("volunteer")
    make_clearance(volunteer["id"], expires_on=before_midnight)
    date_calls = []

    def crossing_midnight():
        date_calls.append(None)
        return before_midnight if len(date_calls) == 1 else after_midnight

    monkeypatch.setattr(clearance_warnings, "today_la", crossing_midnight)
    if page == "dashboard":
        login_as(client, volunteer["id"])
        response = client.get("/dashboard")
        assert b"Expires today" in response.data
        assert b"Your account is pending" not in response.data
    else:
        login_as(coordinator, coordinator_id())
        url = "/volunteers" if page == "volunteer-list" else f"/volunteers/{volunteer['id']}"
        response = coordinator.get(url)
        assert b"Expires today" in response.data
        assert b"status-active" in response.data
    assert response.status_code == 200
    assert len(date_calls) == 1
