"""Hours and reports (PRD rule 9): only 'present' sign-ups count, never stored."""
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from volunteerconnect import reports
from volunteerconnect.db import today_la
from tests.helpers import (coordinator_id, login_as, make_school, make_shift, make_signup,
                           make_user, one)

pytestmark = pytest.mark.usefixtures("cleanup_test_data")


# ---------- helpers ----------

def past_shift(school, hours=2.0, days_ago=3):
    """A shift that already happened, `hours` long."""
    return make_shift(school["id"], start_in=timedelta(days=-days_ago), hours=hours)


def volunteer():
    return make_user("volunteer", status="active")


def worked(vol, school, hours=2.0, status="present", days_ago=3):
    """Give a volunteer a past shift at a school with the given sign-up status."""
    shift = past_shift(school, hours=hours, days_ago=days_ago)
    make_signup(shift["id"], vol["id"], status=status)
    return shift


def page_total(html):
    """The big total number at the top of an hours page."""
    match = re.search(rb'class="total-hours"><span>([0-9.]+)</span>', html)
    assert match, "no total on the page"
    return match.group(1).decode()


def table_row(html, label):
    """The text of the table row containing `label` (a school name or email)."""
    for row in re.findall(rb"<tr>(.*?)</tr>", html, flags=re.S):
        if label.encode() in row:
            return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", row.decode())).strip()
    return None


def staffing_school_row(html, school_name):
    for row in re.findall(rb"<tr>(.*?)</tr>", html, flags=re.S):
        if school_name.encode() in row:
            return [
                re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell.decode())).strip()
                for cell in re.findall(rb"<(?:th|td)[^>]*>(.*?)</(?:th|td)>", row, flags=re.S)
            ]
    return None


def row_hours(html, label):
    row = table_row(html, label)
    assert row is not None, f"{label} not in the table"
    return row.split()[-1]  # hours is the last column


def report_today(app):
    with app.app_context():
        return today_la()


def staffing_shift(school, day, capacity=2, status="open", start_time="12:00"):
    return one(
        """INSERT INTO shifts (school_id, start_at, end_at, capacity, status)
           VALUES (
               %s,
               (%s::date + %s::time) AT TIME ZONE 'America/Los_Angeles',
               ((%s::date + %s::time) AT TIME ZONE 'America/Los_Angeles') + interval '1 hour',
               %s, %s
           )
           RETURNING *""",
        (school["id"], day, start_time, day, start_time, capacity, status),
    )


def staffing_data(app, start_date, end_date, school_id=None, as_of=None):
    with app.app_context():
        return reports.staffing_by_school(start_date, end_date, school_id, as_of=as_of)


@pytest.fixture
def school():
    return make_school()


# ---------- only 'present' counts ----------

def test_only_present_counts(client, school):
    vol = volunteer()
    worked(vol, school, hours=2, status="present", days_ago=10)
    for i, status in enumerate(["confirmed", "waitlisted", "cancelled", "no_show"]):
        worked(vol, school, hours=3, status=status, days_ago=3 + i)

    login_as(client, vol["id"])
    page = client.get("/my-hours")
    assert page.status_code == 200
    assert page_total(page.data) == "2"
    assert page.data.count(b'<td class="num">') == 1  # one present shift listed

    login_as(client, coordinator_id())
    report = client.get("/reports").data
    assert row_hours(report, vol["email"]) == "2"
    assert row_hours(report, school["name"]) == "2"


def test_volunteer_with_no_present_shifts_has_zero(client, school):
    vol = volunteer()
    worked(vol, school, status="no_show")
    login_as(client, vol["id"])
    assert page_total(client.get("/my-hours").data) == "0"
    login_as(client, coordinator_id())
    assert row_hours(client.get("/reports").data, vol["email"]) == "0"


# ---------- totals ----------

