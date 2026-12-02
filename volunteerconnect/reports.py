"""Hours and reports (PRD rule 9).

Hours are never stored. Every query below calculates them the same way as
attendance_rules.HOURS_BY_VOLUNTEER_SQL:

    hours = (shift end_at - start_at) in hours, for signups with status 'present'

so they always match attendance. Optional school filters use
"(%(school)s::bigint IS NULL OR ... = %(school)s)": passing None means
"all schools", so each query is one fixed SQL string.
"""
from datetime import date, timedelta

from flask import Blueprint, abort, g, render_template, request

from .db import query
from .decorators import role_required
from .volunteer_names import name_volunteers

bp = Blueprint("reports", __name__)

MAX_STAFFING_REPORT_DAYS = 366


# ---------- queries ----------

def present_shifts(volunteer_id, school_id=None):
    """One volunteer's shifts marked present, newest first, with hours each."""
    return query(
        """SELECT sh.id, s.name AS school_name, hr.activity,
                  sh.start_at AT TIME ZONE 'America/Los_Angeles' AS start_local,
                  sh.end_at AT TIME ZONE 'America/Los_Angeles' AS end_local,
                  -- rule 9: end minus start, in hours
                  round((EXTRACT(EPOCH FROM sh.end_at - sh.start_at) / 3600)::numeric, 2) AS hours
           FROM signups su
           JOIN shifts sh ON sh.id = su.shift_id
           JOIN schools s ON s.id = sh.school_id
           LEFT JOIN help_requests hr ON hr.id = sh.request_id
           WHERE su.volunteer_id = %(vol)s
             AND su.status = 'present'
             AND (%(school)s::bigint IS NULL OR sh.school_id = %(school)s)
           ORDER BY sh.start_at DESC""",
        {"vol": volunteer_id, "school": school_id},
    )


def total_hours(volunteer_id=None, school_id=None):
    """Total present hours, optionally for one volunteer and/or one school."""
    row = query(
        """SELECT round(COALESCE(sum(EXTRACT(EPOCH FROM sh.end_at - sh.start_at) / 3600), 0)::numeric, 2)
                  AS hours  -- rule 9
           FROM signups su JOIN shifts sh ON sh.id = su.shift_id
           WHERE su.status = 'present'
             AND (%(vol)s::bigint IS NULL OR su.volunteer_id = %(vol)s)
             AND (%(school)s::bigint IS NULL OR sh.school_id = %(school)s)""",
        {"vol": volunteer_id, "school": school_id}, one=True,
    )
    return row["hours"]


def hours_by_school(school_id=None):
    """Every school (or just one), including schools with 0 hours."""
    return query(
        """SELECT s.id, s.name,
                  -- rule 9: only 'present' sign-ups count
                  round(COALESCE(sum(EXTRACT(EPOCH FROM sh.end_at - sh.start_at) / 3600)
                                 FILTER (WHERE su.status = 'present'), 0)::numeric, 2) AS hours,
                  count(su.id) FILTER (WHERE su.status = 'present') AS shifts,
                  count(DISTINCT su.volunteer_id) FILTER (WHERE su.status = 'present') AS volunteers
           FROM schools s
           LEFT JOIN shifts sh ON sh.school_id = s.id
           LEFT JOIN signups su ON su.shift_id = sh.id
           WHERE (%(school)s::bigint IS NULL OR s.id = %(school)s)
           GROUP BY s.id, s.name
           ORDER BY s.name""",
        {"school": school_id},
    )


