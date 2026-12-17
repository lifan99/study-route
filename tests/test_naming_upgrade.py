"""Upgrade checks run on disposable workspaces and frozen identifiers only."""

import json
import sqlite3
import sys
import tomllib
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import pytest
from test_app import api, pdf, project
from test_backup import command

from study_route.activities.chat_turn import tool_execution_route
from study_route.app import create_app
from study_route.backup import BackupError, migrate_database, restore_backup
from study_route.db import DATABASE, default_data_dir
from study_route.legacy_names import LEGACY_DATABASE, LEGACY_ENV_PREFIX, LEGACY_NAME
from study_route.turns.questions import _id


def test_published_entry_points_use_the_same_name():
    root = Path(__file__).resolve().parents[1]
    scripts = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "scripts"
    ]
    assert scripts["study-route"] == "study_route.app:main"
    assert scripts["study-route-replay"] == "study_route.replay:main"
    for path in ("web/package.json", "web/package-lock.json"):
        assert (
            json.loads((root / path).read_text(encoding="utf-8"))["name"] == "study-route-workbench"
        )
    for path in (
        "README.md",
        "pyproject.toml",
        "docs/configuration.md",
        "packaging/windows/Readme.txt",
    ):
        assert LEGACY_NAME not in (root / path).read_text(encoding="utf-8").lower()
    for action in ("Start", "Backup"):
        assert (root / "packaging/windows" / f"{action}-StudyRoute.cmd").is_file()


def test_historical_ids_do_not_depend_on_product_name():
    assert _id("p", "objective", "物理") == "789c185d64c85ce7b3fd9f717538d234"
    assert tool_execution_route("abc", 3) == (
        "toolplan-9183296fbaeb10cf87646a496bda044e05fdf79abdecadd41f865d5d2e91f629"
    )


def test_default_directory_and_previous_installation(tmp_path, monkeypatch):
    monkeypatch.delenv("STUDYROUTE_DATA_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    windows = sys.platform == "win32"
    default = tmp_path / ("StudyRoute" if windows else "study-route")
    previous = tmp_path / (LEGACY_NAME.capitalize() if windows else LEGACY_NAME)
    assert default_data_dir() == default
    previous.mkdir()
    (previous / LEGACY_DATABASE).touch()
    with pytest.raises(ValueError, match="原数据目录"):
        create_app()
    assert not default.exists()
    monkeypatch.setenv("STUDYROUTE_DATA_DIR", str(previous))
    assert default_data_dir() == previous
    with pytest.raises(ValueError, match="旧数据库"):
        create_app()
    assert not (previous / DATABASE).exists()


def test_retired_demo_setting_cannot_open_writable_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv(LEGACY_ENV_PREFIX + "SHARED_DEMO", "1")
    with pytest.raises(ValueError, match="STUDYROUTE_"):
        create_app(tmp_path)
    assert not list(tmp_path.iterdir())


def test_migration_reopens_the_same_objective_and_original(tmp_path):
    with api(tmp_path) as client:
        base = "/api/projects/" + project(client)
        content = pdf()
        data = (
            client.post(base + "/materials", files={"file": ("a.pdf", content, "application/pdf")})
            .raise_for_status()
            .json()
        )
        url = base + "/materials/{id}/versions/{version}/pdf".format(**data)
        before = client.get(base).raise_for_status().json()
    current = tmp_path / DATABASE
    old = tmp_path / LEGACY_DATABASE
    current.rename(old)
    original = old.read_bytes()
    migrate_database(tmp_path)
    assert current.read_bytes() == original and not old.exists()
    with api(tmp_path) as client:
        assert client.get(base).raise_for_status().json() == before
        assert client.get(url).raise_for_status().content == content


@pytest.mark.parametrize(
    "blocker", [DATABASE, DATABASE + "-shm", LEGACY_DATABASE + "-wal", LEGACY_DATABASE + "-journal"]
)
def test_migration_refuses_ambiguous_or_busy_files(tmp_path, blocker):
    old = tmp_path / LEGACY_DATABASE
    old.write_bytes(b"old")
    other = tmp_path / blocker
    other.write_bytes(b"keep")
    with pytest.raises(BackupError, match="拒绝覆盖|日志"):
        migrate_database(tmp_path)
    assert other.read_bytes() == b"keep" and old.read_bytes() == b"old"


def test_migration_rejects_other_databases(tmp_path):
    old = tmp_path / LEGACY_DATABASE
    with closing(sqlite3.connect(old)) as db:
        db.execute("CREATE TABLE unrelated(value)")
    with pytest.raises(BackupError, match="无法识别"):
        migrate_database(tmp_path)
    assert old.exists() and not (tmp_path / DATABASE).exists()


def test_restore_accepts_only_one_database_member(tmp_path):
    fixture = Path(__file__).parent / "fixtures/turn_runtime_0357510.zip"
    source = tmp_path / "source"
    restore_backup(fixture, source)
    assert (source / DATABASE).is_file() and not (source / LEGACY_DATABASE).exists()
    archive = tmp_path / "new.zip"
    assert command("export", source, archive).returncode == 0
    with ZipFile(archive, "a") as opened:
        assert DATABASE in opened.namelist() and LEGACY_DATABASE not in opened.namelist()
        opened.writestr(LEGACY_DATABASE, opened.read(DATABASE))
    with pytest.raises(BackupError):
        restore_backup(archive, tmp_path / "target")
    assert not (tmp_path / "target").exists()