def test_two_hours_plus_one_and_a_half_is_three_and_a_half(client, school):
    vol = volunteer()
    worked(vol, school, hours=2, days_ago=3)
    worked(vol, school, hours=1.5, days_ago=4)

    login_as(client, vol["id"])
    page = client.get("/my-hours").data
    assert page_total(page) == "3.5"
    assert b'<td class="num">1.5</td>' in page and b'<td class="num">2</td>' in page

    login_as(client, coordinator_id())
    report = client.get("/reports").data
    assert row_hours(report, vol["email"]) == "3.5"
    assert row_hours(report, school["name"]) == "3.5"
    assert page_total(client.get(f"/hours/{vol['id']}").data) == "3.5"


def test_school_total_adds_up_volunteers(client, school):
    a, b = volunteer(), volunteer()
    worked(a, school, hours=2)
    worked(b, school, hours=1.5)
    login_as(client, coordinator_id())
    row = table_row(client.get("/reports").data, school["name"])
    assert row.split()[-3:] == ["2", "2", "3.5"]  # volunteers, shifts, hours


# ---------- permissions ----------

def test_volunteer_cannot_open_another_volunteers_hours(client, school):
    a, b = volunteer(), volunteer()
    worked(b, school)
    login_as(client, a["id"])
    assert client.get(f"/hours/{b['id']}").status_code == 403
    assert client.get(f"/hours/{a['id']}").status_code == 403  # even their own: use /my-hours
    assert client.get("/reports").status_code == 403


def test_teacher_cannot_see_hours_at_another_school(client, school):
    school_b = make_school()
    teacher_a = make_user("teacher", school_id=school["id"])
    only_b = volunteer()
    worked(only_b, school_b, hours=2)
    both = volunteer()
    worked(both, school, hours=1.5)
    worked(both, school_b, hours=2, days_ago=5)

    login_as(client, teacher_a["id"])
    # A volunteer who only worked at school B: 403.
    assert client.get(f"/hours/{only_b['id']}").status_code == 403
    # Unknown ids look the same as "not at your school".
    assert client.get("/hours/999999999").status_code == 403

    # A volunteer who worked at both: only school A's hours.
    page = client.get(f"/hours/{both['id']}").data
    assert page_total(page) == "1.5"
    assert school_b["name"].encode() not in page

    # The report never mentions school B or its volunteers.
    report = client.get("/reports")
    assert report.status_code == 200
    assert school_b["name"].encode() not in report.data
    assert only_b["email"].encode() not in report.data
    # Teachers see "Volunteer #<id>" (no display name set), not the email.
    assert both["email"].split("@")[0].encode() not in report.data
    assert row_hours(report.data, f"Volunteer #{both['id']}") == "1.5"
    assert row_hours(report.data, school["name"]) == "1.5"


def test_teacher_sees_volunteer_with_only_unmarked_signup_at_school(client, school):
    """'Has had a shift there' means any sign-up, not just present ones."""
    teacher = make_user("teacher", school_id=school["id"])
    vol = volunteer()
    worked(vol, school, status="confirmed")
    login_as(client, teacher["id"])
    page = client.get(f"/hours/{vol['id']}")
    assert page.status_code == 200
    assert page_total(page.data) == "0"


# ---------- coordinator ----------

def test_coordinator_sees_all_schools(client, school):
    busy, quiet = school, make_school()
    vol = volunteer()
    worked(vol, busy, hours=2)
    login_as(client, coordinator_id())
    report = client.get("/reports").data
    assert row_hours(report, busy["name"]) == "2"
    assert row_hours(report, quiet["name"]) == "0"  # schools with no hours still listed
    assert f'href="/hours/{vol["id"]}"'.encode() in report


def test_coordinator_hours_page_for_non_volunteer_is_404(client, school):
    teacher = make_user("teacher", school_id=school["id"])
    login_as(client, coordinator_id())
    assert client.get(f"/hours/{teacher['id']}").status_code == 404
    assert client.get("/hours/999999999").status_code == 404


# ---------- logged out ----------

@pytest.mark.parametrize("url", ["/my-hours", "/hours/1", "/reports"])
def test_logged_out_visitor_redirected(client, url):
    resp = client.get(url)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/login")


# ---------- prospective staffing report ----------

