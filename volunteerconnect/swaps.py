"""Volunteer swap requests and coordinator decisions.

Every write is transactional. Assignment reservations make it impossible for
two pending requests to claim the same signup, regardless of which side of a
request the signup occupies.
"""
from psycopg import sql
from psycopg.errors import UniqueViolation
from flask import Blueprint, abort, flash, g, redirect, render_template, url_for
from werkzeug.exceptions import NotFound

from . import signup_rules as rules
from .db import TransactionRetriesExhausted, query, run_transaction_with_retry, transaction
from .decorators import role_required
from .forms import ActionForm, RejectSwapForm, SwapRequestForm

bp = Blueprint("swaps", __name__)
ACTIVE_STATUSES = ("pending_recipient", "pending_coordinator")


class SwapConflict(Exception):
    """A swap action is no longer valid in the current database state."""


def _lock_ids(cur, table, ids):
    """Lock a small set of primary-key rows in stable ascending order."""
    ids = sorted(set(ids))
    if not ids:
        return []
    cur.execute(
        sql.SQL("SELECT * FROM {} WHERE id = ANY(%s) ORDER BY id FOR UPDATE")
        .format(sql.Identifier(table)),
        (ids,),
    )
    return cur.fetchall()


def _assignment_rows(cur, signup_ids, lock=False):
    ids = sorted(set(signup_ids))
    suffix = " FOR UPDATE OF su" if lock else ""
    cur.execute(
        """SELECT su.*, sh.status AS shift_status, sh.start_at, sh.end_at,
                  sh.school_id, sc.name AS school_name, hr.activity,
                  u.display_name
           FROM signups su
           JOIN shifts sh ON sh.id = su.shift_id
           JOIN schools sc ON sc.id = sh.school_id
           LEFT JOIN help_requests hr ON hr.id = sh.request_id
           JOIN users u ON u.id = su.volunteer_id
           WHERE su.id = ANY(%s)
           ORDER BY su.id""" + suffix,
        (ids,),
    )
    return cur.fetchall()


def _lock_request(cur, request_id):
    """Lock associated shifts, users and signups before the request row."""
    cur.execute("SELECT * FROM swap_requests WHERE id = %s", (request_id,))
    request = cur.fetchone()
    if request is None:
        raise NotFound()
    if request["status"] not in ACTIVE_STATUSES:
        return request, []

    if request["to_signup_id"] is None or request["from_shift_id"] is None:
        cur.execute("SELECT * FROM swap_requests WHERE id = %s FOR UPDATE", (request_id,))
        return cur.fetchone(), []

    signup_ids = [request["from_signup_id"], request["to_signup_id"]]
    _lock_ids(cur, "shifts", [request["from_shift_id"], request["to_shift_id"]])
    cur.execute("SELECT volunteer_id FROM signups WHERE id = ANY(%s)", (signup_ids,))
    volunteer_ids = [row["volunteer_id"] for row in cur.fetchall()]
    _lock_ids(cur, "users", volunteer_ids)
    rows = _assignment_rows(cur, signup_ids, lock=True)
    cur.execute("SELECT * FROM swap_requests WHERE id = %s FOR UPDATE", (request_id,))
    return cur.fetchone(), rows


def _stale_reason(cur, request, rows):
    if request["status"] not in ACTIVE_STATUSES:
        return None
    if len(rows) != 2 or request["to_signup_id"] is None:
        return "The request does not have two bound assignments."
    by_id = {row["id"]: row for row in rows}
    source = by_id.get(request["from_signup_id"])
    target = by_id.get(request["to_signup_id"])
    if source is None or target is None:
        return "An assignment no longer exists."
    if source["volunteer_id"] == target["volunteer_id"]:
        return "A swap must involve two different volunteers."
    if source["status"] != "confirmed" or target["status"] != "confirmed":
        return "One of the assignments is no longer confirmed."
    if (source["shift_id"] != request["from_shift_id"]
            or target["shift_id"] != request["to_shift_id"]):
        return "An assignment changed after the request was created."
    now = _now(cur)
    for row in rows:
        if row["shift_status"] not in ("open", "full") or row["start_at"] <= now:
            return "A shift has started or is no longer available."
    if source["shift_id"] == target["shift_id"]:
        return "Both assignments must be on different shifts."
    return None


