"""Authenticate a read-only preview across requests and process restarts."""

import hashlib
import hmac
import json


def init_db(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS preview_signer(id INTEGER PRIMARY KEY,secret BLOB NOT NULL)"
    )
    db.execute("INSERT OR IGNORE INTO preview_signer VALUES(1,randomblob(32))")
    db.execute("CREATE TABLE IF NOT EXISTS preview_receipts(token TEXT PRIMARY KEY)")


def sign(db, scope, revision, changes):
    key = db.execute("SELECT secret FROM preview_signer WHERE id=1").fetchone()[0]
    message = json.dumps([scope, revision, changes], sort_keys=True, ensure_ascii=False).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def accept(db, scope, revision, changes, token, current):
    from study_route.turns.questions import SubmissionConflict

    if not hmac.compare_digest(sign(db, scope, revision, changes), token):
        raise ValueError("提交内容与预览不符")
    if db.execute("SELECT 1 FROM preview_receipts WHERE token=?", (token,)).fetchone():
        return False
    if revision != current:
        raise SubmissionConflict("预览已过期")
    db.execute("INSERT INTO preview_receipts VALUES(?)", (token,))
    return True
