"""The local workspace's revisioned, opt-in grant for new ordinary-chat search."""

import sqlite3
from dataclasses import dataclass
from typing import Literal

WebMode = Literal["off", "summary", "public"]


@dataclass(frozen=True)
class WebGrant:
    mode: WebMode
    revision: int
    route: str | None
    fetch: bool

    @property
    def available(self):
        return bool(self.route or self.fetch)


def migrate(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS chat_vision_settings(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        enabled INTEGER NOT NULL,recipient TEXT NOT NULL, revision INTEGER NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO chat_vision_settings VALUES(1,0,'',0)")
    db.execute("""CREATE TABLE IF NOT EXISTS chat_web_settings(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
        revision INTEGER NOT NULL CHECK(revision>=0)
    )""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(chat_web_settings)")}
    if "public" not in columns:
        db.execute(
            "ALTER TABLE chat_web_settings ADD COLUMN public INTEGER NOT NULL DEFAULT 0 CHECK(public IN (0,1))"
        )
    db.execute("INSERT OR IGNORE INTO chat_web_settings(singleton,enabled,revision) VALUES(1,0,0)")


def web_grant(db: sqlite3.Connection, *, route: str | None = None, fetch: bool = False) -> WebGrant:
    """Combine the user's choice with the operator capabilities at this instant."""
    enabled, revision, public = db.execute(
        "SELECT enabled,revision,public FROM chat_web_settings WHERE singleton=1"
    ).fetchone()
    mode = "off" if not enabled else "public" if public else "summary"
    # The public grant also permits mixed sources and follow-up queries. If a
    # host now allows summaries only, require an explicit switch to that mode.
    search = mode == "summary" or (mode == "public" and fetch)
    return WebGrant(mode, revision, route if search else None, fetch and mode == "public")


def consent(db: sqlite3.Connection) -> tuple[bool, int]:
    grant = web_grant(db)
    return grant.mode != "off", grant.revision


# Exact ModelGateway.route_id pins (protocol, scheme, host, port, path, model).
# Only configurations exercised by tests/test_native_gateway.py are registered.
# Synthetic wire compatibility is not a live availability or access grant.
NATIVE_COMPATIBILITY = {
    # http://127.0.0.1/v1
    (
        "b2f450a76c4fb933303fe8d162b01a44ee0bd546a639b3518d45ed714790cfa8",
        "fixed-chat",
        "native-v1",
    ): frozenset({"parallel_tool_calls"}),
    # https://api.deepseek.com/v1
    (
        "445ddac5a6e99747e6b8e858f943d275c2821f3a6d6211b06f943686667d909c",
        "deepseek-flash",
        "native-v1",
    ): frozenset({"reasoning_content"}),
}