def _now(cur):
    if cur is None:
        return query("SELECT clock_timestamp() AS value", one=True)["value"]
    cur.execute("SELECT clock_timestamp() AS value")
    return cur.fetchone()["value"]


def _release_reservations(cur, request_id):
    cur.execute("DELETE FROM swap_request_assignments WHERE request_id = %s", (request_id,))


def mark_stale_for_signup(cur, signup_id):
    """Release any active request tied to a signup that just changed."""
    cur.execute(
        """UPDATE swap_requests
           SET status = 'stale', closed_at = now()
           WHERE id IN (
               SELECT request_id FROM swap_request_assignments WHERE signup_id = %s
           )
             AND status IN ('pending_recipient', 'pending_coordinator')
           RETURNING id""",
        (signup_id,),
    )
    request_ids = [row["id"] for row in cur.fetchall()]
    for request_id in request_ids:
        _release_reservations(cur, request_id)


def mark_stale_for_shift(cur, shift_id):
    """Release active requests when a shift is cancelled or completed."""
    cur.execute(
        """UPDATE swap_requests
           SET status = 'stale', closed_at = now()
           WHERE id IN (
               SELECT DISTINCT reservations.request_id
               FROM swap_request_assignments reservations
               JOIN signups su ON su.id = reservations.signup_id
               WHERE su.shift_id = %s
           )
             AND status IN ('pending_recipient', 'pending_coordinator')
           RETURNING id""",
        (shift_id,),
    )
    request_ids = [row["id"] for row in cur.fetchall()]
    for request_id in request_ids:
        _release_reservations(cur, request_id)


def _mark_stale(cur, request_id, message):
    cur.execute(
        """UPDATE swap_requests
           SET status = 'stale', closed_at = now()
           WHERE id = %s AND status IN ('pending_recipient', 'pending_coordinator')""",
        (request_id,),
    )
    _release_reservations(cur, request_id)
    return message


def _validate_live_request(cur, request, rows, check_eligibility=True):
    reason = _stale_reason(cur, request, rows)
    if reason:
        return reason
    ids = [request["from_signup_id"], request["to_signup_id"]]
    if request["id"] is not None:
        cur.execute(
            """SELECT count(*) AS n
               FROM swap_request_assignments
               WHERE request_id = %s AND signup_id = ANY(%s)""",
            (request["id"], ids),
        )
        if cur.fetchone()["n"] != 2:
            return "The active assignment reservation is missing."
    cur.execute(
        """SELECT 1
           FROM signups source
           JOIN signups target ON target.id = %s
           WHERE source.id = %s
             AND (
                 EXISTS (SELECT 1 FROM signups h
                         WHERE h.volunteer_id = source.volunteer_id
                           AND h.shift_id = target.shift_id AND h.id <> source.id)
                 OR EXISTS (SELECT 1 FROM signups h
                            WHERE h.volunteer_id = target.volunteer_id
                              AND h.shift_id = source.shift_id AND h.id <> target.id)
                 OR EXISTS (SELECT 1 FROM strikes st
                            WHERE st.signup_id IN (source.id, target.id))
             )
           LIMIT 1""",
        (ids[1], ids[0]),
    )
    if cur.fetchone():
        return "A destination has conflicting signup history or strike references."
    if check_eligibility:
        errors, unavailable = _known_eligibility_errors(cur, request, rows)
        if errors:
            return "Eligibility changed: " + " ".join(errors)
        if unavailable:
            raise rules.SwapEligibilityUnavailable()
    return None


