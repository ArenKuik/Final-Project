"""VolunteerConnect application factory.

create_app() builds the Flask app: it reads config from environment
variables, turns on CSRF protection, makes sure the database schema exists,
seeds the coordinator, and registers the routes.
"""
import os
from datetime import timedelta

from dotenv import load_dotenv
from flask import Flask, g, render_template
from flask_wtf.csrf import CSRFProtect
from werkzeug.routing import IntegerConverter

from . import db

csrf = CSRFProtect()


def _require_env(name):
    """Return an environment variable, or stop with a clear message if it is missing."""
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


MIN_SECRET_KEY_LENGTH = 32


def _secret_key():
    """Return SECRET_KEY, refusing to start if it is too short to be safe.
    (It signs the session cookie; a short key could be guessed.)"""
    key = _require_env("SECRET_KEY")
    if len(key) < MIN_SECRET_KEY_LENGTH:
        raise RuntimeError(
            f"SECRET_KEY must be at least {MIN_SECRET_KEY_LENGTH} characters long. "
            "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
        )
    return key


def _travel_buffer_minutes():
    """Return the configured minimum travel time, defaulting to 30 minutes."""
    value = os.environ.get("TRAVEL_BUFFER_MINUTES", "30")
    try:
        minutes = int(value)
    except ValueError as exc:
        raise RuntimeError("TRAVEL_BUFFER_MINUTES must be a non-negative integer.") from exc
    if minutes < 0:
        raise RuntimeError("TRAVEL_BUFFER_MINUTES must be a non-negative integer.")
    return minutes


# The largest id a PostgreSQL bigint column can hold.
BIGINT_MAX = 2**63 - 1


class BigintConverter(IntegerConverter):
    """Used for every <int:...> in a route. An id too big for a bigint doesn't
    match the URL, so it gets a 404 instead of a database error (500)."""

    def __init__(self, map, *args, **kwargs):
        kwargs.setdefault("max", BIGINT_MAX)
        super().__init__(map, *args, **kwargs)


def create_app(test_config=None):
    # Locally, read variables from .env. On Cloud Run there is no .env file,
    # and the variables come from the service configuration instead.
    load_dotenv()

    app = Flask(__name__)
    # Must be set before the blueprints add their routes (see BigintConverter).
    app.url_map.converters["int"] = BigintConverter
    app.config.update(
        SECRET_KEY=_secret_key(),
        DATABASE_URL=_require_env("DATABASE_URL"),
        TRAVEL_BUFFER_MINUTES=_travel_buffer_minutes(),
        DEBUG=os.environ.get("FLASK_DEBUG", "0") == "1",
        # Session cookie: only sent over HTTPS, hidden from JavaScript,
        # and not sent on cross-site POSTs.
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # Logins expire after 8 hours (login() marks the session permanent,
        # which is what makes Flask apply this lifetime to the cookie).
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        # By default Flask re-sends the session cookie on every request with a
        # fresh 8-hour expiry, so an active (or stolen) session never expires.
        # False: the cookie is only re-sent when the session changes, so the
        # 8 hours count from login, not from the last click.
        SESSION_REFRESH_EACH_REQUEST=False,
    )
    if test_config:
        app.config.update(test_config)

    # Every POST form must carry a CSRF token (used by later features).
    csrf.init_app(app)

    # Create any missing tables and the coordinator account.
    db.init_db(app.config["DATABASE_URL"])
    # Close each request's database connection when the request ends.
    app.teardown_appcontext(db.close_db)

    from .auth import bp as auth_bp, load_current_user
    from .forms import LogoutForm
    from .clearances import bp as volunteers_bp
    from .help_requests import bp as help_requests_bp
    from .main import bp as main_bp
    from .reports import bp as reports_bp
    from .schools import bp as schools_bp
    from .signups import bp as signups_bp
    from .swaps import bp as swaps_bp
    app.register_blueprint(main_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(schools_bp)
    app.register_blueprint(volunteers_bp)
    app.register_blueprint(help_requests_bp)
    app.register_blueprint(signups_bp)
    app.register_blueprint(swaps_bp)
    app.register_blueprint(reports_bp)

    # Load the logged-in user (or None) into g.user before every request.
    app.before_request(load_current_user)

    @app.context_processor
    def inject_user():
        # Makes `current_user` and the navbar's logout form available in every template.
        return {"current_user": g.get("user"), "logout_form": LogoutForm()}

    @app.template_filter("hours")
    def format_hours(value):
        """3.50 -> "3.5", 2.00 -> "2", 0.25 -> "0.25"."""
        return f"{float(value or 0):.2f}".rstrip("0").rstrip(".")

    @app.after_request
    def add_security_headers(response):
        # Don't let other sites show our pages in a frame (clickjacking).
        # X-Frame-Options is for older browsers; frame-ancestors for newer ones.
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        # Browsers must trust our Content-Type instead of guessing it.
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Send the full URL as Referer only to our own site.
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.errorhandler(403)
    def forbidden(error):
        return render_template("403.html"), 403

    @app.errorhandler(404)
    def not_found(error):
        return render_template("404.html"), 404

    @app.errorhandler(500)
    def server_error(error):
        # Shown for any unexpected error. The details go to the log, never the page.
        return render_template("500.html"), 500

    @app.errorhandler(409)
    def conflict(error):
        # e.g. approving a request that was already rejected
        return render_template("409.html", message=error.description), 409

    return app
