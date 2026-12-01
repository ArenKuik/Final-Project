# VolunteerConnect — PRD

Last Updated: Nov 23 2026

## Overview

We are building a web app that lets one volunteer coordinator staff six elementary schools from a single place: teachers request help, the coordinator turns requests into shifts, cleared volunteers fill them, and teachers confirm attendance so hours are logged.

**Problem.** The coordinator who works with Anne Darling Elementary manages volunteers across six schools. Requests, sign-ups, clearances and hours are spread across separate channels, so it is hard to know who is cleared for which school, which shifts are unfilled, and who actually showed up.

**Solution.** One shared system with three roles, server-enforced permissions, and back-end rules for clearances, conflicts, waitlists, swaps and hour tallies. Data lives in PostgreSQL on Neon so it survives redeployments to Google Cloud Run.

## Goals

**Goals**

- A teacher can request help and see it staffed without emailing the coordinator.
- Only volunteers cleared for a school can sign up for its shifts.
- No volunteer is ever double-booked, including across schools.
- Confirmed hours are accurate and reportable per volunteer and per school.
- All data survives redeployment.

**Non-goals (for this project)**

- No student data of any kind: only rooms and activity types.
- No email or SMS notifications; status is shown in the app.
- No uploading of clearance documents; the coordinator records that a clearance was verified and its expiry date.
- No native mobile app; the site works in a phone browser.

**Success for the demo**

- The full loop runs end to end with separate accounts in each role.
- Every permission rule in the matrix is shown blocking a real request.
- Accounts and shifts still exist after a redeploy.

## Users and roles

| Role | Who | Main jobs |
| --- | --- | --- |
| Coordinator | The program coordinator (one account, seeded) | Creates schools and invite codes, verifies volunteer clearances, turns teacher requests into shifts, views reports across all schools |
| Teacher | Staff at one of the six schools | Submits help requests for their school, confirms attendance after each shift |
| Volunteer | Students and community members | Registers, signs up for shifts, joins waitlists, cancels, requests swaps, views their own hours |

A volunteer can be cleared for some schools and not others. A teacher belongs to exactly one school, set by the invite code they used.

## Permissions

Every rule below is checked on the server on every request, not just by hiding buttons. Any request outside these rules returns 403.

| Action | Volunteer | Teacher | Coordinator |
| --- | --- | --- | --- |
| Create schools, invite codes | No | No | Yes |
| Verify or revoke clearances | No | No | Yes |
| Submit a help request | No | Own school only; can edit and resubmit own requests when changes are requested | Yes |
| Send a request back for changes | No | No | Yes |
| Create, edit or cancel shifts | No | No | Yes |
| View shifts | Open shifts at schools they are cleared for, plus any shift they are signed up for | Own school only | All |
| Sign up, cancel, join waitlist | Self only | No | Can remove anyone |
| Request a swap | Own sign-ups only | No | Approves or rejects |
| Confirm attendance | No | Shifts at own school | Yes |
| View hours | Own only | Own school's volunteers | All |
| Reports across schools | No | Own school only | All |

**Record ownership.** A sign-up belongs to one volunteer. A help request and its shifts belong to one school. A teacher's school is fixed at registration by the invite code.

## Core workflow

```mermaid
flowchart TD
    A["Teacher<br/>Requests help"] --> B{"Coordinator<br/>Reviews request"}
    B -- needs changes --> C["Teacher<br/>Edits and resubmits"]
    C --> B
    B -- reject --> D["Request rejected"]
    B -- approve --> E["Shifts created"]
    E --> F["Volunteer<br/>Signs up"]
    F --> G{"Rules check<br/>clearance, overlap"}
    G -- fail --> H["Refused"]
    G -- pass, shift full --> I["Waitlisted"]
    G -- pass, spot open --> J["Sign-up<br/>Confirmed"]
    J -- volunteer cancels --> K["First eligible waitlisted<br/>volunteer promoted"]
    I -.-> K
    K --> J
    J --> L["Teacher<br/>Marks attendance"]
    L -- present --> M["Hours logged"]
    L -- no-show --> N["Strike recorded<br/>3 in 60 days blocks sign-ups"]
```

The coordinator can approve a help request into shifts, reject it, or send it back to the teacher with a note; the teacher edits and resubmits, and this can repeat until the request is approved or rejected. A sign-up is confirmed only when the server's rules pass and the shift has a free spot; if the volunteer passes the rules but the shift is full, they are waitlisted. When a confirmed volunteer cancels, the first waitlisted volunteer who still passes the rules is promoted automatically. Only attendance marked present turns into hours. In Phase 2, an approved swap moves a confirmed sign-up to another shift.

