"""SQLite connections for the local workspace. Callers own their write transactions."""

import os
import sqlite3
import sys
from pathlib import Path

from .legacy_names import LEGACY_DATABASE, LEGACY_NAME

DATABASE = "study-route.sqlite3"


def has_database(root: Path) -> bool:
    return any((root / name).exists() for name in (DATABASE, LEGACY_DATABASE))


def default_data_dir() -> Path:
    if configured := os.environ.get("STUDYROUTE_DATA_DIR"):
        return Path(configured).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
        current, previous = base / "StudyRoute", base / LEGACY_NAME.capitalize()
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
        current, previous = base / "study-route", base / LEGACY_NAME
    if not (current / DATABASE).exists() and has_database(previous):
        raise ValueError(f"检测到原数据目录 {previous}。请将 STUDYROUTE_DATA_DIR 指向新的空目录。")
    return current


def has_legacy_database(root: Path) -> bool:
    return os.path.lexists(root / LEGACY_DATABASE)


def connect(root: Path) -> sqlite3.Connection:
    if has_legacy_database(root):
        raise ValueError("检测到旧数据库。请将 STUDYROUTE_DATA_DIR 指向新的空目录。")
    db = sqlite3.connect(root / DATABASE, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db
