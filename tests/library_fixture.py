"""Helpers for setting up libraries in isolated tests."""


def put_selection(client, url, *, json):
    """Set up a choice from its current version without retrying conflicts."""
    current = client.get(url).raise_for_status()
    return client.put(url, json=json, headers={"If-Match": current.headers["etag"]})


def mark_project_materials(db):
    """Give fixtures current owner fields when testing unrelated old records."""
    db.execute("ALTER TABLE materials ADD COLUMN library_id TEXT")
    db.execute("ALTER TABLE materials ADD COLUMN relative_directory TEXT NOT NULL DEFAULT ''")
