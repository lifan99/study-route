"""Local, explicitly permitted folder imports. No source file is ever written."""

import os
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from study_route.materials import editions, formats


def enabled():
    return os.getenv("ZHIBU_LOCAL_FOLDERS") == "1" and bool(
        os.getenv("ZHIBU_LOCAL_FOLDER_ROOTS", "").strip()
    )


def require_local():
    if not enabled():
        raise PermissionError("当前环境未开放本机文件夹")


def checked(folder):
    require_local()
    path = Path(folder)
    if not path.is_absolute() or ".." in path.parts:
        raise PermissionError("需要已允许的本机绝对路径")
    roots = [
        Path(r).resolve()
        for r in os.environ["ZHIBU_LOCAL_FOLDER_ROOTS"].split(os.pathsep)
        if r and Path(r).is_absolute()
    ]
    if not any(path.is_relative_to(r) for r in roots):
        raise PermissionError("目录不在允许范围内")
    path = path.resolve()
    if not any(path.is_relative_to(r) for r in roots):
        raise PermissionError("目录不在允许范围内")
    if not path.is_dir():
        raise ValueError("本机文件夹不存在")
    return path


def bind(db, lid, folder):
    path = checked(folder)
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


def sync_folder(db, root, lid, binding_id):
    require_local()
    row = db.execute(
        "SELECT path FROM library_folders WHERE library_id=? AND id=?", (lid, binding_id)
    ).fetchone()
    if not row:
        raise KeyError("文件夹未关联")
    folder = checked(row[0])
    if str(folder) != row[0] or root.resolve().is_relative_to(folder):
        raise PermissionError("不能同步已变化的目录或数据目录")
    result = []
    for item in files(folder):
        path = item.relative_to(folder).as_posix()
        try:
            if not item.resolve(strict=True).is_relative_to(folder):
                raise PermissionError("文件路径越界")
            with item.open("rb") as fh:
                raw = fh.read(24 * 1024 * 1024 + 1)
            with db:
                uploaded = editions.put(db, root, lid, path, raw)
            result.append({"path": path, **asdict(uploaded)})
        except (OSError, ValueError):
            result.append({"path": path, "status": "failed", "detail": "未能同步，已保留原版"})
    return result
