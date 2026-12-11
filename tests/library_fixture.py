"""Give temporary fixtures current owner fields when testing unrelated old records."""


def mark_project_materials(db):
    db.execute("ALTER TABLE materials ADD COLUMN library_id TEXT")
    db.execute("ALTER TABLE materials ADD COLUMN relative_directory TEXT NOT NULL DEFAULT ''")
