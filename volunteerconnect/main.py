"""The homepage and the logged-in dashboard."""
from flask import Blueprint, g, render_template

from .clearance_warnings import annotate_clearances, request_today_la
from .db import query
from .decorators import login_required
from .forms import CLEARANCE_TYPES

bp = Blueprint("main", __name__)


@bp.route("/")
def home():
    return render_template("index.html")


@bp.route("/dashboard")
@login_required
def dashboard():
    clearance_rows = []
    if g.user["role"] == "volunteer":
        rows = query(
            "SELECT type, expires_on FROM clearances "
            "WHERE volunteer_id = %s ORDER BY type",
            (g.user["id"],),
        )
        clearance_rows = annotate_clearances(rows, request_today_la())
    return render_template(
        "dashboard.html",
        clearances=clearance_rows,
        clearance_labels=dict(CLEARANCE_TYPES),
    )