def test_staffing_report_uses_weighted_overall_fill_rate(app):
    today = report_today(app)
    school_a, school_b = make_school(), make_school()
    small = staffing_shift(school_a, today + timedelta(days=2), capacity=2)
    large = staffing_shift(
        school_a, today + timedelta(days=3), capacity=8, status="full"
    )
    staffing_shift(school_b, today + timedelta(days=4), capacity=2)
    make_signup(small["id"], volunteer()["id"], status="confirmed")
    for _ in range(8):
        make_signup(large["id"], volunteer()["id"], status="confirmed")

    schools, totals = staffing_data(app, today, today + timedelta(days=29))
    by_id = {row["id"]: row for row in schools}

    assert totals == {
        "required_positions": 12,
        "confirmed_positions": 9,
        "unfilled_positions": 3,
        "understaffed_schools": 2,
        "fill_rate": 75.0,
    }
    assert by_id[school_a["id"]]["fill_rate"] == 90.0
    assert by_id[school_a["id"]]["understaffed_shifts"] == 1
    assert by_id[school_b["id"]]["fill_rate"] == 0.0
    assert by_id[school_b["id"]]["unfilled_positions"] == 2
    assert by_id[school_b["id"]]["understaffed_shifts"] == 1


def test_staffing_report_handles_fully_staffed_partial_and_unfilled_shifts(app):
    today = report_today(app)
    school = make_school()
    full = staffing_shift(school, today + timedelta(days=1), capacity=2)
    partial = staffing_shift(school, today + timedelta(days=2), capacity=4)
    staffing_shift(school, today + timedelta(days=3), capacity=3)
    for _ in range(2):
        make_signup(full["id"], volunteer()["id"], status="confirmed")
    make_signup(partial["id"], volunteer()["id"], status="confirmed")

    schools, totals = staffing_data(app, today, today + timedelta(days=29), school["id"])

    assert len(schools) == 1
    assert schools[0]["scheduled_shifts"] == 3
    assert schools[0]["required_positions"] == 9
    assert schools[0]["confirmed_positions"] == 3
    assert schools[0]["unfilled_positions"] == 6
    assert schools[0]["understaffed_shifts"] == 2
    assert schools[0]["fill_rate"] == Decimal("33.3")
    assert totals["understaffed_schools"] == 1


def test_staffing_report_preserves_school_without_scheduled_shifts(client, app):
    school = make_school()
    today = report_today(app)
    login_as(client, coordinator_id())

    response = client.get(
        f"/reports/staffing?start_date={today.isoformat()}&end_date="
        f"{(today + timedelta(days=1)).isoformat()}"
    )

    assert response.status_code == 200
    assert school["name"].encode() in response.data
    assert b"No scheduled shifts" in response.data
    assert b"N/A" in response.data


def test_staffing_report_excludes_cancelled_completed_and_started_shifts(app):
    today = report_today(app)
    as_of = datetime(
        today.year, today.month, today.day, 10, tzinfo=ZoneInfo("America/Los_Angeles")
    )
    school = make_school()
    staffing_shift(school, today, capacity=7, start_time="09:00")
    staffing_shift(school, today, capacity=6, start_time="10:00")
    included = staffing_shift(school, today, capacity=4, start_time="10:01")
    staffing_shift(school, today + timedelta(days=3), capacity=9, status="cancelled")
    staffing_shift(school, today + timedelta(days=4), capacity=8, status="completed")

    schools, totals = staffing_data(
        app, today, today + timedelta(days=29), school["id"], as_of=as_of
    )

    assert totals["required_positions"] == 4
    assert schools[0]["scheduled_shifts"] == 1
    assert schools[0]["understaffed_shifts"] == 1
    assert included["school_id"] == schools[0]["id"]


def test_staffing_report_counts_only_confirmed_signup_statuses(app):
    today = report_today(app)
    school = make_school()
    shift = staffing_shift(school, today + timedelta(days=2), capacity=6)
    make_signup(shift["id"], volunteer()["id"], status="confirmed")
    for status in ("waitlisted", "cancelled", "present", "no_show"):
        make_signup(shift["id"], volunteer()["id"], status=status)

    schools, totals = staffing_data(app, today, today + timedelta(days=29), school["id"])

    assert totals["required_positions"] == 6
    assert totals["confirmed_positions"] == 1
    assert totals["unfilled_positions"] == 5
    assert schools[0]["understaffed_shifts"] == 1


