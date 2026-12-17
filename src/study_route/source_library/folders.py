"""Local, explicitly permitted folder imports. No source file is ever written."""

import os
import sqlite3
import stat
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from study_route.materials import editions, formats


def enabled():
    return os.getenv("STUDYROUTE_LOCAL_FOLDERS") == "1" and bool(
        os.getenv("STUDYROUTE_LOCAL_FOLDER_ROOTS", "").strip()
    )


def require_local():
    if not enabled():
        raise PermissionError("当前环境未开放本机文件夹")


def checked(folder, *, db=None, root=None):
    require_local()
    path = Path(folder)
    if not path.is_absolute() or ".." in path.parts:
        raise PermissionError("需要已允许的本机绝对路径")
    roots = [
        Path(r).resolve()
        for r in os.environ["STUDYROUTE_LOCAL_FOLDER_ROOTS"].split(os.pathsep)
        if r and Path(r).is_absolute()
    ]
    if not any(path.is_relative_to(r) for r in roots):
        raise PermissionError("目录不在允许范围内")
    path = path.resolve()
    if not any(path.is_relative_to(r) for r in roots):
        raise PermissionError("目录不在允许范围内")
    if db is not None:
        main = next(r[2] for r in db.execute("PRAGMA database_list") if r[1] == "main")
        if not main:
            raise PermissionError("不能核对数据目录")
        root = Path(main).parent
    if root is None:
        raise PermissionError("不能核对数据目录")
    data = root.resolve()
    if path.is_relative_to(data) or data.is_relative_to(path):
        raise PermissionError("来源和应用的数据目录不能重叠")
    if not path.is_dir():
        raise ValueError("本机文件夹不存在")
    return path


def bind(db, lid, folder):
    path = checked(folder, db=db)
    return db.execute(
        """INSERT INTO library_folders VALUES(?,?,?) ON CONFLICT(library_id,path)
        DO UPDATE SET path=excluded.path RETURNING id""",
        (uuid4().hex, lid, str(path)),
    ).fetchone()[0]


def files(folder):
    require_local()
    for item in sorted(folder.iterdir()):
        if item.is_symlink():
            continue
        if item.is_dir():
            yield from files(item)
        elif item.is_file() and item.suffix.lower() in formats.supported_extensions():
            yield item


def read(folder, item, limit):
    """Never follow a file or directory symlink between discovery and the read."""
    require_local()
    relative = item.relative_to(folder)
    if ".." in relative.parts or not relative.parts:
        raise PermissionError("文件路径越界")
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(folder.anchor, directory_flags)
        try:
            for part in item.parts[1:-1]:
                child = os.open(part, directory_flags, dir_fd=fd)
                os.close(fd)
                fd = child
            raw = os.open(item.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        finally:
            os.close(fd)
        with os.fdopen(raw, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise PermissionError("仅支持普通文件")
            return fh.read(limit + 1)
    if item.resolve(strict=True) != item or not item.is_file():
        raise PermissionError("文件路径越界")
    with item.open("rb") as fh:
        if item.resolve(strict=True) != item or not os.path.samestat(
            os.fstat(fh.fileno()), item.stat()
        ):
            raise PermissionError("文件已变化")
        return fh.read(limit + 1)


def sync_folder(db, root, lid, binding_id):
    require_local()
    row = db.execute(
        "SELECT path FROM library_folders WHERE library_id=? AND id=?", (lid, binding_id)
    ).fetchone()
    if not row:
        raise KeyError("文件夹未关联")
    folder = checked(row[0], root=root)
    if str(folder) != row[0]:
        raise PermissionError("不能同步已变化的目录或数据目录")
    result = []
    for item in files(folder):
        path = item.relative_to(folder).as_posix()
        try:
            raw = read(folder, item, 24 * 1024 * 1024)
            with db:
                uploaded = editions.put(db, root, lid, path, raw)
            result.append({"path": path, **asdict(uploaded)})
        except (OSError, ValueError, sqlite3.Error):
            result.append({"path": path, "status": "failed", "detail": "未能同步，已保留原版"})
    return result