def _known_eligibility_errors(cur, request, rows):
    """Run available shared checks; defer only absent Feature 1/2 checks."""
    by_id = {row["id"]: row for row in rows}
    source = by_id.get(request["from_signup_id"])
    target = by_id.get(request["to_signup_id"])
    if source is None or target is None:
        return ["An assignment no longer exists."], False
    excluded = [source["id"], target["id"]]
    errors = []
    unavailable = False
    for volunteer_row, new_signup_id in (
        (source, target["id"]),
        (target, source["id"]),
    ):
        shift = _shift_for_signup(cur, new_signup_id)
        if shift is None:
            return ["A destination shift no longer exists."], False
        if rules.spots_taken(cur, shift["id"]) > shift["capacity"]:
            return ["A destination shift exceeds its capacity."], False
        try:
            errors.extend(rules.swap_eligibility_errors(
                cur, {"id": volunteer_row["volunteer_id"]}, shift, excluded
            ))
        except rules.SwapEligibilityUnavailable as error:
            errors.extend(error.errors)
            unavailable = True
    return errors, unavailable


def _stale_conflicts(signup_ids):
    """Release reservations held by requests whose assignments have gone stale."""
    request_ids = query(
        """SELECT DISTINCT request_id
           FROM swap_request_assignments
           WHERE signup_id = ANY(%s)
           ORDER BY request_id""",
        (list(signup_ids),),
    )
    for item in request_ids:
        with transaction() as cur:
            request, rows = _lock_request(cur, item["request_id"])
            try:
                reason = _validate_live_request(cur, request, rows)
            except rules.SwapEligibilityUnavailable:
                continue
            if reason:
                _mark_stale(cur, request["id"], reason)


def _cleanup_for_volunteer(volunteer_id):
    request_ids = query(
        """SELECT DISTINCT sr.id
           FROM swap_requests sr
           JOIN swap_request_assignments reservation ON reservation.request_id = sr.id
           JOIN signups su ON su.id = reservation.signup_id
           WHERE su.volunteer_id = %s
             AND sr.status IN ('pending_recipient', 'pending_coordinator')
           ORDER BY sr.id""",
        (volunteer_id,),
    )
    stale_count = 0
    unavailable_count = 0
    for item in request_ids:
        with transaction() as cur:
            request, rows = _lock_request(cur, item["id"])
            try:
                reason = _validate_live_request(cur, request, rows)
            except rules.SwapEligibilityUnavailable:
                unavailable_count += 1
                continue
            if reason:
                _mark_stale(cur, request["id"], reason)
                stale_count += 1
    return stale_count, unavailable_count


def _cleanup_all_active_requests():
    request_ids = query(
        """SELECT id FROM swap_requests
           WHERE status IN ('pending_recipient', 'pending_coordinator')
           ORDER BY id"""
    )
    stale_count = 0
    unavailable_count = 0
    for item in request_ids:
        with transaction() as cur:
            request, rows = _lock_request(cur, item["id"])
            try:
                reason = _validate_live_request(cur, request, rows)
            except rules.SwapEligibilityUnavailable:
                unavailable_count += 1
                continue
            if reason:
                _mark_stale(cur, request["id"], reason)
                stale_count += 1
    return stale_count, unavailable_count


def _load_signup_for_owner(signup_id, volunteer_id):
    row = query(
        """SELECT su.id, su.shift_id, su.volunteer_id, su.status,
                  sh.status AS shift_status, sh.start_at, sh.end_at,
                  sh.school_id, sc.name AS school_name, hr.activity,
                  sh.start_at AT TIME ZONE 'America/Los_Angeles' AS start_local,
                  sh.end_at AT TIME ZONE 'America/Los_Angeles' AS end_local
           FROM signups su
           JOIN shifts sh ON sh.id = su.shift_id
           JOIN schools sc ON sc.id = sh.school_id
           LEFT JOIN help_requests hr ON hr.id = sh.request_id
           WHERE su.id = %s""",
        (signup_id,),
        one=True,
    )
    if row is None:
        raise NotFound()
    if row["volunteer_id"] != volunteer_id:
        abort(403)
    return row