def hours_by_volunteer(school_id=None):
    """Per-volunteer totals. With no school: every volunteer (0 if none).
    With a school: only volunteers who have had a sign-up there, counting
    only that school's shifts."""
    return query(
        """SELECT u.id, u.id AS volunteer_id, u.email, u.display_name,
                  -- rule 9: only 'present' sign-ups count
                  round(COALESCE(sum(EXTRACT(EPOCH FROM sh.end_at - sh.start_at) / 3600)
                                 FILTER (WHERE su.status = 'present'), 0)::numeric, 2) AS hours,
                  count(su.id) FILTER (WHERE su.status = 'present') AS shifts
           FROM users u
           LEFT JOIN signups su ON su.volunteer_id = u.id
           LEFT JOIN shifts sh ON sh.id = su.shift_id
           WHERE u.role = 'volunteer'
             AND (%(school)s::bigint IS NULL OR sh.school_id = %(school)s)
           GROUP BY u.id, u.email, u.display_name
           ORDER BY hours DESC, u.email""",
        {"school": school_id},
    )


def volunteer_had_shift_at(volunteer_id, school_id):
    """True if the volunteer has ever had a sign-up (any status) at this school."""
    return query(
        """SELECT 1 FROM signups su JOIN shifts sh ON sh.id = su.shift_id
           WHERE su.volunteer_id = %s AND sh.school_id = %s LIMIT 1""",
        (volunteer_id, school_id), one=True,
    ) is not None


def parse_staffing_dates(start_value, end_value, today):
    """Return an inclusive date range, defaulting to the next 30 LA dates."""
    if (start_value, end_value) in ((None, None), ("", "")):
        return today, today + timedelta(days=29)
    if not start_value or not end_value:
        raise ValueError("Enter both a start date and an end date.")

    try:
        start_date = date.fromisoformat(start_value)
        end_date = date.fromisoformat(end_value)
    except ValueError as error:
        raise ValueError("Enter valid start and end dates.") from error

    if start_date.isoformat() != start_value or end_date.isoformat() != end_value:
        raise ValueError("Enter valid start and end dates.")
    if end_date < start_date:
        raise ValueError("The end date must be on or after the start date.")
    if (end_date - start_date).days >= MAX_STAFFING_REPORT_DAYS:
        raise ValueError(
            f"Choose a date range of no more than {MAX_STAFFING_REPORT_DAYS} days."
        )
    return start_date, end_date


def staffing_clock():
    """Capture the database instant and its Los Angeles date together."""
    return query(
        """SELECT now() AS as_of,
                  (now() AT TIME ZONE 'America/Los_Angeles')::date AS today""",
        one=True,
    )


def staffing_by_school(start_date, end_date, school_id=None, as_of=None):
    """Aggregate prospective staffing once per shift, then once per school."""
    if as_of is None:
        as_of = staffing_clock()["as_of"]
    rows = query(
        """WITH shift_staffing AS (
               SELECT sh.id, sh.school_id, sh.capacity,
                      count(su.id) FILTER (WHERE su.status = 'confirmed') AS confirmed_positions
               FROM shifts sh
               LEFT JOIN signups su ON su.shift_id = sh.id
               WHERE sh.status IN ('open', 'full')
                 AND sh.start_at > %(as_of)s
                 AND sh.start_at >= (%(start)s::date::timestamp
                                     AT TIME ZONE 'America/Los_Angeles')
                 AND sh.start_at < ((%(end)s::date + 1)::timestamp
                                    AT TIME ZONE 'America/Los_Angeles')
               GROUP BY sh.id, sh.school_id, sh.capacity
           ),
           school_staffing AS (
               SELECT school_id,
                      sum(capacity) AS required_positions,
                      sum(confirmed_positions) AS confirmed_positions,
                      count(*) AS scheduled_shifts,
                      count(*) FILTER (
                          WHERE confirmed_positions < capacity
                      ) AS understaffed_shifts
               FROM shift_staffing
               GROUP BY school_id
           )
           SELECT s.id, s.name,
                  COALESCE(ss.required_positions, 0) AS required_positions,
                  COALESCE(ss.confirmed_positions, 0) AS confirmed_positions,
                  COALESCE(ss.scheduled_shifts, 0) AS scheduled_shifts,
                  COALESCE(ss.understaffed_shifts, 0) AS understaffed_shifts
           FROM schools s
           LEFT JOIN school_staffing ss ON ss.school_id = s.id
           WHERE (%(school)s::bigint IS NULL OR s.id = %(school)s)
           ORDER BY s.name""",
        {"start": start_date, "end": end_date, "school": school_id, "as_of": as_of},
    )

    schools = []
    for row in rows:
        school = dict(row)
        school["unfilled_positions"] = max(
            school["required_positions"] - school["confirmed_positions"], 0
        )
        school["fill_rate"] = (
            round(school["confirmed_positions"] / school["required_positions"] * 100, 1)
            if school["required_positions"] else None
        )
        school["understaffed"] = school["understaffed_shifts"] > 0
        schools.append(school)

    totals = {
        "required_positions": sum(s["required_positions"] for s in schools),
        "confirmed_positions": sum(s["confirmed_positions"] for s in schools),
        "unfilled_positions": sum(s["unfilled_positions"] for s in schools),
        "understaffed_schools": sum(s["understaffed"] for s in schools),
    }
    totals["fill_rate"] = (
        round(totals["confirmed_positions"] / totals["required_positions"] * 100, 1)
        if totals["required_positions"] else None
    )
    return schools, totals