def test_staffing_aggregation_counts_shift_capacity_once_with_many_signups(app):
    today = report_today(app)
    school = make_school()
    shift = staffing_shift(school, today + timedelta(days=2), capacity=5)
    for status in ("confirmed", "confirmed", "waitlisted", "cancelled"):
        make_signup(shift["id"], volunteer()["id"], status=status)

    schools, totals = staffing_data(app, today, today + timedelta(days=29), school["id"])

    assert schools[0]["required_positions"] == 5
    assert schools[0]["confirmed_positions"] == 2
    assert schools[0]["unfilled_positions"] == 3
    assert totals["required_positions"] == 5


@pytest.mark.parametrize(("start_value", "end_value"), [(None, None), ("", "")])
def test_staffing_date_parser_defaults_to_30_inclusive_la_dates(start_value, end_value):
    today = date(2026, 11, 29)

    start, end = reports.parse_staffing_dates(start_value, end_value, today)

    assert start == today
    assert end == date(2026, 12, 28)
    assert (end - start).days + 1 == 30


def test_staffing_date_parser_accepts_custom_inclusive_dates():
    start, end = reports.parse_staffing_dates("2026-12-01", "2026-12-31", date(2026, 11, 29))

    assert start == date(2026, 12, 1)
    assert end == date(2026, 12, 31)


@pytest.mark.parametrize(
    ("start_date", "end_date"),
    [
        (date(2026, 1, 1), date(2027, 1, 1)),
        (date.min, date.min + timedelta(days=365)),
        (date.max - timedelta(days=365), date.max),
    ],
)
def test_staffing_date_parser_accepts_ranges_of_exactly_366_days(start_date, end_date):
    start, end = reports.parse_staffing_dates(
        start_date.isoformat(), end_date.isoformat(), date(2026, 11, 29)
    )

    assert start == start_date
    assert end == end_date
    assert (end - start).days + 1 == 366


def test_staffing_date_parser_rejects_367_days():
    with pytest.raises(ValueError, match="no more than 366 days"):
        reports.parse_staffing_dates("2026-01-01", "2027-01-02", date(2026, 11, 29))


def test_staffing_query_handles_maximum_python_date_without_overflow(app):
    _, totals = staffing_data(app, date.max, date.max)

    assert totals["required_positions"] == 0
    assert totals["fill_rate"] is None


@pytest.mark.parametrize(
    ("start_value", "end_value", "message"),
    [
        ("not-a-date", "2026-12-31", "valid start and end dates"),
        ("2026-12-01", "", "both a start date and an end date"),
        ("", "2026-12-31", "both a start date and an end date"),
        ("", None, "both a start date and an end date"),
        (None, "", "both a start date and an end date"),
        ("2026-12-10", "2026-12-01", "on or after"),
        ("20261201", "2026-12-31", "valid start and end dates"),
    ],
)
def test_staffing_date_parser_rejects_invalid_or_reversed_ranges(
        start_value, end_value, message):
    with pytest.raises(ValueError, match=message):
        reports.parse_staffing_dates(start_value, end_value, date(2026, 11, 29))


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("?start_date=invalid&end_date=2026-12-31", b"Enter valid start and end dates"),
        ("?start_date=2026-12-10&end_date=2026-12-01", b"end date must be on or after"),
        ("?start_date=2026-12-01", b"Enter both a start date and an end date"),
        ("?start_date=&end_date=2026-12-31", b"Enter both a start date and an end date"),
        ("?start_date=2026-01-01&end_date=2027-01-02", b"no more than 366 days"),
    ],
)
def test_staffing_route_reports_invalid_date_ranges(client, query, message):
    login_as(client, coordinator_id())

    response = client.get(f"/reports/staffing{query}")

    assert response.status_code == 400
    assert message in response.data


