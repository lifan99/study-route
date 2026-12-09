"""Stable names for native runs. Legacy rows and their event streams stay in place."""

import sqlite3


def migrate(db: sqlite3.Connection) -> None:
    """Run inside the application's startup write transaction, including on repeated opens.

    A study submission and an activity request may have the same public identifier.
    The view preserves both namespaces. Reads never create historical events.
    """
    if "engine_version" not in {r[1] for r in db.execute("PRAGMA table_info(activity_runs)")}:
        db.execute("ALTER TABLE activity_runs ADD COLUMN engine_version INTEGER NOT NULL DEFAULT 1")
    db.execute("""CREATE VIEW IF NOT EXISTS turn_run_aliases AS
        SELECT project_id, 'activity' AS kind, request_id AS submission_id, id AS turn_id,
               engine_version FROM activity_runs
        UNION ALL
        SELECT project_id, 'study', submission_id, id, 1 FROM study_turns""")