**Statuses.** Help request: submitted → changes_requested → submitted (repeatable) → approved or rejected. Shift: open → full → completed (closed by the coordinator after the end time, once everyone is marked; the coordinator can reopen it to open or full to correct attendance), or cancelled. Sign-up: confirmed or waitlisted → cancelled, present or no_show.

## Requirements by phase

Phase 1 is the minimum that meets the assignment; build it first and deploy it before starting Phase 2.

**Phase 1: core loop (MVP)**

- [ ] Register, log in, log out with hashed passwords; all pages except register and login require login
- [ ] Seeded coordinator; coordinator creates schools and invite codes
- [ ] Teachers register with an invite code; volunteers register and start as pending
- [ ] Pending volunteers can log in but see no shifts until they have at least one clearance
- [ ] Coordinator records clearances (type, school, expiry date) per volunteer
- [ ] Teacher submits a help request; coordinator approves it into one or more shifts, rejects it, or sends it back with a note; teacher edits and resubmits
- [ ] Volunteer signs up and cancels; capacity enforced; clearance checked
- [ ] Full shifts go to a waitlist; cancelling promotes the first eligible waitlisted volunteer
- [ ] Overlap check: no two sign-ups for the same volunteer at the same time
- [ ] Teacher confirms attendance (present / no-show); hours logged
- [ ] Volunteer sees own hours; coordinator sees hours by volunteer and school
- [ ] Deployed on Cloud Run with Neon; secrets in environment variables

**Phase 2: depth**

- [ ] Travel buffer between shifts at different schools
- [ ] No-show strikes and temporary sign-up block
- [ ] Clearance expiry warnings
- [ ] Reports: fill rate per school, understaffed schools
- [ ] Swap requests with coordinator approval (partially implemented; shared eligibility integration and runtime validation pending)

**Staffing reports.** The staffing report defaults to the next 30 Los Angeles
calendar days, including today, and supports a custom inclusive start and end
date of at most 366 inclusive calendar days. It includes upcoming open and full
shifts that have not started, and excludes cancelled, completed, and already-started
shifts. Only confirmed sign-ups count as filled positions; waitlisted, cancelled, present, and no-show
sign-ups do not count. Fill rate is confirmed positions divided by required
capacity, calculated from totals for the overall rate. A school is
understaffed when any included shift has unfilled capacity. Schools without
included shifts show "No scheduled shifts" and an N/A fill rate. Coordinators
see all schools, teachers see only their own school, and volunteers cannot
access staffing reports.

**Clearance expiry warnings.** Show warnings in the app on a volunteer's own
dashboard and on coordinator volunteer list/detail pages. Use the Los Angeles
date: more than 30 days remaining is valid, 8–30 days is expiring soon, 1–7
days is urgent, zero days expires today, and negative days is expired. A
clearance remains valid on its expiration date. These warnings are informational
and do not change signup eligibility; no email or SMS notification is sent.

## Business rules

These are the back-end checks that make this more than storing records. Each runs inside a database transaction so two simultaneous requests cannot both succeed.

1. **Clearance check.** A volunteer may sign up only if they hold every clearance the school requires, and each is unexpired on the shift date.
2. **Capacity.** A shift accepts sign-ups up to its capacity; the next person who passes the other rules goes to the waitlist.
3. **Overlap.** A volunteer cannot hold two sign-ups whose times overlap.
4. **Travel buffer (Phase 2).** Back-to-back shifts at different schools need a gap of at least N minutes (configurable, e.g. 30).
5. **Waitlist promotion.** When a confirmed volunteer cancels, waitlisted volunteers are considered in the order they joined (`created_at`), and the first one who still passes rules 1 and 3 (plus rule 4 once the travel buffer exists) and whose sign-ups are not blocked (rule 8) is promoted automatically. A skipped volunteer stays on the waitlist in the same position. If no one is eligible, the spot stays open.
6. **Swap validation (Phase 2).** A swap is approved only if both volunteers
   pass rules 1, 3 and 4 and are not blocked by rule 8 for their new shifts.
7. **Cancellation window.** Cancelling within 24 hours of the start counts as a late cancel.
8. **No-show strikes (Phase 2).** Three no-shows or late cancels in 60 days block new sign-ups for 14 days.
   The block start is recorded after the volunteer lock is acquired and used for
   attendance corrections. A correction retains the original expiry if the
   remaining strikes justified the block at its start or later during the block,
   even if those strikes have since aged out. Existing active blocks with no
   recorded start remain in effect until expiry; an attempted automatic reversal
   is logged instead of inventing a start time.
