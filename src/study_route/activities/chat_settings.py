"""The local workspace's revisioned, opt-in grant for new ordinary-chat search."""

import sqlite3


def migrate(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS chat_vision_settings(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        enabled INTEGER NOT NULL,recipient TEXT NOT NULL, revision INTEGER NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO chat_vision_settings VALUES(1,0,'',0)")
    db.execute("""CREATE TABLE IF NOT EXISTS chat_web_settings(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
        revision INTEGER NOT NULL CHECK(revision>=0)
    )""")
    db.execute("INSERT OR IGNORE INTO chat_web_settings VALUES(1,0,0)")


def consent(db: sqlite3.Connection) -> tuple[bool, int]:
    enabled, revision = db.execute(
        "SELECT enabled,revision FROM chat_web_settings WHERE singleton=1"
    ).fetchone()
    return bool(enabled), revision
