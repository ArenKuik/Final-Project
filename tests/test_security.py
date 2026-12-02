"""Fixes from the AI security review: headers, error pages, startup checks,
deployment settings, and what teachers can see about volunteers."""
import pytest

from volunteerconnect import create_app


@pytest.fixture(scope="module")
def app():
    return create_app({"TESTING": True, "WTF_CSRF_ENABLED": False})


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