9. **Hours.** Only shifts marked present count; hours = shift end minus start.
10. **Attendance timing.** Attendance can be confirmed only after the shift has started, and can be changed until the coordinator closes the shift. The coordinator can close a shift only after its scheduled end time has passed and every confirmed volunteer is marked. The coordinator can reopen a closed shift to correct attendance, then close it again.
11. **Rejoining.** A volunteer who cancels can sign up for the same shift again. This reuses their existing signups row and sets `created_at` to now, so they go to the back of the waitlist. This is why the unique (shift_id, volunteer_id) constraint is kept: each volunteer has at most one row per shift, whatever its history.
12. **Waitlist expiry.** When a shift starts, any remaining waitlisted sign-ups become cancelled.

**Time handling.** All times are stored as `timestamptz`. Rules 7 and 10 compare against the current time in `America/Los_Angeles`, because Cloud Run runs in UTC.

**Concurrency.** Sign-up, cancel and waitlist promotion lock the shift row with `SELECT ... FOR UPDATE` inside the transaction, so capacity and promotion decisions are made one at a time per shift.

The numbers in rules 4, 7 and 8 are placeholders to confirm with the coordinator.

## Data model

Ten tables in PostgreSQL. Records link by id, never by name, so renaming a user or school changes nothing else.

| Table | Key columns | Notes |
| --- | --- | --- |
| users | id, email, display_name, password_hash, role, school_id, status, blocked_at, blocked_until | role = coordinator / teacher / volunteer; school_id only for teachers; status = pending / active |
| schools | id, name, address, invite_code, required_clearances | invite_code is random and can be regenerated; required_clearances is a `text[]` |
| clearances | id, volunteer_id, type, verified_by, verified_at, expires_on | type = TB test / background check; one row per type per volunteer |
| help_requests | id, school_id, teacher_id, activity, room, date, start_time, end_time, volunteers_needed, status, coordinator_note | status = submitted / changes_requested / approved / rejected; coordinator_note explains requested changes |
| shifts | id, request_id, school_id, start_at, end_at, capacity, status | start_at and end_at are `timestamptz`; status = open / full / cancelled / completed |
| signups | id, shift_id, volunteer_id, status, created_at | status = confirmed / waitlisted / cancelled / present / no_show; unique (shift_id, volunteer_id) |
| swap_requests | id, from_signup_id, to_signup_id, from_shift_id, to_shift_id, status, decided_by | Phase 2; partially implemented, with snapshots and recipient consent |
| swap_request_assignments | signup_id, request_id | Active reservation preventing competing swaps |
| strikes | id, volunteer_id, signup_id, reason, created_at | Phase 2; reason = no_show / late_cancel |
| login_attempts | id, email, attempted_at | Failed-login rate limiting |

Hours are computed from signups marked present, not stored separately, so they can never disagree with attendance.

**Swap requests (Phase 2).** A volunteer may request an exchange only from
their own confirmed future signup and must bind a second volunteer's exact
confirmed signup at request time. The recipient may accept, decline, or withdraw
consent before coordinator approval; the requester may withdraw while a request
is pending. Only the coordinator may approve or reject an accepted request, and
rejection requires a reason. Approval revalidates both signups and assignments
inside one transaction. An exchange updates the two existing confirmed signup
rows; it does not change capacity, waitlist order, attendance, hours, or strike
history. Stale requests are closed and release their active assignment
reservations. Volunteer views show display names and shift details, never other
volunteers' email addresses or sensitive records. Swaps involving signup rows
with historical strike references are not allowed, preserving each strike's
original signup association. Until the shared travel-buffer and signup-block
validators are available on a branch, coordinator approval remains pending and
does not exchange assignments or release reservations; it reports that
eligibility validation is unavailable.

Tables are created with `CREATE TABLE IF NOT EXISTS` and are never dropped; schema changes use `ALTER TABLE`, so redeploys never erase data.

## Bootstrap and onboarding

1. On first deploy, a seed step creates the coordinator from the environment variables `COORDINATOR_EMAIL` and `COORDINATOR_PASSWORD` if no coordinator exists. It never runs again once one does.
2. The coordinator logs in, creates the six schools, and sets which clearances each requires.
3. Each school gets a random invite code, which the coordinator gives to that school's teachers.
4. Teachers register with the code and are attached to that school automatically.
5. Volunteers register freely but stay pending until the coordinator records their clearances.

This avoids the "first user is admin" race from the chapter 12 security review.

## Stack, security and privacy

**Stack.** Flask (Python) with Jinja templates, PostgreSQL on Neon, deployed to Google Cloud Run with `gcloud run deploy --source .`. Code in one GitHub repository with `main` protected.

**Where things run.** The browser only renders pages. All rules run in Flask on Cloud Run. All data lives in Neon, outside the running copy, so redeploys and scale-outs share one database.

