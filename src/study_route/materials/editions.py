"""Publish a complete document under one library-relative path."""

import hashlib
import re
from contextlib import suppress
from dataclasses import dataclass
from pathlib import PureWindowsPath

from . import images, library, ocr
from .formats import material_format


@dataclass(frozen=True)
class WriteResult:
    material_id: str
    version: str
    status: str


def normalize_path(raw: str) -> tuple[str, str]:
    pieces = raw.replace("\\", "/").split("/")
    if PureWindowsPath(raw).drive or any(
        part in ("", ".", "..") or "\x00" in part or part.strip() != part for part in pieces
    ):
        raise ValueError("需要有效的相对路径")
    return "/".join(pieces[:-1]), pieces[-1]


def list_files(db, lid):
    return [
        dict(r)
        for r in db.execute(
            """SELECT m.id,m.name,m.relative_directory,m.version,v.format,v.pages,
        EXISTS(SELECT 1 FROM material_passages p WHERE p.material_id=m.id AND p.version=m.version
        AND p.evidence_use='eligible') AS full_text_available
        FROM materials m JOIN material_versions v ON v.material_id=m.id AND v.version=m.version
        WHERE m.library_id=? ORDER BY m.relative_directory,m.name,m.id""",
            (lid,),
        )
    ]


def _searchable(db, mid, version):
    return db.execute(
        """SELECT count(*),count(f.rowid) FROM material_passages p LEFT JOIN material_fts f ON f.rowid=p.passage_rowid
    WHERE p.material_id=? AND p.version=? AND p.evidence_use='eligible'""",
        (mid, version),
    ).fetchone()


def recover_candidates(db, root):
    """At startup, under the writer lock, remove only marked, unpublished originals."""
    managed = root / "materials"
    if managed.is_symlink():
        return
    for marker in managed.glob("*/*/.library-candidate"):
        directory = marker.parent
        mid, ver = directory.parent.name, directory.name
        if (
            directory.is_symlink()
            or directory.parent.is_symlink()
            or marker.is_symlink()
            or not re.fullmatch("[a-f0-9]{32}", mid)
            or not re.fullmatch("[a-f0-9]{64}", ver)
        ):
            continue
        with suppress(OSError, UnicodeError):
            fmt = marker.read_text(encoding="ascii")
            if fmt not in library.FORMATS:
                continue
            if not db.execute(
                "SELECT 1 FROM material_versions WHERE material_id=? AND version=?", (mid, ver)
            ).fetchone():
                library._original_path(root, mid, ver, fmt).unlink(missing_ok=True)
            marker.unlink()


def put(db, root, lid, path, raw):
    directory, name = normalize_path(path)
    fmt = material_format(name)

    def current():
        return tuple(
            db.execute(
                "SELECT id,version FROM materials WHERE library_id=? AND relative_directory=? AND name=?",
                (lid, directory, name),
            ).fetchone()
            or ()
        )

    previous = current()
    digest = hashlib.sha256(raw).hexdigest()
    if previous and previous[1] == digest:
        original = library._original_path(root, *previous, fmt)
        if original.is_file() and hashlib.sha256(original.read_bytes()).hexdigest() == digest:
            return WriteResult(*previous, "skipped")

    def lock(conn, ver):
        if (
            current() != previous
            or not conn.execute("SELECT 1 FROM source_libraries WHERE id=?", (lid,)).fetchone()
        ):
            raise library.SourceChanged("文件已变化，请刷新资料库")

    pending = None

    def validate(conn, mid, ver, original):
        nonlocal pending
        if hashlib.sha256(original.read_bytes()).hexdigest() != ver:
            raise ValueError("原件校验失败")
        pages = conn.execute(
            "SELECT pages FROM material_versions WHERE material_id=? AND version=?", (mid, ver)
        ).fetchone()[0]
        count, indexed = _searchable(conn, mid, ver)
        if not pages or count != indexed:
            raise ValueError("索引不完整")
        if not count:
            if previous and _searchable(conn, *previous)[0]:
                raise ValueError("新版缺少可检索文字，已保留旧版")
            if fmt == "pdf":
                for page in range(1, pages + 1):
                    ocr._render_png(original, page, None)
            elif library.FORMATS[fmt].preview == "image":
                images.preview_png(original)
            else:
                raise ValueError("缺少可检索内容")

        # The rename precedes SQLite commit. Keep a durable hint across outer rollbacks.
        if not library._original_path(root, mid, ver, fmt).exists():
            pending = original.parent / ".library-candidate"
            pending.write_text(fmt, encoding="ascii")

    doc = library.ingest(
        db,
        root,
        None,
        name,
        raw,
        library_id=lid,
        directory=directory,
        before_publish=lock,
        validate_candidate=validate,
    )
    if pending and not db.in_transaction:
        with suppress(OSError):
            pending.unlink(missing_ok=True)
    return WriteResult(doc["id"], doc["version"], "replaced" if previous else "created")


def forget(db, mid):
    """Remove all versions in dependency order, including the independent FTS rows."""
    for table, key in (("material_fts", "rowid"), ("material_passage_locations", "passage_rowid")):
        db.execute(
            f"DELETE FROM {table} WHERE {key} IN (SELECT passage_rowid FROM material_passages WHERE material_id=?)",
            (mid,),
        )
    for table in (
        "source_members",
        "source_captures",
        "material_passages",
        "material_layouts",
        "material_versions",
    ):
        db.execute(f"DELETE FROM {table} WHERE material_id=?", (mid,))
    db.execute("DELETE FROM materials WHERE id=? AND library_id IS NOT NULL", (mid,))