def _eligible_source(row):
    return (
        row["status"] == "confirmed"
        and row["shift_status"] in ("open", "full")
        and row["start_at"] > _now(None)
    )


def _target_options(source_signup_id, requester_id):
    return query(
        """SELECT su.id AS signup_id, u.display_name,
                  sh.start_at AT TIME ZONE 'America/Los_Angeles' AS start_local,
                  sh.end_at AT TIME ZONE 'America/Los_Angeles' AS end_local,
                  sc.name AS school_name, hr.activity
           FROM signups su
           JOIN users u ON u.id = su.volunteer_id
           JOIN shifts sh ON sh.id = su.shift_id
           JOIN schools sc ON sc.id = sh.school_id
           LEFT JOIN help_requests hr ON hr.id = sh.request_id
           WHERE su.status = 'confirmed'
             AND su.volunteer_id <> %s
             AND su.id <> %s
             AND sh.id <> (SELECT shift_id FROM signups WHERE id = %s)
             AND sh.status IN ('open', 'full')
             AND sh.start_at > clock_timestamp()
             AND EXISTS (
                 SELECT 1 FROM clearances c
                 WHERE c.volunteer_id = %s
                   AND c.expires_on >= (clock_timestamp() AT TIME ZONE 'America/Los_Angeles')::date
             )
             AND NOT EXISTS (
                 SELECT 1 FROM unnest(sc.required_clearances) AS req(type)
                 WHERE NOT EXISTS (
                     SELECT 1 FROM clearances c
                     WHERE c.volunteer_id = %s AND c.type = req.type
                       AND c.expires_on >= (sh.start_at AT TIME ZONE 'America/Los_Angeles')::date
                 )
             )
             AND NOT EXISTS (
                 SELECT 1 FROM swap_request_assignments r WHERE r.signup_id = su.id
             )
           ORDER BY sh.start_at, sc.name, u.display_name""",
        (requester_id, source_signup_id, source_signup_id, requester_id, requester_id),
    )


def create_swap_request(source_signup_id, target_signup_id, requester_id):
    """Create a two-sided reservation after locking and validating both rows."""
    if source_signup_id == target_signup_id:
        raise SwapConflict("Choose a different volunteer's signup.")
    _stale_conflicts([source_signup_id, target_signup_id])

    def create_transaction(cur):
        cur.execute(
            """SELECT su.id, su.shift_id, su.volunteer_id
               FROM signups su WHERE su.id = ANY(%s) ORDER BY su.id""",
            ([source_signup_id, target_signup_id],),
        )
        initial = cur.fetchall()
        if len(initial) != 2:
            raise NotFound()
        _lock_ids(cur, "shifts", [row["shift_id"] for row in initial])
        volunteer_ids = [row["volunteer_id"] for row in initial]
        _lock_ids(cur, "users", volunteer_ids)
        rows = _assignment_rows(cur, [source_signup_id, target_signup_id], lock=True)
        by_id = {row["id"]: row for row in rows}
        source = by_id.get(source_signup_id)
        target = by_id.get(target_signup_id)
        if source is None or target is None:
            raise NotFound()
        initial_by_id = {row["id"]: row for row in initial}
        if any(row["shift_id"] != initial_by_id[row["id"]]["shift_id"] for row in rows):
            raise SwapConflict("An assignment changed while the request was processing. Please reload.")
        if source["volunteer_id"] != requester_id:
            abort(403)
        if source["volunteer_id"] == target["volunteer_id"]:
            raise SwapConflict("A swap must involve two different volunteers.")
        if (
            source["status"] != "confirmed"
            or target["status"] != "confirmed"
            or source["shift_status"] not in ("open", "full")
            or target["shift_status"] not in ("open", "full")
            or source["start_at"] <= _now(cur)
            or target["start_at"] <= _now(cur)
            or source["shift_id"] == target["shift_id"]
        ):
            raise SwapConflict("Both assignments must be confirmed future shifts.")

        collision = _validate_live_request(
            cur,
            {
                "id": None,
                "from_signup_id": source_signup_id,
                "to_signup_id": target_signup_id,
                "from_shift_id": source["shift_id"],
                "to_shift_id": target["shift_id"],
                "status": "pending_recipient",
            },
            rows,
            check_eligibility=False,
        )
        if collision:
            raise SwapConflict(collision)

        cur.execute(
            """INSERT INTO swap_requests
                   (from_signup_id, to_signup_id, from_shift_id, to_shift_id, status)
               VALUES (%s, %s, %s, %s, 'pending_recipient')
               RETURNING id""",
            (source_signup_id, target_signup_id, source["shift_id"], target["shift_id"]),
        )
        request_id = cur.fetchone()["id"]
        cur.execute(
            """INSERT INTO swap_request_assignments (signup_id, request_id)
               VALUES (%s, %s), (%s, %s)""",
            (source_signup_id, request_id, target_signup_id, request_id),
        )
        return request_id

    try:
        return run_transaction_with_retry(create_transaction)
    except UniqueViolation as error:
        if error.diag.constraint_name != "swap_request_assignments_pkey":
            raise
        raise SwapConflict(
            "One of these assignments is already reserved by another active swap request."
        ) from error