**Security**

- Passwords hashed (Werkzeug's `generate_password_hash`, salted)
- `SECRET_KEY`, `DATABASE_URL` and the coordinator seed credentials in Cloud Run environment variables, never in code; `.env` in `.gitignore`
- Session cookie set `Secure`, `HttpOnly`, `SameSite=Lax`; logout clears the session
- CSRF tokens on every form (Flask-WTF)
- Every state change is a POST; every route checks login and role, and checks record ownership (e.g. a teacher's school_id matches the shift's)
- Minimum password length; debug mode off in production
- Parameterized SQL queries only

**Privacy.** No student names or data are stored. Volunteer contact details are visible only to the coordinator. Teachers see volunteer names only for shifts at their own school.

## Test plan

Each test uses separate accounts in separate browser windows (one normal, one private, one in another browser).

| Area | Scenario | Expected |
| --- | --- | --- |
| Workflow | Teacher requests help → coordinator approves → volunteer signs up → teacher marks present | Hours appear for the volunteer and in the school's report |
| Workflow | Coordinator sends a request back with a note → teacher edits and resubmits → coordinator approves | Teacher sees the note; status goes changes_requested → submitted → approved; shifts created |
| Permission | Teacher at School A opens a School B shift's attendance URL | 403 |
| Permission | Volunteer A opens Volunteer B's hours URL | 403 |
| Permission | Volunteer submits a hand-built POST to create a shift | 403 |
| Permission | Teacher edits another school's request, or an own request that is not in changes_requested | 403 |
| Clearance | Volunteer without a TB clearance signs up at a school that requires it | Refused with a clear message |
| Clearance | Clearance expires before the shift date | Refused |
| Clearance | Pending volunteer with no clearances logs in | Sees no shifts |
| Capacity | Third volunteer signs up for a 2-person shift | Waitlisted |
| Overlap | Volunteer signs up for two overlapping shifts | Second refused |
| Concurrency | A script sends two sign-ups for the last spot at once | Exactly one confirmed, the other waitlisted; the shift never exceeds its capacity |
| Invalid input | End time before start time; capacity 0; bad invite code | Rejected with a message, nothing saved |
| Login | Logged-out user opens any feature page | Redirected to login |
| Persistence | Create data, redeploy, reload | All accounts and shifts still there |
| Waitlist | Confirmed volunteer cancels | First waitlisted volunteer promoted |
| Waitlist | Confirmed volunteer cancels; first waitlisted volunteer now has an overlapping sign-up | That volunteer is skipped; the next eligible one is promoted |
| Waitlist | Several volunteers join the waitlist, then confirmed volunteers cancel one at a time | Volunteers are promoted in the order they joined |
| Waitlist | Volunteer cancels, then signs up again for the same shift | Goes to the back of the waitlist, or confirmed if there is space |
| Swap | Recipient declines, withdraws consent, or requester withdraws | Request closes and releases both assignment reservations |
| Swap | Two active requests compete for the same assignment in either role | Only one request reserves the assignment |
| Swap | Assignment is cancelled, changed, or started before a decision | Request becomes stale; no assignment is exchanged |
| Swap | Required shared eligibility validation is unavailable | Approval fails closed; no assignment is exchanged |

Record each result in the README's test section.

## Plan and team split

**Milestones** (dates to set once we know the presentation day)

1. Repo set up: both collaborators, `main` protected, Flask skeleton; then a first pull request written together with the full schema, Neon connection, coordinator seed, and first deploy to Cloud Run
2. Accounts: register, login, logout, invite codes
3. Schools, clearances, help requests and shifts
4. Sign-ups with clearance, capacity and overlap checks; waitlist and promotion; attendance and hours — Phase 1 complete, redeploy and test persistence
5. Phase 2 features, one pull request each
6. AI security review, fixes, redeploy
7. README, test results, demo rehearsal

**Split.** The schema is agreed and merged first so both halves can be built in parallel. One person owns accounts, schools, clearances and the coordinator's reports; the other owns help requests, shifts, sign-ups and attendance. Each reviews every pull request from the other with at least one line-level comment, and the author pushes a commit addressing it.

## Open questions

- [ ] What is the coordinator's biggest pain point today? (Ask him; may reorder Phase 2.)
- [ ] Which clearances does each school actually require, and how long are they valid?
- [ ] Real numbers for the travel buffer, late-cancel window and strike limit
- [ ] Do volunteers ever need to see each other's names on a shift?
- [ ] When is our presentation date?

## Future work

- [ ] Recurring shifts (e.g. every Tuesday for 6 weeks)
- [ ] Volunteer search by school and activity type
- [ ] CSV export of hours for the coordinator