def test_staffing_default_and_custom_range_are_applied(client, monkeypatch):
    today = date(2026, 11, 29)
    as_of = datetime(2026, 11, 29, 8, tzinfo=ZoneInfo("America/Los_Angeles"))
    monkeypatch.setattr(
        reports,
        "staffing_clock",
        lambda: {"as_of": as_of, "today": today},
    )
    school = make_school()
    within_default = staffing_shift(school, today + timedelta(days=29), capacity=2)
    outside_default = staffing_shift(school, today + timedelta(days=30), capacity=3)
    login_as(client, coordinator_id())

    default_response = client.get("/reports/staffing")
    blank_response = client.get("/reports/staffing?start_date=&end_date=")
    custom_response = client.get(
        f"/reports/staffing?start_date={(today + timedelta(days=30)).isoformat()}"
        f"&end_date={(today + timedelta(days=30)).isoformat()}"
    )

    assert default_response.status_code == 200
    assert blank_response.status_code == 200
    assert custom_response.status_code == 200
    assert staffing_school_row(default_response.data, school["name"])[2] == "2"
    assert staffing_school_row(blank_response.data, school["name"])[2] == "2"
    assert b"Showing eligible shifts from 2026-11-29 through 2026-12-28" in blank_response.data
    assert staffing_school_row(custom_response.data, school["name"])[2] == "3"
    assert within_default["id"] != outside_default["id"]


def test_staffing_date_boundaries_use_los_angeles_dates_across_dst(app):
    school = make_school()
    dst_day = date(2027, 3, 14)
    as_of = datetime(2027, 3, 13, 12, tzinfo=ZoneInfo("America/Los_Angeles"))
    at_start = staffing_shift(school, dst_day, capacity=1, start_time="00:00")
    later_that_day = staffing_shift(school, dst_day, capacity=2, start_time="23:30")
    next_local_day = staffing_shift(
        school, dst_day + timedelta(days=1), capacity=4, start_time="00:00"
    )

    _, totals = staffing_data(app, dst_day, dst_day, school["id"], as_of=as_of)

    assert totals["required_positions"] == 3
    assert at_start["id"] != later_that_day["id"]
    assert next_local_day["id"] not in (at_start["id"], later_that_day["id"])


def test_coordinator_staffing_report_includes_all_schools_and_reset_link(client, app):
    today = report_today(app)
    school_a, school_b = make_school(), make_school()
    staffing_shift(school_a, today + timedelta(days=2), capacity=2)
    staffing_shift(school_b, today + timedelta(days=2), capacity=3)
    login_as(client, coordinator_id())

    response = client.get("/reports/staffing")

    assert response.status_code == 200
    assert school_a["name"].encode() in response.data
    assert school_b["name"].encode() in response.data
    assert b"Reset to next 30 days" in response.data
    assert b"Understaffed" in response.data
    assert b"Schools requiring additional volunteers" in response.data


def test_teacher_staffing_report_is_limited_to_own_school_even_with_filter(client, app):
    today = report_today(app)
    own_school, other_school = make_school(), make_school()
    staffing_shift(own_school, today + timedelta(days=2), capacity=2)
    staffing_shift(other_school, today + timedelta(days=2), capacity=7)
    teacher = make_user("teacher", school_id=own_school["id"])
    login_as(client, teacher["id"])

    response = client.get(f"/reports/staffing?school_id={other_school['id']}")

    assert response.status_code == 200
    assert own_school["name"].encode() in response.data
    assert other_school["name"].encode() not in response.data
    assert b">2<" in response.data
    assert b">7<" not in response.data


def test_volunteer_cannot_access_staffing_report(client):
    login_as(client, volunteer()["id"])

    assert client.get("/reports/staffing").status_code == 403
    assert client.get("/reports/staffing?school_id=1").status_code == 403


def test_logged_out_visitor_cannot_access_staffing_report(client):
    response = client.get("/reports/staffing?school_id=1")

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")


def test_existing_hours_report_remains_available_from_reports_index(client, school):
    vol = volunteer()
    worked(vol, school, hours=2)
    login_as(client, coordinator_id())

    response = client.get("/reports")

    assert response.status_code == 200
    assert row_hours(response.data, school["name"]) == "2"
    assert b"View staffing and fill rates" in response.data