def _respond(request_id, volunteer_id, action):
    with transaction() as cur:
        request, rows = _lock_request(cur, request_id)
        if request["status"] not in ACTIVE_STATUSES:
            raise SwapConflict("This swap request is no longer active.")
        target = next((row for row in rows if row["id"] == request["to_signup_id"]), None)
        if target is None or target["volunteer_id"] != volunteer_id:
            abort(403)
        if len(rows) != 2:
            _mark_stale(cur, request_id, "The request has no valid target assignment.")
            return "stale"
        expected_status = (
            "pending_coordinator" if action == "withdraw_consent"
            else "pending_recipient"
        )
        if request["status"] != expected_status:
            raise SwapConflict("This response is not available in the current request state.")
        reason = _validate_live_request(
            cur, request, rows, check_eligibility=False
        )
        if reason:
            _mark_stale(cur, request_id, reason)
            return "stale"
        if action == "accept":
            cur.execute(
                """UPDATE swap_requests
                   SET status = 'pending_coordinator', recipient_responded_at = now()
                   WHERE id = %s""",
                (request_id,),
            )
            return "accepted"
        cur.execute(
            """UPDATE swap_requests
               SET status = 'declined', recipient_responded_at = now(), closed_at = now()
               WHERE id = %s""",
            (request_id,),
        )
        _release_reservations(cur, request_id)
        return "declined"


def withdraw_swap_request(request_id, volunteer_id):
    with transaction() as cur:
        request, rows = _lock_request(cur, request_id)
        if request["status"] not in ACTIVE_STATUSES:
            raise SwapConflict("This swap request is no longer active.")
        source = next((row for row in rows if row["id"] == request["from_signup_id"]), None)
        if source is None or source["volunteer_id"] != volunteer_id:
            abort(403)
        cur.execute(
            """UPDATE swap_requests SET status = 'withdrawn', closed_at = now()
               WHERE id = %s""",
            (request_id,),
        )
        _release_reservations(cur, request_id)
        return "withdrawn"


def withdraw_recipient_consent(request_id, volunteer_id):
    return _respond(request_id, volunteer_id, "withdraw_consent")


