"""Sign-up business rules (PRD, "Business rules").

Every function here takes a cursor and runs inside the caller's
transaction (see db.transaction()). The routes in signups.py only open the
transaction and call these.

Locking, so that two requests at the same moment can't both succeed:
  - The shift row is locked first (SELECT ... FOR UPDATE). Everything that
    changes a shift's sign-ups (sign up, cancel, promote) takes this lock,
    so they run one at a time per shift.
  - Then the volunteer's user row is locked. That stops one volunteer
    signing up for two overlapping shifts at once from two browser tabs.
  - Always shift first, then volunteer. Promotions across different shifts
    can still deadlock on volunteer locks, so cancellation routes retry the
    whole transaction if PostgreSQL detects one.

Phase 2 eligibility checks, including travel and the strike block, live in
eligibility_errors().
"""
import logging

from flask import current_app
from werkzeug.exceptions import NotFound

from .volunteer_status import volunteer_statuses

log = logging.getLogger(__name__)

LATE_CANCEL_HOURS = 24          # rule 7 (placeholder to confirm with the coordinator)
STRIKE_THRESHOLD = 3            # rule 8 (placeholder to confirm with the coordinator)
STRIKE_LOOKBACK_DAYS = 60       # rule 8 (placeholder to confirm with the coordinator)
SIGNUP_BLOCK_DAYS = 14          # rule 8 (placeholder to confirm with the coordinator)
ACTIVE_SIGNUP = ("confirmed", "waitlisted")
# Statuses that take up one of the shift's spots.
TAKES_A_SPOT = ("confirmed", "present", "no_show")


class SignupRefused(Exception):
    """A rule said no. The message is shown to the volunteer."""


class SwapEligibilityUnavailable(Exception):
    """A required shared swap validator is not available on this branch."""

    def __init__(self, errors=()):
        self.errors = errors
        super().__init__("Swap eligibility validation is temporarily unavailable.")


# ---------- loading and locking ----------

def lock_shift(cur, shift_id):
    """Lock the shift row until the transaction ends. 404 if it doesn't exist."""
    cur.execute(
        """SELECT sh.*, s.name AS school_name,
                  sh.start_at <= now() AS started,
                  sh.end_at <= now() AS ended,
                  sh.start_at - now() < make_interval(hours => %s) AS starts_soon
           FROM shifts sh JOIN schools s ON s.id = sh.school_id
           WHERE sh.id = %s
           FOR UPDATE OF sh""",
        (LATE_CANCEL_HOURS, shift_id),
    )
    shift = cur.fetchone()
    if shift is None:
        raise NotFound()
    return shift


def lock_volunteer(cur, volunteer_id):
    cur.execute("SELECT id, email, role, status FROM users WHERE id = %s FOR UPDATE", (volunteer_id,))
    return cur.fetchone()


def expire_waitlists(cur):
    """Rule 12: once a shift has started, its waitlist is over."""
    cur.execute(
        """UPDATE signups SET status = 'cancelled'
           WHERE status = 'waitlisted'
             AND shift_id IN (SELECT id FROM shifts WHERE start_at <= now())"""
    )


# ---------- the checks (each returns an error message, or None) ----------

def check_shift_open(shift):
    if shift["status"] not in ("open", "full"):
        return f"This shift is {shift['status']} and isn't taking sign-ups."
    if shift["started"]:
        return "This shift has already started."
    return None


def check_clearance(cur, volunteer, shift):
    """Rule 1: every clearance the school requires, unexpired on the shift date."""
    # Status is derived from unexpired clearances, never read from the stored
    # users.status column, which goes stale when a clearance expires.
    if volunteer_statuses([volunteer["id"]]).get(volunteer["id"]) != "active":
        return "Your account is pending until the coordinator records your clearances."
    cur.execute(
        """SELECT req.type
           FROM shifts sh
           JOIN schools s ON s.id = sh.school_id,
                unnest(s.required_clearances) AS req(type)
           WHERE sh.id = %s
             AND NOT EXISTS (
                 SELECT 1 FROM clearances c
                 WHERE c.volunteer_id = %s AND c.type = req.type
                   AND c.expires_on >= (sh.start_at AT TIME ZONE 'America/Los_Angeles')::date)
           ORDER BY req.type""",
        (shift["id"], volunteer["id"]),
    )
    missing = [row["type"].replace("_", " ") for row in cur.fetchall()]
    if missing:
        return (f"{shift['school_name']} requires a {' and '.join(missing)} clearance "
                "that is valid on the shift date.")
    return None


