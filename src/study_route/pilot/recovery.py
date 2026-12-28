"""Cold, one-member recovery. The trial registry never travels in the backup."""

import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from ..backup import _digest, _material_paths
from ..db import DATABASE, connect
from ..private_spaces import Space
from ..workspace_files import paths
from ..workspace_files.store import _read
from .registry import HEX, blocked, exclusive, inspect_space

# An interrupted task can still own a staged effect. Only terminal tasks are
# eligible. Never replay, discard, approve or reconcile work merely to copy it.
_BUSY = (
    "SELECT 1 FROM agent_tasks WHERE active OR pending IS NOT NULL OR state NOT IN ('failed','completed','canceled')",
    "SELECT 1 FROM runtime_turns WHERE phase NOT IN ('failed','completed','canceled')",
    "SELECT 1 FROM activity_runs WHERE state NOT IN ('failed','completed','canceled')",
    "SELECT 1 FROM study_turns WHERE state='running'",
    "SELECT 1 FROM workspace_file_intents WHERE state IN ('prepared','reconciliation_required')",
    "SELECT 1 FROM workspace_file_retired",
    "SELECT 1 FROM runtime_calls WHERE state IN ('sent','unknown')",
)


def _inventory(root: Path):
    """All directories, regular files and publication tags. No links, devices or live WAL."""
    if not root.is_dir() or root.resolve() != root.absolute():
        raise ValueError("必须使用独立的停机目录")

    def fail(error):
        raise error

    result = {}
    for parent, dirs, files in root.walk(on_error=fail):
        for sub in dirs:
            result[str((parent / sub).relative_to(root))] = None
        for file in files:
            path = parent / file
            if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
                raise ValueError("备份只接受独立普通文件")
            if parent == root and file in {
                DATABASE + "-shm",
                DATABASE + "-wal",
                DATABASE + "-journal",
            }:
                if not file.endswith("-shm") and path.stat().st_size:
                    raise ValueError("数据库仍有未合并的日志，请先正常关停")
                continue
            record = {"sha256": _digest(path)}
            attr = "user.studyroute.effect"
            if attr in os.listxattr(path):
                record["effect"] = os.getxattr(path, attr).hex()
            result[str(path.relative_to(root))] = record
    return result


def _copy(source: Path, target: Path, manifest: dict):
    if _inventory(source) != manifest:
        raise ValueError("备份与原清单不一致")
    target.mkdir(mode=0o700)
    for key in sorted(manifest):
        if manifest[key] is None:
            (target / key).mkdir(mode=0o700)
        else:
            shutil.copy2(source / key, target / key)
    if _inventory(target) != manifest or _inventory(source) != manifest:
        raise ValueError("文件或写入标记不一致，副本未启用")


def _proofs(db):
    return db.execute("""SELECT i.effect_id,i.project_id,i.file_id,i.version,i.digest,c.published_stamp
        FROM workspace_file_intents i JOIN workspace_file_commits c USING(effect_id)
        JOIN workspace_files f ON f.project_id=i.project_id AND f.file_id=i.file_id
        AND f.version=i.version AND f.digest=i.digest AND f.path=i.path
        WHERE i.state='applied' AND i.operation<>'delete'""")


def _identity(db, row):
    with paths.directory(db, row["project_id"]) as folder:
        return paths.identity(
            folder, paths.object_name(row["file_id"], row["version"]), row["digest"]
        )


