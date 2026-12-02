"""How a volunteer is named on a page.

A volunteer's email is contact information, which only the coordinator may
see (PRD, Privacy). Everyone else, e.g. a teacher, sees the volunteer's
display name, or "Volunteer #<id>" if they didn't set one. (Not the part of
the email before "@": that is most of the email.)
"""
from flask import g


def display_name(row):
    """The volunteer's display name, or "Volunteer #<id>" if they have none."""
    return (row.get("display_name") or "").strip() or f"Volunteer #{row['volunteer_id']}"


def name_volunteers(rows):
    """Give each volunteer row a "name" to show on the page.

    The coordinator sees the email. For anyone else the email is deleted
    from the row, so a template can't show it by mistake.
    Each row needs "volunteer_id", "email" and "display_name" columns.
    """
    for row in rows:
        if g.user["role"] == "coordinator":
            row["name"] = row["email"]
        else:
            row["name"] = display_name(row)
            del row["email"]
    return rows
