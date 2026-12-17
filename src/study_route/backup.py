"""备份数据库的一致快照及其中引用的材料版本，恢复到新的数据目录。"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from .db import DATABASE
from .legacy_names import LEGACY_DATABASE
from .materials.formats import material_format

MANIFEST = "manifest.json"


class BackupError(ValueError):
    """可直接显示的文件或版本错误。"""


def _material_paths(database: Path) -> dict[str, str]:
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise BackupError("数据库校验失败")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(material_versions)")}
        # Archives created before multiformat support contain only original.pdf.
        fmt_column = "format" if "format" in columns else "'pdf'"
        versions = conn.execute(
            f"SELECT material_id, version, {fmt_column} FROM material_versions"
        ).fetchall()
    paths = {}
    for material_id, version, fmt in versions:
        if not (
            isinstance(material_id, str)
            and re.fullmatch("[a-f0-9]{32}", material_id)
            and isinstance(version, str)
            and re.fullmatch("[a-f0-9]{64}", version)
            and isinstance(fmt, str)
            and re.fullmatch("[a-z0-9]{1,12}", fmt)
            and material_format(f"original.{fmt}") == fmt
        ):
            raise BackupError("数据库中有无效的材料版本")
        paths[f"materials/{material_id}/{version}/original.{fmt}"] = version
    return paths


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def migrate_database(data_dir: Path) -> None:
    """Rename a stopped installation in place, without rewriting the database or originals."""
    root = data_dir.resolve(strict=True)
    old, new = root / LEGACY_DATABASE, root / DATABASE
    if not old.is_file() or old.is_symlink() or old.stat().st_nlink != 1:
        raise BackupError("请选择含单个旧数据库的原数据目录")
    if os.path.lexists(new):
        raise BackupError("目标数据库已存在，拒绝覆盖或合并")
    # Never detach SQLite from a live writer or from uncheckpointed commits.
    for db in (old, new):
        if any(os.path.lexists(str(db) + suffix) for suffix in ("-wal", "-shm", "-journal")):
            raise BackupError("发现 SQLite 日志文件，请用原版本正常关闭服务后再试，勿删除日志")
    with closing(sqlite3.connect(old.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not {"projects", "material_versions"} <= tables:
            raise BackupError("无法识别原工作区数据库")
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise BackupError("数据库校验失败")
    if os.name == "nt":
        old.rename(new)  # Windows refuses to replace an existing file.
    else:
        os.link(old, new)
        old.unlink()


def export_backup(data_dir: Path, output: Path) -> None:
    root = data_dir.resolve(strict=True)
    if output.exists() or output.is_symlink() or output.resolve().is_relative_to(root):
        raise BackupError("请为备份指定数据目录外的新文件")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        scratch = Path(tmp).resolve()
        snapshot = scratch / DATABASE
        source_uri = (root / DATABASE).as_uri() + "?mode=ro"
        with (
            closing(sqlite3.connect(source_uri, uri=True)) as source,
            closing(sqlite3.connect(snapshot)) as target,
        ):
            source.backup(target)
            target.execute("PRAGMA journal_mode=DELETE")
        # 原件按摘要寻址。只归档数据库快照实际引用的版本。
        paths = _material_paths(snapshot)
        prepared = scratch / "backup.zip"
        with ZipFile(prepared, "w", compression=ZIP_DEFLATED, compresslevel=3) as archive:
            archive.writestr(
                MANIFEST, json.dumps({"format": 1, "database_sha256": _digest(snapshot)})
            )
            archive.write(snapshot, DATABASE)
            for name, version in paths.items():
                document = root / name
                if document.resolve(strict=True) != document or _digest(document) != version:
                    raise BackupError("材料原件已变化，无法生成完整备份")
                archive.write(document, name)
        # 两个平台都在目标不存在时才发布。Windows 的 rename 也支持可移动磁盘。
        if os.name == "nt":
            prepared.rename(output)
        else:
            os.link(prepared, output)


def _restore_files(archive: ZipFile, stage: Path) -> None:
    names = archive.namelist()
    databases = set(names) & {DATABASE, LEGACY_DATABASE}
    if len(names) != len(set(names)) or len(databases) != 1 or MANIFEST not in names:
        raise BackupError("备份缺少文件或包含重复记录")
    if archive.getinfo(MANIFEST).file_size > 512:
        raise BackupError("无效的备份格式")
    manifest = json.loads(archive.read(MANIFEST))
    if not isinstance(manifest, dict) or manifest.get("format") != 1:
        raise BackupError("不支持的备份格式")
    database = stage / DATABASE
    member = databases.pop()
    with archive.open(member) as source, database.open("xb") as target:
        shutil.copyfileobj(source, target)
    if _digest(database) != manifest.get("database_sha256"):
        raise BackupError("数据库摘要校验失败")
    paths = _material_paths(database)
    if set(names) != {MANIFEST, member, *paths}:
        raise BackupError("材料清单与数据库中的版本不一致")
    # 目标路径取自已验证的数据库标识，压缩包成员名仅作为查找键。
    for name, version in paths.items():
        target_path = stage / name
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(name) as source, target_path.open("xb") as target:
            shutil.copyfileobj(source, target)
        if _digest(target_path) != version:
            raise BackupError("材料原件摘要校验失败")


def restore_backup(archive_path: Path, data_dir: Path) -> None:
    if data_dir.is_symlink() or (
        data_dir.exists() and (not data_dir.is_dir() or any(data_dir.iterdir()))
    ):
        raise BackupError("恢复目标必须是新目录或空目录")
    target = data_dir.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp) / "restored"
        stage.mkdir()
        with ZipFile(archive_path) as archive:
            _restore_files(archive, stage)
        was_empty = target.exists()
        if was_empty:
            target.rmdir()  # 如有并发新增内容，rmdir 会失败并保留原目录。
        try:
            stage.rename(target)
        except OSError:
            if was_empty and not target.exists():
                target.mkdir()
            raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    export = commands.add_parser("export")
    export.add_argument("--data-dir", type=Path, required=True)
    export.add_argument("--output", type=Path, required=True)
    restore = commands.add_parser("restore")
    restore.add_argument("--data-dir", type=Path, required=True)
    restore.add_argument("--input", type=Path, required=True)
    migrate = commands.add_parser("migrate", help="停服并备份后，将原目录中的数据库改为新文件名")
    migrate.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.operation == "migrate":
            migrate_database(args.data_dir)
            print("数据库已改名。请将 STUDYROUTE_DATA_DIR 指向此目录后启动。")
        elif args.operation == "export":
            export_backup(args.data_dir, args.output)
        else:
            restore_backup(args.input, args.data_dir)
    except BackupError as error:
        print(error, file=sys.stderr)
        return 2
    except (OSError, ValueError, sqlite3.Error, BadZipFile, RuntimeError):
        print("无法完成备份操作，请检查文件完整性、目标目录和可用空间。", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