def check_overlap(cur, volunteer_id, shift, exclude_signup_ids=()):
    """Rule 3: no other confirmed or waitlisted sign-up whose times overlap.
    Back-to-back is fine (one ends at 11:00, the next starts at 11:00)."""
    cur.execute(
        """SELECT s.name AS school_name,
                  to_char(o.start_at AT TIME ZONE 'America/Los_Angeles', 'Mon DD, HH24:MI') AS starts,
                  to_char(o.end_at AT TIME ZONE 'America/Los_Angeles', 'HH24:MI') AS ends
           FROM signups su
           JOIN shifts o ON o.id = su.shift_id
           JOIN schools s ON s.id = o.school_id
           WHERE su.volunteer_id = %s
             AND su.status IN ('confirmed', 'waitlisted')
             AND NOT (su.id = ANY(%s))
             AND o.status <> 'cancelled'
             AND o.id <> %s
             AND o.start_at < %s AND %s < o.end_at
           LIMIT 1""",
        (volunteer_id, list(exclude_signup_ids), shift["id"],
         shift["end_at"], shift["start_at"]),
    )
    clash = cur.fetchone()
    if clash:
        return (f"This overlaps your shift at {clash['school_name']} "
                f"({clash['starts']}–{clash['ends']}).")
    return None


def swap_eligibility_errors(cur, volunteer, shift, exclude_signup_ids):
    """Validate a destination while ignoring the assignments being exchanged."""
    if not callable(check_travel_buffer) or not callable(check_signup_block):
        raise SwapEligibilityUnavailable()
    errors = [
        check_shift_open(shift),
        check_clearance(cur, volunteer, shift),
        check_overlap(cur, volunteer["id"], shift, exclude_signup_ids),
        check_signup_block(cur, volunteer["id"]),
        check_travel_buffer(cur, volunteer["id"], shift, exclude_signup_ids),
    ]
    return [error for error in errors if error]


def check_signup_block(cur, volunteer_id):
    """Rule 8: reject new sign-ups while a volunteer's temporary block is active."""
    cur.execute(
        """SELECT blocked_until > clock_timestamp() AS blocked,
                  to_char(blocked_until AT TIME ZONE 'America/Los_Angeles',
                          'Mon DD at HH12:MI AM') AS expires_at
           FROM users
           WHERE id = %s""",
        (volunteer_id,),
    )
    row = cur.fetchone()
    if row and row["blocked"]:
        return (f"New sign-ups are temporarily blocked until {row['expires_at']} "
                "Pacific Time because of recent no-shows or late cancellations.")
    return None


def _block_time(cur):
    cur.execute("SELECT clock_timestamp() AS block_time")
    return cur.fetchone()["block_time"]


def apply_strike_block(cur, volunteer_id):
    """Start a block at the strike threshold; caller holds the volunteer lock."""
    # Transaction time can predate a wait for the volunteer lock.
    block_time = _block_time(cur)
    cur.execute(
        """SELECT count(*) AS n
           FROM strikes
           WHERE volunteer_id = %s
             AND created_at >= %s - make_interval(days => %s)
             AND created_at <= %s""",
        (volunteer_id, block_time, STRIKE_LOOKBACK_DAYS, block_time),
    )
    if cur.fetchone()["n"] < STRIKE_THRESHOLD:
        return

    # Do not extend an existing block; an expired block can be applied again
    # when a later qualifying strike still meets the threshold.
    cur.execute(
        """UPDATE users
           SET blocked_at = %s,
               blocked_until = %s + make_interval(days => %s)
           WHERE id = %s AND (blocked_until IS NULL OR blocked_until <= %s)""",
        (block_time, block_time, SIGNUP_BLOCK_DAYS, volunteer_id, block_time),
    )


def reverse_block_if_below_threshold(cur, volunteer_id):
    """Undo a block only if no remaining strikes justified it during the block.

    Check the start and each later strike, so ordinary aging cannot undo a
    valid block and later strikes can replace a corrected original strike.
    """
    cur.execute(
        """SELECT blocked_until > clock_timestamp() AS active, blocked_at
           FROM users
           WHERE id = %s""",
        (volunteer_id,),
    )
    block = cur.fetchone()
    if not block or not block["active"]:
        return

    if block["blocked_at"] is None:
        log.warning(
            "Cannot automatically reverse active signup block for volunteer %s: "
            "block start is unknown; retaining until expiry.",
            volunteer_id,
        )
        return

    cur.execute(
        """SELECT EXISTS (
               SELECT 1
               FROM (
                   SELECT %s::timestamptz AS checked_at
                   UNION ALL
                   SELECT created_at FROM strikes
                   WHERE volunteer_id = %s
                     AND created_at > %s AND created_at <= clock_timestamp()
               ) AS moments
               WHERE (
                   SELECT count(*) FROM strikes
                   WHERE volunteer_id = %s
                     AND created_at >= moments.checked_at - make_interval(days => %s)
                     AND created_at <= moments.checked_at
               ) >= %s
           ) AS justified""",
        (block["blocked_at"], volunteer_id, block["blocked_at"], volunteer_id,
         STRIKE_LOOKBACK_DAYS, STRIKE_THRESHOLD),
    )
    if not cur.fetchone()["justified"]:
        cur.execute(
            """UPDATE users SET blocked_until = NULL, blocked_at = NULL
               WHERE id = %s AND blocked_until > clock_timestamp()""",
            (volunteer_id,),
        )


