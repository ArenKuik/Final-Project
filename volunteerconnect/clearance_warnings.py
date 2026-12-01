"""Shared clearance expiry warning calculations for dashboard and coordinator views."""
from datetime import date

from flask import g, has_request_context

from .db import today_la

WARNING_DAYS = 30
URGENT_WARNING_DAYS = 7


def request_today_la():
    """Return one Los Angeles reference date per request."""
    if not has_request_context():
        return today_la()
    if not hasattr(g, "clearance_reference_date"):
        g.clearance_reference_date = today_la()
    return g.clearance_reference_date


def expiry_status(expires_on: date, today: date) -> dict:
    """Return display details for a clearance, using the supplied local date."""
    days_remaining = (expires_on - today).days
    if days_remaining < 0:
        status = "expired"
        label = "Expired"
        message = "Expired."
        guidance = "Contact the coordinator about renewal."
    elif days_remaining == 0:
        status = "expires-today"
        label = "Expires today"
        message = "Expires today."
        guidance = "Contact the coordinator to renew."
    elif days_remaining <= URGENT_WARNING_DAYS:
        status = "urgent"
        label = "Urgent renewal"
        message = f"Expires in {days_remaining} day{'s' if days_remaining != 1 else ''}."
        guidance = "Contact the coordinator to renew."
    elif days_remaining <= WARNING_DAYS:
        status = "expiring-soon"
        label = "Expiring soon"
        message = f"Expires in {days_remaining} day{'s' if days_remaining != 1 else ''}."
        guidance = "Contact the coordinator to renew."
    else:
        status = "valid"
        label = "Valid"
        message = f"{days_remaining} day{'s' if days_remaining != 1 else ''} remaining."
        guidance = None

    relative_days = (
        f"{abs(days_remaining)} day{'s' if abs(days_remaining) != 1 else ''} past expiration"
        if days_remaining < 0 else
        f"{days_remaining} day{'s' if days_remaining != 1 else ''} remaining"
    )

    return {
        "days_remaining": days_remaining,
        "relative_days": relative_days,
        "expiry_status": status,
        "expiry_label": label,
        "expiry_message": message,
        "expiry_guidance": guidance,
    }


def annotate_clearances(clearances, today):
    """Add consistent expiry display fields to a collection of clearance rows."""
    return [
        {**clearance, **expiry_status(clearance["expires_on"], today)}
        for clearance in clearances
    ]
