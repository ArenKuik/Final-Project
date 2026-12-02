"""Fixes from the AI security review: headers, error pages, startup checks,
deployment settings, and what teachers can see about volunteers."""
from datetime import timedelta
from pathlib import Path

import pytest

from tests.helpers import (coordinator_id, login_as, make_request, make_school, make_shift,
                           make_signup, make_user)
from volunteerconnect import create_app


@pytest.fixture(scope="module")
def app():
    app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False})

    # A route that always crashes, used to test the 500 page.
    @app.route("/_test/crash")
    def crash():
        raise RuntimeError("secret internal detail")

    return app


@pytest.fixture
def client(app):
    client = app.test_client()
    # Pretend every request is HTTPS so the Secure session cookie is sent back.
    client.environ_base["wsgi.url_scheme"] = "https"
    return client


# ---------- security headers ----------

@pytest.mark.parametrize("url", ["/", "/login", "/dashboard", "/no-such-page"])
def test_every_response_has_security_headers(client, url):
    resp = client.get(url)
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Referrer-Policy"] == "same-origin"


# ---------- error pages ----------

def test_unknown_page_gets_friendly_404(client):
    resp = client.get("/no-such-page")
    assert resp.status_code == 404
    assert b"We couldn't find that page" in resp.data


@pytest.mark.parametrize("shift_id", [2**63 - 1, 2**63, 10**30])
def test_huge_ids_get_404_not_500(client, shift_id):
    # 2**63 - 1 is the largest bigint: valid, but no such shift.
    # Anything bigger can't be a bigint, so the URL doesn't match at all.
    login_as(client, coordinator_id())
    for url in (f"/shifts/{shift_id}", f"/requests/{shift_id}", f"/hours/{shift_id}"):
        resp = client.get(url)
        assert resp.status_code == 404, url
        assert b"We couldn't find that page" in resp.data


def test_unexpected_error_gets_friendly_500(app, client, monkeypatch):
    # In tests Flask normally re-raises errors; turn that off to see the real page.
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)
    resp = client.get("/_test/crash")
    assert resp.status_code == 500
    assert b"Something went wrong" in resp.data
    assert b"secret internal detail" not in resp.data


# ---------- startup checks ----------

def test_refuses_to_start_with_short_secret_key(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "x" * 31)
    with pytest.raises(RuntimeError, match="at least 32 characters"):
        create_app({"TESTING": True})


def test_starts_with_32_character_secret_key(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "x" * 32)
    assert create_app({"TESTING": True}).config["SECRET_KEY"] == "x" * 32


# ---------- deployment ----------

def test_procfile_runs_gunicorn_with_limits():
    # 2 workers x 4 threads, and a stuck request is killed after 30 seconds.
    procfile = (Path(__file__).resolve().parent.parent / "Procfile").read_text().strip()
    assert procfile == "web: gunicorn --bind :$PORT --workers 2 --threads 4 --timeout 30 app:app"


# ---------- teachers see volunteer names, not emails ----------

def test_teacher_pages_never_show_volunteer_emails(client, cleanup_test_data):
    school = make_school()
    teacher = make_user("teacher", school_id=school["id"])
    named = make_user("volunteer", status="active", display_name="Vera Helper")
    unnamed = make_user("volunteer", status="active")  # no display name
    request = make_request(school["id"], teacher["id"], status="approved")

    # Both worked a past shift (hours, attendance), and both are on a
    # future shift: one confirmed, one on the waitlist.
    past = make_shift(school["id"], request["id"], start_in=timedelta(days=-2))
    future = make_shift(school["id"], request["id"], capacity=1)
    for v in (named, unnamed):
        make_signup(past["id"], v["id"], status="present")
    make_signup(future["id"], unnamed["id"])
    make_signup(future["id"], named["id"], status="waitlisted")

    login_as(client, teacher["id"])
    pages = {}
    for url in ["/dashboard", "/requests", f"/requests/{request['id']}",
                f"/shifts/{past['id']}", f"/shifts/{future['id']}",
                "/reports", "/reports/staffing",
                f"/hours/{named['id']}", f"/hours/{unnamed['id']}"]:
        resp = client.get(url)
        assert resp.status_code == 200, url
        pages[url] = resp.data
        for v in (named, unnamed):
            # Neither the email nor the part before "@" (which contains no "@").
            assert v["email"].split("@")[0].encode() not in resp.data, f"{url} shows an email"

    # The names are shown instead; with no display name, "Volunteer #<id>".
    unnamed_name = f"Volunteer #{unnamed['id']}".encode()
    for url in [f"/shifts/{past['id']}", f"/shifts/{future['id']}", "/reports"]:
        assert b"Vera Helper" in pages[url] and unnamed_name in pages[url], url
    assert b"Vera Helper" in pages[f"/hours/{named['id']}"]
    assert unnamed_name in pages[f"/hours/{unnamed['id']}"]

    # The coordinator still sees emails.
    login_as(client, coordinator_id())
    for url in [f"/shifts/{future['id']}", "/reports", f"/hours/{named['id']}"]:
        assert named["email"].encode() in client.get(url).data, url


# ---------- 403 page heading ----------

def test_card_headings_use_normal_letter_spacing(client):
    """The 403 page heading is a .form-card h1; it must not inherit the
    homepage's tight letter spacing, which squeezed its words together."""
    css = client.get("/static/styles.css").get_data(as_text=True)
    rule = css.split(".form-card h1 {", 1)[1].split("}", 1)[0]
    assert "letter-spacing: normal;" in rule