def check_travel_buffer(cur, volunteer_id, shift, exclude_signup_ids=()):
    """Rule 4: different-school shifts need the configured travel gap."""
    buffer_minutes = current_app.config["TRAVEL_BUFFER_MINUTES"]
    cur.execute(
        """SELECT s.name AS school_name,
                  to_char(other.start_at AT TIME ZONE 'America/Los_Angeles', 'Mon DD, HH24:MI') AS starts,
                  to_char(other.end_at AT TIME ZONE 'America/Los_Angeles', 'HH24:MI') AS ends
           FROM signups su
           JOIN shifts other ON other.id = su.shift_id
           JOIN schools s ON s.id = other.school_id
           WHERE su.volunteer_id = %s
             AND su.status IN ('confirmed', 'waitlisted')
             AND NOT (su.id = ANY(%s))
             AND other.status <> 'cancelled'
             AND other.school_id <> %s
             AND other.id <> %s
             AND (
                 (other.end_at <= %s
                  AND other.end_at > %s - make_interval(mins => %s))
                 OR
                 (other.start_at >= %s
                  AND other.start_at < %s + make_interval(mins => %s))
             )
           LIMIT 1""",
        (volunteer_id, list(exclude_signup_ids), shift["school_id"], shift["id"],
         shift["start_at"], shift["start_at"], buffer_minutes,
         shift["end_at"], shift["end_at"], buffer_minutes),
    )
    clash = cur.fetchone()
    if clash:
        return (f"Insufficient travel time between shifts. Your shift at {clash['school_name']} "
                f"({clash['starts']}–{clash['ends']}) requires at least {buffer_minutes} "
                "minutes of travel time between shifts at different schools.")
    return None


def eligibility_errors(cur, volunteer, shift):
    """All the checks a volunteer must pass to hold a place on this shift.
    Used for both signing up and waitlist promotion."""
    errors = [
        check_shift_open(shift),
        check_clearance(cur, volunteer, shift),
        check_overlap(cur, volunteer["id"], shift),
        check_signup_block(cur, volunteer["id"]),
        check_travel_buffer(cur, volunteer["id"], shift),
    ]
    return [e for e in errors if e]


# ---------- counting and shift status ----------

def spots_taken(cur, shift_id):
    cur.execute(
        "SELECT count(*) AS n FROM signups WHERE shift_id = %s "
        "AND status IN ('confirmed', 'present', 'no_show')",
        (shift_id,),
    )
    return cur.fetchone()["n"]


def sync_shift_status(cur, shift_id):
    """Mark the shift full or open to match its confirmed sign-ups."""
    cur.execute(
        """UPDATE shifts SET status = CASE
               WHEN (SELECT count(*) FROM signups
                     WHERE shift_id = %s AND status IN ('confirmed', 'present', 'no_show')) >= capacity
               THEN 'full' ELSE 'open' END
           WHERE id = %s AND status IN ('open', 'full')""",
        (shift_id, shift_id),
    )


def waitlist_position(cur, signup_id):
    """1 = next in line."""
    cur.execute(
        """SELECT count(*) AS n FROM signups w, signups me
           WHERE me.id = %s AND w.shift_id = me.shift_id AND w.status = 'waitlisted'
             AND (w.created_at, w.id) <= (me.created_at, me.id)""",
        (signup_id,),
    )
    return cur.fetchone()["n"]


# ---------- actions ----------

