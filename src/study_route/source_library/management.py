"""User-confirmed actions. Library links never grant these capabilities to tools."""

import hashlib
import json
import re
import shutil

from study_route.materials import editions, library

from . import catalog, selection


class StaleImpact(ValueError):
    pass


def impact(db, lid, mid=None):
    if lid not in catalog.all_ids(db):
        raise KeyError("资料库不可用")
    docs = [
        (row[0], row[1])
        for row in db.execute(
            "SELECT id,version FROM materials WHERE library_id=? AND (? IS NULL OR id=?) ORDER BY id",
            (lid, mid, mid),
        )
    ]
    if mid is not None and not docs:
        raise KeyError("文件不可用")
    workspaces = [
        dict(r)
        for r in db.execute(
            """SELECT id,title FROM projects WHERE id IN (
        SELECT project_id FROM project_library_refs WHERE library_id=? UNION SELECT project_id FROM home_workspace)
        ORDER BY id""",
            (lid,),
        )
    ]
    revision = hashlib.sha256(json.dumps([lid, mid, docs, workspaces]).encode()).hexdigest()
    return dict(workspaces=workspaces, file_count=len(docs), revision=revision)


def _purge(root, mid):
    directory = root / "materials"
    target = directory / mid
    if (
        not re.fullmatch("[a-f0-9]{32}", mid)
        or directory.is_symlink()
        or target.is_symlink()
        or target.resolve().parent != directory.resolve()
    ):
        raise OSError("受管目录异常")
    if target.exists():
        shutil.rmtree(target)


def retry_cleanup(db, root):
    for (mid,) in db.execute("SELECT material_id FROM library_cleanup").fetchall():
        try:
            _purge(root, mid)
        except OSError:
            continue
        db.execute("DELETE FROM library_cleanup WHERE material_id=?", (mid,))
    return db.execute("SELECT count(*) FROM library_cleanup").fetchone()[0]


def delete(db, root, lid, mid, confirmed):
    """Own the write transaction. Commit revocation before attempting disk cleanup."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    affected = impact(db, lid, mid)
    if affected["revision"] != confirmed:
        raise StaleImpact("影响范围已改变，请刷新后重新确认")
    with db:
        ids = [
            r[0]
            for r in db.execute(
                "SELECT id FROM materials WHERE library_id=? AND (? IS NULL OR id=?)",
                (lid, mid, mid),
            )
        ]
        for key in ids:
            db.execute("INSERT INTO library_cleanup VALUES(?)", (key,))
            editions.forget(db, key)
        if mid is None:
            for row in affected["workspaces"]:
                selection.revoke(db, row["id"], lid)
            db.execute("DELETE FROM source_libraries WHERE id=?", (lid,))
    with db:
        retry_cleanup(db, root)
        pending = {r[0] for r in db.execute("SELECT material_id FROM library_cleanup")}
    return "cleanup_pending" if pending.intersection(ids) else "deleted"


def rebuild_library(db, lid):
    if lid not in catalog.all_ids(db):
        raise KeyError("资料库不可用")
    for d in editions.list_files(db, lid):
        db.execute(
            """DELETE FROM material_fts WHERE rowid IN
        (SELECT passage_rowid FROM material_passages WHERE material_id=? AND version=?)""",
            (d["id"], d["version"]),
        )
        library.index_cached(db, d["id"], d["version"], library.parser_version(d["format"]))
