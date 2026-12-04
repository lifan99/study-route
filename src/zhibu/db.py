"""SQLite connections for the local workspace. Callers own their write transactions."""

import os
import sqlite3
import sys
from pathlib import Path


def default_data_dir() -> Path:
    if configured := os.environ.get("ZHIBU_DATA_DIR"):
        return Path(configured).expanduser()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Zhibu"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "zhibu"


def connect(root: Path) -> sqlite3.Connection:
    db = sqlite3.connect(root / "zhibu.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db