def sign_up(cur, volunteer_id, shift_id):
    """Sign a volunteer up. Returns (signup_id, "confirmed" or "waitlisted").
    Raises SignupRefused with a message if a rule says no."""
    shift = lock_shift(cur, shift_id)
    volunteer = lock_volunteer(cur, volunteer_id)

    cur.execute("SELECT * FROM signups WHERE shift_id = %s AND volunteer_id = %s",
                (shift_id, volunteer_id))
    existing = cur.fetchone()
    if existing and existing["status"] in ACTIVE_SIGNUP:
        raise SignupRefused(f"You're already {existing['status']} for this shift.")
    if existing and existing["status"] in ("present", "no_show"):
        raise SignupRefused("Attendance has already been recorded for this shift.")

    errors = eligibility_errors(cur, volunteer, shift)
    if errors:
        raise SignupRefused(" ".join(errors))

    # Rule 2: a free spot means confirmed; otherwise join the waitlist.
    status = "confirmed" if spots_taken(cur, shift_id) < shift["capacity"] else "waitlisted"

    if existing:
        # Rule 11: rejoining reuses the same row (shift_id + volunteer_id is
        # UNIQUE) and resets created_at, so they go to the back of the line.
        cur.execute(
            "UPDATE signups SET status = %s, created_at = now() WHERE id = %s RETURNING id",
            (status, existing["id"]),
        )
    else:
        cur.execute(
            "INSERT INTO signups (shift_id, volunteer_id, status) VALUES (%s, %s, %s) RETURNING id",
            (shift_id, volunteer_id, status),
        )
    signup_id = cur.fetchone()["id"]
    sync_shift_status(cur, shift_id)
    return signup_id, status


def cancel_signup(cur, signup_id, by_coordinator=False):
    """Cancel a sign-up, record a late cancel (rule 7), and promote from the
    waitlist if a confirmed spot opened (rule 5).

    Returns {"late": bool, "promoted": email or None}.
    The caller checks that a volunteer only cancels their own sign-up."""
    cur.execute("SELECT shift_id, volunteer_id FROM signups WHERE id = %s", (signup_id,))
    row = cur.fetchone()
    if row is None:
        raise NotFound()
    shift = lock_shift(cur, row["shift_id"])
    lock_volunteer(cur, row["volunteer_id"])
    cur.execute("SELECT * FROM signups WHERE id = %s FOR UPDATE", (signup_id,))
    signup = cur.fetchone()
    if signup["shift_id"] != shift["id"]:
        raise SignupRefused("This assignment changed while the request was processing. Please reload.")

    if signup["status"] not in ACTIVE_SIGNUP:
        raise SignupRefused(f"This sign-up is already {signup['status'].replace('_', ' ')}.")
    if shift["started"] and not by_coordinator:
        raise SignupRefused("This shift has already started, so it can't be cancelled here. "
                            "Please contact the coordinator.")

    cur.execute("UPDATE signups SET status = 'cancelled' WHERE id = %s", (signup_id,))

    # Rule 7: a volunteer cancelling a confirmed place within 24 hours of the
    # start is a late cancel. Recorded as a strike for Phase 2 (rule 8).
    late = (signup["status"] == "confirmed" and not by_coordinator
            and shift["starts_soon"] and not shift["started"])
    if late:
        cur.execute(
            "INSERT INTO strikes (volunteer_id, signup_id, reason) "
            "VALUES (%s, %s, 'late_cancel') RETURNING id",
            (signup["volunteer_id"], signup_id),
        )
        if cur.fetchone():
            apply_strike_block(cur, signup["volunteer_id"])

    promoted = None
    if signup["status"] == "confirmed":
        promoted = promote_from_waitlist(cur, shift)
    sync_shift_status(cur, shift["id"])
    return {"late": late, "promoted": promoted}


def promote_from_waitlist(cur, shift):
    """Rule 5: give the free spot to the earliest waitlisted volunteer who
    still passes the rules. Anyone skipped stays waitlisted with the same
    created_at, so they keep their place. Returns the promoted email or None.
    Must be called with the shift already locked."""
    if spots_taken(cur, shift["id"]) >= shift["capacity"]:
        return None
    cur.execute(
        "SELECT id, volunteer_id FROM signups WHERE shift_id = %s AND status = 'waitlisted' "
        "ORDER BY created_at, id",
        (shift["id"],),
    )
    for candidate in cur.fetchall():
        volunteer = lock_volunteer(cur, candidate["volunteer_id"])
        if not eligibility_errors(cur, volunteer, shift):
            cur.execute("UPDATE signups SET status = 'confirmed' WHERE id = %s", (candidate["id"],))
            return volunteer["email"]
    return None  # nobody eligible: the spot stays open


def cancel_shift_signups(cur, shift_id):
    """When the coordinator cancels a shift, its sign-ups are cancelled too."""
    cur.execute(
        "UPDATE signups SET status = 'cancelled' "
        "WHERE shift_id = %s AND status IN ('confirmed', 'waitlisted')",
        (shift_id,),
    )