def _audit(trial, space, manifest):
    enabled, usage = inspect_space(trial, space)
    if not enabled or usage["held_sends"]:
        raise ValueError("所有者已停用或存在未决发送")
    database = space.root / DATABASE
    originals = _material_paths(database)
    for key, digest in originals.items():
        if (manifest.get(key) or {}).get("sha256") != digest:
            raise ValueError("资料版本与原件不符")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if (
            db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("数据库完整性校验未通过")
        if any(db.execute(q).fetchone() for q in _BUSY):
            raise ValueError("请先完成、取消或核对未决任务及写入")
        db.row_factory = sqlite3.Row
        for row in db.execute("SELECT * FROM workspace_files"):
            _read(db, row)
        stamps = {}
        for row in _proofs(db):
            original = _identity(db, row)
            if (
                row["published_stamp"] != original
                or original.rsplit(":", 1)[-1] != row["effect_id"].encode().hex()
            ):
                raise ValueError("原写入回执与现有对象不符")
            stamps[row["effect_id"]] = original
        counts = {
            table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in (
                "material_versions",
                "material_passages",
                "material_fts",
                "workspace_files",
                "chat_recipients",
                "runtime_turns",
                "agent_tasks",
            )
        }
    return {
        "subject": space.subject,
        "trial": trial.trial,
        "usage": usage,
        "counts": counts,
        "published": stamps,
    }


def _bind_copies(target: Path, proofs):
    """Only certify the exact new copies of current, previously valid commits."""
    if not proofs:
        return
    with closing(connect(target)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        originals = dict(proofs)
        for row in _proofs(db).fetchall():
            effect = row["effect_id"]
            new = _identity(db, row)
            if (
                originals.pop(effect, None) != row["published_stamp"]
                or new.rsplit(":", 1)[-1] != effect.encode().hex()
            ):
                raise ValueError("无法核实文件写入凭据")
            db.execute(
                "UPDATE workspace_file_commits SET published_stamp=? WHERE effect_id=?",
                (new, effect),
            )
        if originals:
            raise ValueError("原写入回执缺失")


def backup(root: Path, name: str):
    with exclusive(root) as trial:
        member = trial.member(name)
        source = Space(name, root / "spaces" / member.slot)
        if blocked(root, name):
            raise ValueError("此学生已停用")
        listing = _inventory(source.root)
        verified = _audit(trial, source, listing)
        token = uuid4().hex
        folder = root / "backups" / token
        if folder.parent.is_symlink():
            raise ValueError("请使用本机备份目录")
        folder.mkdir(parents=True, mode=0o700)
        _copy(source.root, folder / "data", listing)
        meta = folder / "manifest.json"
        meta.write_text(
            json.dumps(
                dict(token=token, slot=member.slot, files=listing, **verified), sort_keys=True
            )
        )
        member.checkpoint = _digest(meta)
        trial.write(root)
        return token


def restore(root: Path, name: str, token: str):
    """A failed check leaves an isolated cold backup, never a routable second owner."""
    with exclusive(root) as trial:
        member = trial.member(name)
        if not re.fullmatch(HEX, token) or not member.checkpoint or blocked(root, name):
            raise ValueError("无法证明是最新且有效的备份，保持隔离")
        folder = root / "backups" / token
        file = folder / "manifest.json"
        if file.resolve() != file.absolute() or _digest(file) != member.checkpoint:
            raise ValueError("备份与当前独立登记不符，保持隔离")
        meta = json.loads(file.read_bytes())
        if (meta["token"], meta["subject"], meta["trial"], meta["slot"]) != (
            token,
            name,
            trial.trial,
            member.slot,
        ):
            raise ValueError("备份归属不符")
        old = root / "spaces" / member.slot
        # If present it must not have advanced since the seal. If lost, the
        # external uninterrupted stop + checkpoint proves no newer app start.
        if os.path.lexists(old) and _inventory(old) != meta["files"]:
            raise ValueError("原目录已变，请隔离并人工核对")
        slot = uuid4().hex
        target = Space(name, root / "spaces" / slot)
        _copy(folder / "data", target.root, meta["files"])
        _bind_copies(target.root, meta["published"])
        after = _audit(trial, target, _inventory(target.root))
        for key in ("subject", "trial", "counts", "usage"):
            if after[key] != meta[key]:
                raise ValueError("恢复后账目或记录不一致")
        if set(after["published"]) != set(meta["published"]) or blocked(root, name):
            raise ValueError("写入回执或访问权已变化，保持隔离")
        member.slot = slot
        member.checkpoint = None
        trial.write(root)
        return {
            "previous": str(old),
            "restored": str(target.root),
            "counts": after["counts"],
            "usage": after["usage"],
        }
