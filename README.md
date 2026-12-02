# VolunteerConnect

VolunteerConnect is a web app that lets one volunteer coordinator staff six elementary schools from a single place. Teachers request help, the coordinator turns approved requests into shifts, cleared volunteers sign up (or join a waitlist), and teachers confirm attendance so volunteer hours are logged automatically. It is built with Flask and Jinja templates, stores all data in PostgreSQL on Neon, and runs on Google Cloud Run.

**Live site:** https://volunteerconnect-932736125705.us-west1.run.app

---

## 1. The problem

The coordinator who works with Anne Darling Elementary manages volunteers across six schools. Before this app, help requests, sign-ups, clearances and hours were spread across emails, spreadsheets and paper. That made it hard to answer basic questions:

- Which volunteers are cleared (TB test, background check) for which school?
- Which shifts still need people?
- Is anyone double-booked, possibly at two different schools?
- Who actually showed up, and how many hours have they worked?

VolunteerConnect puts all of this in one shared system with three roles. The server enforces every permission and business rule, so the answers are always correct.

---

## 2. Roles and permissions

There are three roles. The coordinator account is created automatically (see [How the system starts](#4-how-the-system-starts)); teachers and volunteers register themselves.

| Action | Volunteer | Teacher | Coordinator |
| --- | --- | --- | --- |
| Create and edit schools, regenerate invite codes | No | No | Yes |
| Record or revoke volunteer clearances | No | No | Yes |
| Submit a help request | No | Own school only | Yes, for any school |
| Edit and resubmit a request sent back for changes | No | Any request for their own school, only while status is `changes_requested` | No |
| Approve a request into shifts, send it back, or reject it | No | No | Yes |
| Cancel a shift | No | No | Yes |
| See open shifts | Only at schools whose required clearances they hold, plus shifts they are already on | No | No |
| See a shift's sign-ups and waitlist | No | Own school's shifts only | All shifts |
| Sign up, join a waitlist, cancel | Own sign-ups only | No | Can remove any volunteer |
| Mark attendance (present / no-show) | No | Own school's shifts only | Yes |
| Close or reopen a shift | No | No | Yes |
| Request or answer a swap | Own confirmed future sign-ups only | No | Approves or rejects (a reason is required to reject) |
| View hours | Own only | Own school's volunteers, counting only that school's shifts | All |
| Staffing report (fill rate, understaffed schools) | No | Own school only | All schools |

**Every rule is enforced on the server.** Each route checks login (logged-out visitors are redirected to the login page), role (`role_required` returns **403**) and record ownership (for example, a teacher's `school_id` must match the shift's or request's school, and a volunteer can only cancel a sign-up whose `volunteer_id` is their own). Hiding a button is never the permission check. The tests send hand-built requests to prove each rule returns 403.

---

## 3. Workflows

### Help request → shifts

1. A **teacher** submits a help request for their school (activity, room, date, start and end time, volunteers needed). The school always comes from the teacher's account, never from the form. The **coordinator** can also submit a request and picks the school.
2. The **coordinator** reviews it and can:
   - **Send it back** with a note (required). Status becomes `changes_requested`.
   - **Reject** it, with an optional reason. Status becomes `rejected` (final).
   - **Approve** it into one to six shifts, each with its own date, times and capacity. Status becomes `approved` (final), and the shifts are created as `open`.
3. If sent back, the teacher sees the note, edits the request and **resubmits** it (status returns to `submitted`). This loop can repeat until the request is approved or rejected.

Any other status change (for example approving a rejected request) is refused with **409 Conflict**.

### Sign-up, waitlist and promotion

1. A volunteer becomes **active** once the coordinator records at least one unexpired clearance. Active volunteers see open shifts at schools whose required clearances they hold.
2. When they click **Sign up**, the server checks that the shift is open and hasn't started, that they hold every clearance the school requires (unexpired on the shift date), that the shift doesn't overlap another of their shifts, that they aren't blocked by no-show strikes, and that there is enough travel time from shifts at other schools.
3. If a spot is free they are **confirmed**; if the shift is full they are **waitlisted** and told their place in line.
4. When a confirmed volunteer **cancels** (or the coordinator removes them), the first waitlisted volunteer who still passes every check is **promoted** automatically. Anyone skipped keeps their place.
5. Cancelling within 24 hours of the start is recorded as a **late cancel**.

### Attendance and hours

1. Once a shift has **started**, the teacher (or coordinator) marks each confirmed volunteer **present** or **no-show**. A no-show is recorded as a strike; three strikes (no-shows or late cancels) in 60 days block new sign-ups for 14 days. Marks can be changed until the shift is closed.
2. After the shift's **end time**, the coordinator **closes** it (status `completed`), which is allowed only when every confirmed volunteer is marked. The coordinator can **reopen** a closed shift to correct attendance, then close it again.
3. **Hours** are calculated from sign-ups marked present (shift end minus start). They are never stored separately, so they can't disagree with attendance. Volunteers see their own hours; teachers and the coordinator see reports.

```mermaid
flowchart TD
    A["Teacher submits<br/>help request"] --> B{"Coordinator reviews"}
    B -- send back with note --> C["Teacher edits<br/>and resubmits"]
    C --> B
    B -- reject --> D["Rejected"]
    B -- approve --> E["Shifts created (open)"]
    E --> F["Volunteer clicks Sign up"]
    F --> G{"Server checks: clearance,<br/>overlap, travel buffer"}
    G -- fail --> H["Refused with a message"]
    G -- pass, shift full --> I["Waitlisted"]
    G -- pass, spot free --> J["Confirmed"]
    J -- volunteer cancels --> K["First eligible waitlisted<br/>volunteer promoted"]
    I -.-> K
    K --> J
    J --> L["Teacher marks attendance"]
    L -- present --> M["Hours counted"]
    L -- no-show --> N["Strike recorded"]
```

---

## 4. How the system starts

There is no "first user becomes admin" step, which avoids the race where an attacker registers first.

1. **Seeded coordinator.** Every time the app starts, it runs `schema.sql` (all statements are safe to repeat) and then checks for a coordinator. If none exists, it creates one from the `COORDINATOR_EMAIL` and `COORDINATOR_PASSWORD` environment variables, with the password hashed. Once a coordinator exists this step does nothing, so changing those variables later does not change the account. A database advisory lock makes sure that if several copies of the app start at once, only one runs the schema and seed.
2. **Schools and invite codes.** The coordinator creates the schools and chooses which clearances each requires. Each school gets a random 10-character invite code (from Python's `secrets` module, about 10^15 possibilities). The coordinator can regenerate a code at any time; the old one stops working, and teachers already registered keep their school.
3. **Teachers** register with their school's invite code, which attaches them to that school permanently. The registration form only offers "volunteer" or "teacher", so nobody can register as a coordinator.
4. **Volunteers** register freely and start as **pending**. They can log in but see no shifts until the coordinator records a clearance. A volunteer's status is calculated from their clearances each time it is needed, so they become pending again automatically once all their clearances have expired (see [Clearance expiry](#clearance-expiry)).

---

## 5. Architecture

```mermaid
flowchart LR
    B["Browser<br/>(HTML pages, forms)"] -- HTTPS --> R["Google Cloud Run<br/>gunicorn + Flask app"]
    R -- "psycopg, TLS" --> N[("Neon PostgreSQL<br/>all data")]
```

| Part | What runs there |
| --- | --- |
| **Browser** | Only displays server-rendered HTML pages and submits forms. No business logic and no data is trusted from the browser. |
| **Cloud Run** | `gunicorn` (started by the `Procfile`) runs the Flask app. Every permission check and business rule runs here. Cloud Run may start or stop copies of the app at any time, so the app keeps no state in memory or on disk between requests. |
| **Neon PostgreSQL** | Every piece of data: users, schools, clearances, requests, shifts, sign-ups, strikes, swap requests and login attempts. Business rules run inside database transactions with row locks. |

**What survives a redeploy: everything.** All data lives in Neon, outside the container. A redeploy replaces only the code. The session is a signed cookie in the browser (holding only the user's id), and the login rate-limit counts are stored in the database, not in memory, so they also work across several running copies. On start-up the app only creates tables that are missing; it never drops a table.

**Code layout**

| Path | Purpose |
| --- | --- |
| `app.py` | Entry point; gunicorn runs `app:app`. |
| `schema.sql` | All tables. Runs on every start; safe to repeat. |
| `volunteerconnect/__init__.py` | App factory: reads environment variables, cookie settings, CSRF, registers routes. |
| `volunteerconnect/db.py` | Database connection, `transaction()` helper, coordinator seed, Los Angeles "today". |
| `volunteerconnect/auth.py` | Register, login (with rate limiting), logout. |
| `volunteerconnect/decorators.py` | `login_required` and `role_required`. |
| `volunteerconnect/schools.py`, `clearances.py`, `volunteer_status.py` | Schools, invite codes, clearances, derived volunteer status. |
| `volunteerconnect/clearance_warnings.py` | Clearance expiry warnings (30 days, 7 days, today, expired). |
| `volunteerconnect/help_requests.py` | Help request workflow, approving into shifts, cancelling shifts. |
| `volunteerconnect/signup_rules.py`, `signups.py` | Sign-up business rules (locks, checks, travel buffer, strike block) and their routes. |
| `volunteerconnect/swaps.py` | Swap requests: create, accept, decline, withdraw, coordinator approve or reject. |
| `volunteerconnect/attendance_rules.py` | Marking attendance, closing and reopening shifts. |
| `volunteerconnect/reports.py` | Hours pages and the staffing (fill rate) report. |
| `volunteerconnect/volunteer_names.py` | How a volunteer is named on a page: email for the coordinator, display name or "Volunteer #id" for everyone else. |
| `volunteerconnect/forms.py` | Flask-WTF forms (each carries a CSRF token). |
| `tests/` | Automated tests (pytest). |

---

## 6. Back-end logic

The rules live in `signup_rules.py` and `attendance_rules.py`. Every function takes a database cursor and runs inside one transaction, so either everything in it is saved or nothing is.

### When a volunteer clicks "Sign up"

1. **Route checks** (`signups.py`): the user must be logged in as a volunteer (otherwise redirect or 403), and the form's CSRF token must be valid (otherwise 400).
2. **Waitlist expiry** runs first in its own short transaction (rule 12).
3. A transaction opens and **locks the shift row** with `SELECT ... FOR UPDATE`. Any other sign-up, cancel or promotion on the same shift now waits its turn, so two people can never both take the last spot.
4. It then **locks the volunteer's own user row**. This stops the same volunteer signing up for two clashing shifts at the same moment from two browser tabs. The order is always shift first, then volunteer.
5. If the volunteer already has an active sign-up on this shift, they are refused.
6. **Eligibility checks**, each returning an error message or nothing:
   - the shift is open or full and hasn't started;
   - the volunteer is active and holds every clearance the school requires, unexpired on the shift date (rule 1);
   - no overlap with their other confirmed or waitlisted shifts (rule 3);
   - not blocked by no-show strikes (rule 8);
   - enough travel time from shifts at other schools (rule 4).
7. If any check fails, the transaction is rolled back and the messages are shown (status 400).
8. **Capacity** (rule 2): count the spots taken. If one is free, the sign-up is `confirmed`, otherwise `waitlisted`. A volunteer who cancelled earlier reuses their old row with a fresh `created_at`, so they go to the back of the line (rule 11).
9. The shift's status is updated to `full` or `open` to match, and the transaction commits.

### When someone cancels

1. **Route checks**: a volunteer may only cancel their own sign-up (403 otherwise); the coordinator may remove anyone.
2. The transaction **locks the shift row**, then the sign-up row.
3. It refuses if the sign-up is not confirmed or waitlisted, or if the shift has already started (volunteers only).
4. The sign-up becomes `cancelled`. If a volunteer cancels a confirmed place within 24 hours of the start, a `late_cancel` strike is recorded (rule 7).
5. **Promotion** (rule 5): if a confirmed spot opened, waitlisted volunteers are checked in the order they joined. Each candidate's user row is locked and the same eligibility checks run. The first one who passes is confirmed; anyone skipped stays waitlisted with the same place. If nobody passes, the spot stays open.
6. The shift's status is updated and the transaction commits.

### Business rules

The numbers in rules 4, 7 and 8 are placeholders still to be confirmed with the coordinator.

| # | Rule | Status on `main` |
| --- | --- | --- |
| 1 | **Clearance:** volunteer must hold every clearance the school requires, unexpired on the shift date. | Done |
| 2 | **Capacity:** sign-ups are confirmed up to capacity; the next eligible person is waitlisted. | Done |
| 3 | **Overlap:** no two confirmed or waitlisted sign-ups whose times overlap (back-to-back is fine). | Done |
| 4 | **Travel buffer (Phase 2):** shifts at different schools need a gap of at least N minutes (`TRAVEL_BUFFER_MINUTES`, default 30). | Done (#10) |
| 5 | **Waitlist promotion:** on cancel, the earliest waitlisted volunteer who still passes the checks is promoted; skipped people keep their place. | Done |
| 6 | **Swap validation (Phase 2):** a swap is approved only if both volunteers pass rules 1, 3 and 4 for their new shifts and are not blocked by rule 8. Approval re-checks both sign-ups in one transaction. | Done (#14) |
| 7 | **Late cancel:** cancelling within 24 hours of the start is recorded as a late cancel. | Done |
| 8 | **No-show strikes (Phase 2):** three no-shows or late cancels in 60 days block new sign-ups for 14 days. A blocked volunteer keeps their existing sign-ups and can still cancel. | Done (#11) |
| 9 | **Hours:** only sign-ups marked present count; hours = shift end minus start. | Done |
| 10 | **Attendance timing:** marking opens when the shift starts; closing needs the end time passed and everyone marked; the coordinator can reopen. | Done |
| 11 | **Rejoining:** a volunteer who cancelled can sign up again; they reuse their row and go to the back of the waitlist. | Done |
| 12 | **Waitlist expiry:** when a shift starts, remaining waitlisted sign-ups are cancelled. | Done |

### Clearance expiry

- **For a sign-up**, a clearance counts if its `expires_on` date is on or after the shift's date in Los Angeles time. A clearance is still valid on its expiry date.
- **A volunteer is pending** once all their clearances have expired (every `expires_on` is before today in Los Angeles). Nobody has to record anything; the status is calculated each time.
- **Warnings (Phase 2, #12)** appear on the volunteer's dashboard and on the coordinator's volunteer pages: "expiring soon" when 30 or fewer days are left, "urgent" at 7 or fewer, then "expires today" and "expired". Warnings are information only; they don't change who can sign up.

**Time handling.** All times are stored as `timestamptz`. "Now" and "today" are compared in `America/Los_Angeles` (Cloud Run's clock is UTC), and request times are entered as Los Angeles wall-clock times, so daylight saving is handled by PostgreSQL.

---

## 7. Data model

Ten tables in PostgreSQL. Records link by id, never by name.

| Table | Key columns | Links to | Notes |
| --- | --- | --- | --- |
| `users` | id, email, display_name, password_hash, role, school_id, status, blocked_at, blocked_until | `schools` (teachers only) | A check constraint requires `school_id` for teachers and forbids it for everyone else. For volunteers, `status` is derived from clearances, not trusted from this column. `display_name` is optional and is what other volunteers and teachers see. `blocked_at` / `blocked_until` record a strike block (rule 8). |
| `schools` | id, name, address, invite_code, required_clearances | | `invite_code` is unique; `required_clearances` is a `text[]`. |
| `clearances` | id, volunteer_id, type, verified_by, verified_at, expires_on | `users` (volunteer, and the coordinator who verified) | `type` is `tb_test` or `background_check`; one row per type per volunteer. |
| `help_requests` | id, school_id, teacher_id, activity, room, date, start_time, end_time, volunteers_needed, status, coordinator_note | `schools`, `users` | Status: submitted / changes_requested / approved / rejected. |
| `shifts` | id, request_id, school_id, start_at, end_at, capacity, status | `help_requests`, `schools` | Times are `timestamptz`. Status: open / full / cancelled / completed. |
| `signups` | id, shift_id, volunteer_id, status, created_at | `shifts`, `users` | Status: confirmed / waitlisted / cancelled / present / no_show. Unique (shift_id, volunteer_id). `created_at` is the waitlist order. |
| `strikes` | id, volunteer_id, signup_id, reason, created_at | `users`, `signups` | Phase 2. Reason: no_show / late_cancel. |
| `swap_requests` | id, from_signup_id, to_signup_id, from_shift_id, to_shift_id, status, decided_by, decided_at, rejection_reason | `signups`, `shifts`, `users` | Phase 2. Binds the requester's sign-up to another volunteer's exact sign-up. Status: pending_recipient / pending_coordinator / approved / rejected / declined / withdrawn / stale. |
| `swap_request_assignments` | signup_id, request_id | `signups`, `swap_requests` | Phase 2. A reservation: `signup_id` is the primary key, so a sign-up can be part of only one active swap request. Released when the request closes. |
| `login_attempts` | id, email, attempted_at | | Failed logins, for rate limiting. Holds whatever was typed, so it doesn't reveal which emails exist. |

```mermaid
erDiagram
    schools ||--o{ users : "teachers belong to"
    schools ||--o{ help_requests : "receives"
    schools ||--o{ shifts : "hosts"
    users ||--o{ help_requests : "submits"
    users ||--o{ clearances : "holds"
    help_requests ||--o{ shifts : "approved into"
    shifts ||--o{ signups : "has"
    users ||--o{ signups : "makes"
    signups ||--o{ strikes : "can cause"
    users ||--o{ strikes : "receives"
    signups ||--o{ swap_requests : "offered or asked for"
    swap_requests ||--o{ swap_request_assignments : "reserves"
    signups ||--o| swap_request_assignments : "reserved by"
```

Hours are not a table: they are calculated from `signups` marked present.

---

## 8. Security

| Protection | How it is done |
| --- | --- |
| **Password hashing** | Werkzeug `generate_password_hash` with salted PBKDF2-SHA256. Minimum length 10 characters. Plain passwords are never stored or logged. |
| **Login errors** | The same message for a wrong email or a wrong password, and an unknown email is still checked against a dummy hash, so responses don't reveal which emails are registered. |
| **Login rate limiting** | After 5 failed logins for one email within 15 minutes, that email is locked for 15 minutes, even with the right password. Counts are stored in the database (so they work across several Cloud Run copies), and a per-email lock stops simultaneous guesses slipping past the limit. A successful login resets the count. |
| **Sessions** | The session cookie holds only the user's id and is signed with `SECRET_KEY`. It is set `Secure` (HTTPS only), `HttpOnly` (hidden from JavaScript) and `SameSite=Lax`. The session is cleared on login (prevents session fixation) and on logout. |
| **CSRF** | Flask-WTF `CSRFProtect` is on for the whole app. Every form, including one-click buttons and logout, carries a CSRF token, and every state change is a POST. |
| **Authorization** | Login, role and record ownership are checked on the server for every route; failures return 403 (see [Roles and permissions](#2-roles-and-permissions)). |
| **SQL injection** | Parameterized queries only (`%s` placeholders with a separate parameter list). No SQL is built with f-strings or string concatenation. |
| **Secrets** | `SECRET_KEY`, `DATABASE_URL` and the coordinator seed credentials come from environment variables: `.env` locally (listed in `.gitignore`) and the Cloud Run service configuration in production. None are in the code or the repository. |
| **Debug mode** | Off unless `FLASK_DEBUG=1`; it is never set in production. |
| **Privacy** | No student data is stored, only rooms and activity types. |

### Security review findings

We ran an AI security review of the whole app. Each finding and what happened to it:

| Finding | Status | What we did |
| --- | --- | --- |
| Login timing revealed which emails are registered (unknown emails skipped the slow password-hash check) | Fixed (PR #16) | The password is always checked against a hash, a dummy hash for unknown emails, before looking at whether the user exists. |
| Sessions never expired | Fixed (PR #16) | Sessions expire 8 hours after the cookie is issued, and ordinary page loads no longer extend them (`SESSION_REFRESH_EACH_REQUEST = False`). Actions that change the session, such as ones that show a confirmation message, still start a new 8 hours. |
| Missing security headers | Fixed (PR #16) | Every response sets `X-Frame-Options: DENY`, `Content-Security-Policy: frame-ancestors 'none'`, `X-Content-Type-Options: nosniff` and `Referrer-Policy: same-origin`. |
| Raw error pages, and ids too large for a bigint crashed with a 500 | Fixed (PR #16) | Friendly 404 and 500 pages that never show error details. URL ids larger than a bigint don't match any route, so they get 404. |
| A short, guessable `SECRET_KEY` was accepted | Fixed (PR #16) | The app refuses to start if `SECRET_KEY` is shorter than 32 characters. |
| gunicorn ran with default settings (one worker) | Fixed (PR #16) | `Procfile` runs 2 workers with 4 threads each and a 30-second timeout. |
| Teachers could see volunteer email addresses | Fixed (PR #16) | Teachers see the display name, or "Volunteer #id" if none is set. Emails are removed on the server; only the coordinator sees them. |
| 403 page heading had squeezed word spacing | Fixed (PR #16) | Card headings use normal letter spacing. |
| No limit on password guessing | Fixed earlier (PR #4) | After 5 failed logins for one email in 15 minutes, that email is locked for 15 minutes. |
| A volunteer's stored status could stay "active" after their clearances expired | Fixed earlier (PR #5) | Volunteer status is calculated from unexpired clearances every time; the stored column is not trusted. |
| Rate limiting is per email, not per IP address | Not fixed (known limitation) | One password tried against many emails is not slowed down. |
| No way to revoke a session or disable an account | Not fixed (known limitation) | A stolen session cookie stays valid until it expires, even after logout. |
| Secrets are plain environment variables, not Secret Manager | Not fixed (known limitation) | They are never in the code or the repository, but anyone with access to the Cloud Run service settings can read them. |
| No email verification | Not fixed (known limitation) | Anyone can register a volunteer account with an email they don't own. |
| Any teacher can edit their school's requests | Not fixed (known limitation) | A teacher can edit and resubmit any request for their school that was sent back for changes, not only their own. |

---

## 9. Setup

### Requirements

- Python 3.9 or newer
- A Neon PostgreSQL database. Use a **separate Neon branch for testing**, because the tests write to the database in `DATABASE_URL`.

### Local setup

```bash
git clone <this repository>
cd Final-Project
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt   # app dependencies plus pytest
cp .env.example .env                  # then fill in your own values in .env
python app.py                         # creates the tables and seeds the coordinator
```

Open http://localhost:5000 and log in with the coordinator email and password from your `.env`. The session cookie is marked `Secure`; Chrome and Firefox accept it on `localhost` over plain HTTP, but some browsers (such as Safari) may not keep you logged in locally.

### Environment variables

Names and meaning only. Never commit real values; `.env.example` shows the format with dummy values.

| Variable | Required | Meaning |
| --- | --- | --- |
| `SECRET_KEY` | Yes | Long random string used to sign session cookies and CSRF tokens. The app refuses to start without it, or if it is shorter than 32 characters. |
| `DATABASE_URL` | Yes | Neon PostgreSQL connection string (with `sslmode=require`). The app refuses to start without it. |
| `COORDINATOR_EMAIL` | On first start | Email for the seeded coordinator account. Used only if no coordinator exists yet. |
| `COORDINATOR_PASSWORD` | On first start | Password for the seeded coordinator (stored hashed). Used only if no coordinator exists yet. |
| `TRAVEL_BUFFER_MINUTES` | No (default 30) | Minimum minutes between shifts at different schools (rule 4). Must be a non-negative whole number, or the app refuses to start. |
| `FLASK_DEBUG` | No (default 0) | `1` turns on Flask debug mode for local development only. |
| `PORT` | Set by Cloud Run | The port gunicorn listens on (see `Procfile`). |

### Running the tests

```bash
source .venv/bin/activate
pytest            # all tests
pytest -q tests/test_signups.py   # one file
```

The tests run against the database in `DATABASE_URL`, so point it at a test branch of Neon, not production. Test data uses recognizable names (emails like `test-…@example.test`, schools named `TEST …`) and is deleted after each test. If `DATABASE_URL` is not set, the database tests are skipped.

### Deploying to Cloud Run

The app deploys from source; Cloud Run builds it with the Python buildpack and starts it with the `Procfile` (`gunicorn --bind :$PORT --workers 2 --threads 4 --timeout 30 app:app`).

```bash
gcloud run deploy volunteerconnect --source . --region us-west1 --allow-unauthenticated
```

Set the environment variables from the table above on the Cloud Run service (in the console under **Variables & Secrets**, or with `--set-env-vars` / `--set-secrets`). Keep `SECRET_KEY`, `DATABASE_URL` and `COORDINATOR_PASSWORD` out of shell history and shared documents; Secret Manager is the safest place for them. On start-up the app creates any missing tables and seeds the coordinator. Redeploying keeps all data, because it lives in Neon.

---

## 10. Test scenarios and results

### Automated tests

The automated suite has **334 tests** (counted with `pytest --collect-only`; parametrized cases counted separately). They use Flask's test client against a real Neon test database, so the SQL, locks and constraints are tested as they run in production. Concurrency tests use real threads and separate database connections.

**Latest full run:** 334 passed in 920.21s (0:15:20)

| Area | File(s) | Tests | What is covered |
| --- | --- | --- | --- |
| Accounts and start-up | `test_auth.py`, `test_schema.py` | 33 | All tables exist, and repeated start-ups migrate the swap and strike-block columns safely; coordinator seeded exactly once with a hashed password; register as volunteer (pending) or teacher (valid, invalid and missing invite code); cannot register as coordinator; duplicate emails and short passwords rejected; passwords stored as hashes; same message for wrong email or password; login rate limiting (lockout, per email, reset on success, window expiry); logout needs POST; POST without a CSRF token rejected; every non-public page requires login; wrong role gets 403. |
| Schools and clearances | `test_schools.py`, `test_clearances.py` | 23 | Create and edit schools; unique invite codes; regenerate a code; missing name or unknown clearance type saves nothing; recording a clearance makes a volunteer active; revoking the last one makes them pending; an expired clearance makes them pending with no action; past or missing expiry rejected; one row per type; a clearance from another volunteer can't be revoked via the URL; non-coordinators get 403. |
| Help requests | `test_help_requests.py` | 37 | Full request → shifts loop; send back with a required note; edit and resubmit; reject; approve into several shifts; invalid input (past dates, end before start, capacity 0) saves nothing; invalid status changes refused; teacher's school always comes from the account; teachers can't see or edit other schools' requests; times stored as `timestamptz` in Los Angeles time; cancelling a shift; volunteers get 403 everywhere. |
| Sign-ups | `test_signups.py` | 41 | Pending or uncleared volunteers see no shifts and are refused; clearance expiring before the shift date refused; third volunteer on a 2-person shift waitlisted; overlapping shifts refused (including with a waitlisted shift); back-to-back allowed; two simultaneous sign-ups for the last spot give exactly one confirmed; cancel promotes the first waitlisted volunteer; ineligible waitlisted volunteers skipped but keep their place; promotion follows join order; rejoining goes to the back; late cancel within 24 hours recorded; waitlist expires when a shift starts; volunteers can't cancel others' sign-ups; teachers see their own school's shifts read-only. |
| Attendance | `test_attendance.py` | 24 | Marking opens only after the shift starts; present saves and counts as hours; no-show creates one strike and switching to present removes it; closing needs the end time passed and everyone marked; marks locked after close; reopen and correct; teachers at other schools, and volunteers, are refused. |
| Hours | `test_reports.py` | 13 | Only present sign-ups count; 2 h + 1.5 h = 3.5 h; school totals add up; volunteer with nothing marked has 0; coordinator sees all schools; teachers can't see hours at another school; volunteers can't open another volunteer's hours; logged-out visitors redirected. |
| Phase 2: travel buffer | `test_signups.py` | 12 | Gaps of 0 and 29 minutes refused, 30 and 45 allowed, in both directions; the error names the conflicting shift; cancelled sign-ups and shifts ignored; a waitlisted commitment at another school also blocks; promotion skips a volunteer with a travel conflict; a configured buffer of 45 minutes is used; two simultaneous sign-ups can't break the rule. |
| Phase 2: no-show strikes | `test_signups.py` | 34 | One or two strikes don't block, the third (no-shows and late cancels mixed) blocks for 14 days; strikes older than 60 days don't count, with an exact boundary; a blocked volunteer keeps existing sign-ups and can cancel; an expired block allows sign-ups; promotion skips a blocked volunteer who keeps their place; correcting a no-show removes the strike and reverses or keeps the block correctly; simultaneous no-shows, cancels and sign-ups stay consistent; deadlocks are retried, then give a friendly error. |
| Phase 2: clearance expiry warnings | `test_clearances.py`, `test_signups.py` | 21 | Thresholds (more than 30 days valid, 30 expiring soon, 7 urgent, today, expired); singular and plural wording; the volunteer's dashboard shows only their own clearances; coordinator pages show every state; status and warning use the same Los Angeles date around midnight; warnings don't change who can sign up. |
| Phase 2: staffing report | `test_reports.py` | 32 | Defaults to the next 30 Los Angeles days; custom ranges up to 366 days, rejecting invalid, reversed or longer ranges; only confirmed sign-ups count as filled; cancelled, completed and started shifts excluded; weighted overall fill rate; schools without shifts shown; daylight-saving date boundaries; teachers limited to their own school; volunteers and logged-out visitors refused. |
| Phase 2: swap requests | `test_swaps.py` | 50 | A request binds another volunteer's exact sign-up; only that volunteer can accept or decline; withdrawing and declining release reservations; competing requests can't reserve the same sign-up, even at the same moment; approval re-checks both volunteers' eligibility and fails closed if a check is unavailable; an approved exchange keeps capacity, history and strikes unchanged and happens only once; cancelled, moved or started sign-ups make a request stale; rejection needs a reason; volunteer pages hide emails; teachers and volunteers can't use coordinator actions; CSRF required. |
| Security review fixes | `test_security.py` | 14 | Security headers on every response; friendly 404 and 500 pages; huge ids give 404; short `SECRET_KEY` refused; `Procfile` settings; a teacher's pages never contain a volunteer's email or its prefix, while the coordinator still sees emails; 403 heading spacing. (Two session and login-timing tests for PR #16 are in `test_auth.py`.) |
| **Total** | | **334** | |

### Manual tests on the live site

Each manual test uses separate accounts in separate browser windows (one normal, one private, one in another browser).

| Area | Scenario | Expected | Result |
| --- | --- | --- | --- |
| Login | Log in as the coordinator | Dashboard opens with the coordinator's menu | Passed |
| Permission | A volunteer opens `/schools` | 403 page (status 403 seen in DevTools → Network) | Passed |
| Error pages | Open a URL that doesn't exist | Friendly 404 page | Passed |
| Privacy | A teacher opens a shift with volunteers signed up | Volunteer names shown, no email addresses | Passed |
| Persistence | Create data, redeploy, reload | All accounts and data still there | Passed |

---

## 11. Known limitations

- **Present sign-ups are not counted by the overlap and travel-buffer checks.** Both checks only look at `confirmed` and `waitlisted` sign-ups. A teacher can mark a volunteer present as soon as the shift starts, so while that shift is still in progress the volunteer could book another shift that overlaps the rest of it, or one at another school that starts too soon after it ends. They would then be double-booked or unable to travel in time. **Fix:** count `present` sign-ups in both `check_overlap` and `check_travel_buffer` in `signup_rules.py`.
- **The rule numbers are placeholders.** The 30-minute travel buffer, 24-hour late-cancel window and the 3-strikes-in-60-days / 14-day block are still to be confirmed with the coordinator.
- **Shifts can't be edited after approval.** The coordinator can cancel a shift but not change its time or capacity; to change one, cancel it and approve or submit a new request.
- **Hours count as soon as a volunteer is marked present**, before the coordinator closes the shift.
- **Waitlist expiry (rule 12) runs when pages load**, not on a timer. A waitlisted sign-up on a started shift stays waitlisted in the database until someone next opens a shifts or sign-ups page; every rule that depends on it runs this step first, so results are still correct.
- **Login rate limiting is per email, not per IP address.** It stops guessing one account's password, but not one password tried against many emails.
- **Sessions can't be revoked.** There is no way to log a user out remotely or disable an account; a stolen session cookie works until it expires. The 8-hour limit is not extended by ordinary page loads, but actions that change the session (such as ones showing a confirmation message) start a new 8 hours.
- **Any teacher at a school can edit its sent-back requests**, not only the teacher who submitted them.
- **No email verification.** Registration doesn't confirm that the person owns the email address.
- **Secrets are environment variables, not Secret Manager.** They are kept out of the code and the repository, but are visible to anyone who can view the Cloud Run service settings.
- **No password reset, email change or account deletion.** The coordinator's password can't be changed through the app; the seed variables only apply when no coordinator exists.
- **No notifications.** Volunteers find out about promotions, removals or cancelled shifts by checking the app (email/SMS was a non-goal).
- **Clearances apply to all schools.** A clearance is recorded per volunteer and type; each school chooses which types it requires. There is no per-school clearance.
- **One database connection per request, no pool.** Opening a connection to Neon can take about a second, especially after the database has been idle.

---

## 12. Contributions

After the first setup commits, main was protected and every change went through a pull request. We reviewed each other's pull requests with line-level comments, and the author pushed commits to address them (see each PR's conversation). Aren built Phase 1 (the core workflow); Manya built the homepage and Phase 2.

### Aren

| PR | Work |
| --- | --- |
| PRD (initial commit, #2 `docs/prd-revisions`) | Product requirements: roles, permission matrix, business rules, data model, test plan; revised after review. |
| #3 `setup/foundation` | Neon schema, database helpers, coordinator seed, app factory, gunicorn `Procfile` for Cloud Run, first tests, project rules in `CLAUDE.md`. |
| #4 `feature/auth` | Accounts: register (invite codes for teachers, pending volunteers), login, logout, CSRF, login rate limiting. |
| #5 `feature/schools` | Schools, invite codes, clearances, derived volunteer status. |
| #6 `feature/help-requests` | Help request workflow (submit, send back, resubmit, approve into shifts, reject), cancelling shifts. |
| #7 `feature/signups` | Sign-ups: clearance, capacity, overlap, waitlist, promotion, late cancel, rejoining, waitlist expiry, locking. |
| #8 `feature/attendance` | Attendance marking, closing and reopening shifts, no-show strikes recorded. |
| #9 `feature/reports` | Hours for volunteers, teachers and the coordinator. |
| #15 `docs/readme` | This README. |
| #16 `fix/security-review` | Fixes from the AI security review: login timing, session limit, security headers, 404/500 pages, `SECRET_KEY` length, gunicorn settings, teachers see names not emails, 403 heading. |

### Manya

| PR | Work | Status |
| --- | --- | --- |
| #1 `feature/homepage` | Public homepage, navigation bar and site styling. | Merged |
| #10 `feature/travel-buffer` | Phase 2 travel buffer (rule 4), configurable with `TRAVEL_BUFFER_MINUTES`, with boundary and concurrency tests. | Merged |
| #11 `feature/no-show-strikes` | Phase 2 strike threshold and temporary sign-up block (rule 8), with retry for concurrent cancellations. | Merged |
| #12 `feature/clearance-expiry-warnings` | Phase 2 clearance expiry warnings. | Merged |
| #13 `feature/reporting-dashboard` | Phase 2 staffing report: fill rate per school and understaffed schools. | Merged |
| #14 `feature/swap-requests` | Phase 2 swap requests with recipient consent and coordinator approval (stretch goal). | Merged |
