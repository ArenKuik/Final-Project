"""Fixes from the AI security review: headers, error pages, startup checks,
deployment settings, and what teachers can see about volunteers."""
from pathlib import Path

import pytest

from tests.helpers import coordinator_id, login_as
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