# ---------- pages ----------

@bp.route("/my-hours")
@role_required("volunteer")
def my_hours():
    return render_template("reports/my_hours.html",
                           shifts=present_shifts(g.user["id"]),
                           total=total_hours(volunteer_id=g.user["id"]))


@bp.route("/hours/<int:volunteer_id>")
@role_required("coordinator", "teacher")
def volunteer_hours(volunteer_id):
    school_id = None
    if g.user["role"] == "teacher":
        # Teachers only see volunteers who have worked at their school, and
        # only those hours. Unknown ids get 403 too, so ids can't be probed.
        school_id = g.user["school_id"]
        if not volunteer_had_shift_at(volunteer_id, school_id):
            abort(403)

    volunteer = query("SELECT id, id AS volunteer_id, email, display_name FROM users "
                      "WHERE id = %s AND role = 'volunteer'",
                      (volunteer_id,), one=True)
    if volunteer is None:
        abort(404)
    # Teachers see the name, never the email (see volunteer_names.py).
    name_volunteers([volunteer])
    return render_template("reports/volunteer_hours.html", volunteer=volunteer,
                           shifts=present_shifts(volunteer_id, school_id),
                           total=total_hours(volunteer_id, school_id))


@bp.route("/reports")
@role_required("coordinator", "teacher")
def index():
    # Teachers: everything limited to their own school.
    school_id = g.user["school_id"] if g.user["role"] == "teacher" else None
    return render_template("reports/index.html",
                           schools=hours_by_school(school_id),
                           volunteers=name_volunteers(hours_by_volunteer(school_id)),
                           total=total_hours(school_id=school_id))


@bp.route("/reports/staffing")
@role_required("coordinator", "teacher")
def staffing():
    clock = staffing_clock()
    try:
        start_date, end_date = parse_staffing_dates(
            request.args.get("start_date"),
            request.args.get("end_date"),
            clock["today"],
        )
    except ValueError as error:
        return render_template(
            "reports/staffing.html",
            error=str(error),
            start_value=request.args.get("start_date", ""),
            end_value=request.args.get("end_date", ""),
            valid_range=False,
        ), 400

    school_id = g.user["school_id"] if g.user["role"] == "teacher" else None
    schools, totals = staffing_by_school(
        start_date, end_date, school_id, as_of=clock["as_of"]
    )
    understaffed_schools = [school for school in schools if school["understaffed"]]
    return render_template(
        "reports/staffing.html",
        start_date=start_date,
        end_date=end_date,
        start_value=start_date.isoformat(),
        end_value=end_date.isoformat(),
        schools=schools,
        totals=totals,
        understaffed_schools=understaffed_schools,
        valid_range=True,
    )