def coordinator_reject(request_id, coordinator_id, reason):
    with transaction() as cur:
        request, rows = _lock_request(cur, request_id)
        if request["status"] != "pending_coordinator":
            raise SwapConflict("Only accepted requests can be decided.")
        stale = _validate_live_request(
            cur, request, rows, check_eligibility=False
        )
        if stale:
            _mark_stale(cur, request_id, stale)
            return "stale"
        cur.execute(
            """UPDATE swap_requests
               SET status = 'rejected', decided_by = %s, decided_at = now(),
                   closed_at = now(), rejection_reason = %s
               WHERE id = %s""",
            (coordinator_id, reason.strip(), request_id),
        )
        _release_reservations(cur, request_id)
        return "rejected"


def coordinator_approve(request_id, coordinator_id):
    def approve_transaction(cur):
        request, rows = _lock_request(cur, request_id)
        if request["status"] != "pending_coordinator":
            raise SwapConflict("Only accepted requests can be decided.")
        try:
            stale = _validate_live_request(cur, request, rows)
        except rules.SwapEligibilityUnavailable:
            return "unavailable"
        if stale:
            _mark_stale(cur, request_id, stale)
            return "stale"

        by_id = {row["id"]: row for row in rows}
        source = by_id[request["from_signup_id"]]
        target = by_id[request["to_signup_id"]]

        # Different volunteers mean the existing (shift_id, volunteer_id)
        # unique keys remain distinct. Destination collisions were checked.
        cur.execute(
            "UPDATE signups SET shift_id = %s WHERE id = %s",
            (target["shift_id"], source["id"]),
        )
        cur.execute(
            "UPDATE signups SET shift_id = %s WHERE id = %s",
            (source["shift_id"], target["id"]),
        )
        cur.execute(
            """UPDATE swap_requests
               SET status = 'approved', decided_by = %s, decided_at = now(),
                   closed_at = now()
               WHERE id = %s""",
            (coordinator_id, request_id),
        )
        _release_reservations(cur, request_id)
        return "approved"

    return run_transaction_with_retry(approve_transaction)


def _shift_for_signup(cur, signup_id):
    cur.execute(
        """SELECT sh.*, sc.name AS school_name,
                  sh.start_at <= clock_timestamp() AS started,
                  sh.end_at <= clock_timestamp() AS ended,
                  sh.start_at - clock_timestamp() < make_interval(hours => %s) AS starts_soon
           FROM signups su JOIN shifts sh ON sh.id = su.shift_id
           JOIN schools sc ON sc.id = sh.school_id
           WHERE su.id = %s""",
        (rules.LATE_CANCEL_HOURS, signup_id),
    )
    return cur.fetchone()


@bp.route("/swaps")
@role_required("volunteer")
def index():
    rows = query(
        """SELECT sr.id, sr.status, sr.created_at, sr.rejection_reason,
                  source_user.display_name AS requester_name,
                  target_user.display_name AS recipient_name,
                  source_school.name AS source_school,
                  target_school.name AS target_school,
                  source_hr.activity AS source_activity,
                  target_hr.activity AS target_activity,
                  source_shift.start_at AT TIME ZONE 'America/Los_Angeles' AS source_start,
                  target_shift.start_at AT TIME ZONE 'America/Los_Angeles' AS target_start,
                  source_signup.volunteer_id AS requester_id,
                  target_signup.volunteer_id AS recipient_id
           FROM swap_requests sr
           JOIN signups source_signup ON source_signup.id = sr.from_signup_id
           JOIN signups target_signup ON target_signup.id = sr.to_signup_id
           JOIN users source_user ON source_user.id = source_signup.volunteer_id
           JOIN users target_user ON target_user.id = target_signup.volunteer_id
           JOIN shifts source_shift ON source_shift.id = sr.from_shift_id
           JOIN shifts target_shift ON target_shift.id = sr.to_shift_id
           JOIN schools source_school ON source_school.id = source_shift.school_id
           JOIN schools target_school ON target_school.id = target_shift.school_id
           LEFT JOIN help_requests source_hr ON source_hr.id = source_shift.request_id
           LEFT JOIN help_requests target_hr ON target_hr.id = target_shift.request_id
           WHERE source_signup.volunteer_id = %(user)s
              OR target_signup.volunteer_id = %(user)s
           ORDER BY sr.created_at DESC""",
        {"user": g.user["id"]},
    )
    return render_template("swaps/index.html", requests=rows, action_form=ActionForm())


