"""Workspace manifests and scoped text reads. Management never grants model access."""

import hashlib
import json
from dataclasses import dataclass

from study_route.runtime.contracts import Conflict, Denied
from study_route.runtime.gateway import Failure
from study_route.turns.store import get_project

from . import paths

PAGE_SIZE = 8


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS workspace_file_access(
        project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
        enabled INTEGER NOT NULL,revision INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS workspace_files(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        file_id TEXT NOT NULL UNIQUE,version INTEGER NOT NULL CHECK(version>0),
        path TEXT NOT NULL, digest TEXT NOT NULL, origins TEXT NOT NULL,
        UNIQUE(project_id,path))""")


@dataclass(frozen=True)
class FileAccess:
    enabled: bool
    revision: int
    available: bool
    notice: str


def access(db, pid):
    get_project(db, pid)
    row = db.execute(
        "SELECT enabled,revision FROM workspace_file_access WHERE project_id=?", (pid,)
    ).fetchone()
    return FileAccess(
        bool(row[0]) if row else True,
        row[1] if row else 0,
        paths.AVAILABLE,
        "" if paths.AVAILABLE else "此系统不支持安全访问工作区文件",
    )


def set_access(db, pid, enabled, revision):
    previous = access(db, pid)
    if previous.revision != revision:
        raise Conflict("文件权限已变更，请刷新后再次操作")
    if enabled and not previous.available:
        raise Denied(previous.notice)
    if previous.enabled != enabled:
        db.execute(
            """INSERT INTO workspace_file_access VALUES(?,?,1)
            ON CONFLICT(project_id) DO UPDATE SET enabled=excluded.enabled,revision=revision+1""",
            (pid, enabled),
        )
    return access(db, pid)


def grant(db, pid):
    current = access(db, pid)
    if current.enabled and current.available:
        bound = db.execute(
            "SELECT coalesce(max(seq),0) FROM workspace_files WHERE project_id=?", (pid,)
        ).fetchone()[0]
        return {"revision": current.revision, "through": bound}


def require_access(db, scope):
    current = access(db, scope.pid)
    if not (
        current.available
        and current.enabled
        and scope.private
        and not scope.demo
        and scope.files
        and scope.files["revision"] == current.revision
    ):
        raise Failure("scope_changed")


def _read(db, row):
    try:
        with paths.directory(db, row["project_id"]) as folder:
            raw = paths.read_object(folder, paths.object_name(row["file_id"], row["version"]))
        if hashlib.sha256(raw).hexdigest() != row["digest"]:
            raise FileNotFoundError
        return paths.decode(raw)
    except (OSError, ValueError):
        raise FileNotFoundError from None


def register(db, pid, file_id, version, path, raw, *, origins=None):
    """Register a verified immutable version inside the caller's publication transaction."""
    get_project(db, pid)
    paths.relative(path)
    paths.decode(raw)
    record = {
        "project_id": pid,
        "file_id": file_id,
        "version": version,
        "digest": hashlib.sha256(raw).hexdigest(),
    }
    _read(db, record)
    prior = db.execute("SELECT * FROM workspace_files WHERE file_id=?", (file_id,)).fetchone()
    if prior and (
        pid != prior["project_id"] or path != prior["path"] or version != prior["version"] + 1
    ):
        raise Conflict("文件已改变")
    # Freeze only the inputs used up through publication. Later actions in the same turn
    # must never become a dependency of this version, particularly a subsequent reread.
    sources = {}
    if prior:
        sources = json.loads(prior["origins"])
        db.execute("DELETE FROM workspace_files WHERE seq=?", (prior["seq"],))
    for tid, refs in (origins or {}).items():
        sources[tid] = [ref for ref in refs if not ref.startswith(f"file:{file_id}:")]
    db.execute(
        """INSERT INTO workspace_files(project_id,file_id,version,path,digest,origins)
            VALUES(:project_id,:file_id,:version,:path,:digest,:origins)""",
        record | {"path": path, "origins": json.dumps(sources)},
    )


def _current(db, pid, file_id, version):
    paths.object_name(file_id, version)
    row = db.execute(
        "SELECT * FROM workspace_files WHERE project_id=? AND file_id=? AND version=?",
        (pid, file_id, version),
    ).fetchone()
    if not row:
        raise FileNotFoundError
    return row


def download(db, pid, file_id, version):
    row = _current(db, pid, file_id, version)
    return row["path"], _read(db, row)


def _visible_text(db, scope, row, trail):
    if row["seq"] > scope.files["through"] or row["file_id"] in trail or len(trail) >= 32:
        raise FileNotFoundError
    try:
        for tid, refs in json.loads(row["origins"]).items():
            scope.check_origin(db, tid, refs, trail | {row["file_id"]})
    except Failure:
        raise FileNotFoundError from None
    return _read(db, row)


@dataclass(frozen=True)
class FileEntry:
    file_id: str
    path: str
    version: int
    offset: int | None = None


@dataclass(frozen=True)
class FilePage:
    files: list[FileEntry]
    next_cursor: str | None


def _page(db, pid, scope, folder, query, cursor):
    paths.relative(folder, folder=True)
    if scope:
        require_access(db, scope)
    prefix = folder + "/" if folder else ""
    identity = json.dumps([pid, scope.files if scope else None, folder, query])
    files = []
    after = None
    # The cursor identifies a visible item. It never contains a count, title or path.
    for row in db.execute("SELECT * FROM workspace_files WHERE project_id=? ORDER BY path", (pid,)):
        if not row["path"].startswith(prefix):
            continue
        try:
            text = _visible_text(db, scope, row, set()) if scope else _read(db, row)
        except FileNotFoundError:
            continue
        offset = None
        if query:
            offset = text.find(query)
            if offset < 0:
                continue
        if len(files) == PAGE_SIZE:
            return FilePage(files, after)
        token = hashlib.sha256(f"{identity}:{row['seq']}".encode()).hexdigest()
        if cursor:
            if token == cursor:
                cursor = None
            continue
        files.append(FileEntry(row["file_id"], row["path"], row["version"], offset))
        after = token
    if cursor:
        raise ValueError("文件列表已改变，请重新读取")
    return FilePage(files, None)


def management_page(db, pid, folder="", cursor=None):
    get_project(db, pid)
    return _page(db, pid, None, folder, None, cursor)


def list_files(db, scope, folder="", cursor=None):
    return _page(db, scope.pid, scope, folder, None, cursor)


def search_files(db, scope, query, cursor=None):
    if not query.strip():
        raise ValueError("请提供检索词")
    return _page(db, scope.pid, scope, "", query, cursor)


@dataclass(frozen=True)
class FileSlice:
    file_id: str
    path: str
    version: int
    offset: int
    text: str
    next_offset: int | None


def read_file(db, scope, file_id, version, offset=0, limit=1600):
    require_access(db, scope)
    if offset < 0 or not 1 <= limit <= 1600:
        raise ValueError("读取范围无效")
    row = _current(db, scope.pid, file_id, version)
    body = _visible_text(db, scope, row, set())
    text = body[offset : offset + limit]
    end = offset + len(text)
    return FileSlice(file_id, row["path"], version, offset, text, end if end < len(body) else None)


def check_refs(db, scope, refs, trail=frozenset()):
    for ref in refs:
        if not ref.startswith("file:"):
            continue
        require_access(db, scope)
        try:
            _, fid, version = ref.split(":")
            row = _current(db, scope.pid, fid, int(version))
            _visible_text(db, scope, row, trail)
        except (FileNotFoundError, ValueError):
            raise Failure("scope_changed") from None


def verify_slice(db, scope, seen, citation):
    """A matching string elsewhere in the file is not an observed citation."""
    prefix = f"slice:{citation.file_id}:{citation.version}:"
    for ref in seen:
        if ref.startswith(prefix):
            offset, size = map(int, ref[len(prefix) :].split(":"))
            if offset <= citation.offset and citation.offset + len(citation.quote) <= offset + size:
                try:
                    part = read_file(
                        db,
                        scope,
                        citation.file_id,
                        citation.version,
                        citation.offset,
                        len(citation.quote),
                    )
                except FileNotFoundError:
                    raise Failure("scope_changed") from None
                if part.text == citation.quote:
                    return citation.model_dump() | {"path": part.path}
    raise Failure("model_output_invalid")