@bp.route("/swaps/request/<int:signup_id>", methods=["GET", "POST"])
@role_required("volunteer")
def create_request(signup_id):
    source = _load_signup_for_owner(signup_id, g.user["id"])
    if not _eligible_source(source):
        abort(409, description="Only confirmed future assignments can be swapped.")
    options = _target_options(signup_id, g.user["id"])
    form = SwapRequestForm()
    form.target_signup_id.choices = [
        (row["signup_id"], (
            f'{row["display_name"] or "Volunteer"} — {row["school_name"]}, '
            f'{row["start_local"].strftime("%b %d %H:%M")} '
            f'({row["activity"] or "Shift"})'
        ))
        for row in options
    ]
    if form.validate_on_submit():
        try:
            request_id = create_swap_request(
                signup_id, form.target_signup_id.data, g.user["id"]
            )
        except SwapConflict as error:
            flash(str(error), "error")
        except TransactionRetriesExhausted:
            abort(503, description="Concurrent updates prevented the request; please try again.")
        else:
            flash("Swap request sent to the other volunteer for consent.", "success")
            return redirect(url_for("swaps.index"))
    return render_template(
        "swaps/create.html", source=source, options=options, form=form,
    )


@bp.route("/swaps/<int:request_id>/accept", methods=["POST"])
@role_required("volunteer")
def accept(request_id):
    if not ActionForm().validate_on_submit():
        abort(400)
    try:
        result = _respond(request_id, g.user["id"], "accept")
    except SwapConflict as error:
        abort(409, description=str(error))
    flash("You accepted the swap request. It is now waiting for coordinator review."
          if result == "accepted" else "This request is stale and no longer active.",
          "success" if result == "accepted" else "error")
    return redirect(url_for("swaps.index"))


@bp.route("/swaps/<int:request_id>/decline", methods=["POST"])
@role_required("volunteer")
def decline(request_id):
    if not ActionForm().validate_on_submit():
        abort(400)
    try:
        result = _respond(request_id, g.user["id"], "decline")
    except SwapConflict as error:
        abort(409, description=str(error))
    flash(
        "Swap request declined." if result == "declined"
        else "This request became stale and is no longer active.",
        "success" if result == "declined" else "error",
    )
    return redirect(url_for("swaps.index"))


@bp.route("/swaps/<int:request_id>/withdraw", methods=["POST"])
@role_required("volunteer")
def withdraw(request_id):
    if not ActionForm().validate_on_submit():
        abort(400)
    try:
        withdraw_swap_request(request_id, g.user["id"])
    except SwapConflict as error:
        abort(409, description=str(error))
    flash("Swap request withdrawn.", "success")
    return redirect(url_for("swaps.index"))


@bp.route("/swaps/<int:request_id>/consent/withdraw", methods=["POST"])
@role_required("volunteer")
def withdraw_consent(request_id):
    if not ActionForm().validate_on_submit():
        abort(400)
    try:
        result = withdraw_recipient_consent(request_id, g.user["id"])
    except SwapConflict as error:
        abort(409, description=str(error))
    flash(
        "Your consent was withdrawn; the swap request is closed."
        if result == "declined"
        else "This request became stale and is no longer active.",
        "success" if result == "declined" else "error",
    )
    return redirect(url_for("swaps.index"))


@bp.route("/swaps/coordinator")
@role_required("coordinator")
def coordinator_queue():
    rows = query(
        """SELECT sr.id, sr.status, sr.created_at,
                  sr.rejection_reason,
                  requester.display_name AS requester_name,
                  recipient.display_name AS recipient_name,
                  source_school.name AS source_school,
                  target_school.name AS target_school,
                  source_hr.activity AS source_activity,
                  target_hr.activity AS target_activity,
                  source_shift.start_at AT TIME ZONE 'America/Los_Angeles' AS source_start,
                  target_shift.start_at AT TIME ZONE 'America/Los_Angeles' AS target_start
           FROM swap_requests sr
           JOIN signups source_signup ON source_signup.id = sr.from_signup_id
           LEFT JOIN signups target_signup ON target_signup.id = sr.to_signup_id
           JOIN users requester ON requester.id = source_signup.volunteer_id
           LEFT JOIN users recipient ON recipient.id = target_signup.volunteer_id
           LEFT JOIN shifts source_shift ON source_shift.id = COALESCE(sr.from_shift_id, source_signup.shift_id)
           LEFT JOIN shifts target_shift ON target_shift.id = sr.to_shift_id
           LEFT JOIN schools source_school ON source_school.id = source_shift.school_id
           LEFT JOIN schools target_school ON target_school.id = target_shift.school_id
           LEFT JOIN help_requests source_hr ON source_hr.id = source_shift.request_id
           LEFT JOIN help_requests target_hr ON target_hr.id = target_shift.request_id
           WHERE sr.status = 'pending_coordinator'
           ORDER BY sr.created_at""",
    )
    return render_template(
        "swaps/coordinator.html", requests=rows,
        action_form=ActionForm(), reject_form=RejectSwapForm(),
    )


@bp.route("/swaps/cleanup", methods=["POST"])
@role_required("volunteer", "coordinator")
def cleanup():
    if not ActionForm().validate_on_submit():
        abort(400)
    if g.user["role"] == "coordinator":
        stale_count, unavailable_count = _cleanup_all_active_requests()
    else:
        stale_count, unavailable_count = _cleanup_for_volunteer(g.user["id"])
    if stale_count:
        flash(f"Closed {stale_count} stale swap request(s) and released their reservations.",
              "success")
    elif unavailable_count:
        flash("Some requests could not be fully checked because required eligibility "
              "validators are not integrated yet. Their reservations remain active.",
              "error")
    else:
        flash("No stale swap requests needed cleanup.", "success")
    destination = (
        "swaps.coordinator_queue" if g.user["role"] == "coordinator"
        else "swaps.index"
    )
    return redirect(url_for(destination))


@bp.route("/swaps/<int:request_id>/coordinator/approve", methods=["POST"])
@role_required("coordinator")
def approve(request_id):
    if not ActionForm().validate_on_submit():
        abort(400)
    try:
        result = coordinator_approve(request_id, g.user["id"])
    except SwapConflict as error:
        abort(409, description=str(error))
    except TransactionRetriesExhausted:
        abort(503, description="Concurrent updates prevented approval; please try again.")
    if result == "approved":
        flash("Swap approved and assignments exchanged.", "success")
    elif result == "unavailable":
        flash("Approval is temporarily unavailable until travel-buffer and signup-block "
              "eligibility validators are integrated. The request remains pending.",
              "error")
    else:
        flash("The swap became stale; its assignments were not changed.", "error")
    return redirect(url_for("swaps.coordinator_queue"))


@bp.route("/swaps/<int:request_id>/coordinator/reject", methods=["POST"])
@role_required("coordinator")
def reject(request_id):
    form = RejectSwapForm()
    if not form.validate_on_submit():
        abort(400)
    try:
        result = coordinator_reject(
            request_id, g.user["id"], form.reason.data
        )
    except SwapConflict as error:
        abort(409, description=str(error))
    flash("Swap request rejected." if result == "rejected"
          else "The swap became stale and was closed.", "success")
    return redirect(url_for("swaps.coordinator_queue"))
