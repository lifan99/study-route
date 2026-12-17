"""Workspace manifests and scoped text reads. Management never grants model access."""

import hashlib
import json
from dataclasses import dataclass

from study_route.runtime.contracts import Conflict, Denied
from study_route.runtime.gateway import Failure
from study_route.turns.store import get_project

from . import paths

PAGE_SIZE = 8
_ACCESS_REF = "file_access"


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


def scoped_file_id(db, scope, file_id):
    """Resolve a repair target within the frozen grant without opening the file."""
    require_access(db, scope)
    row = db.execute(
        """SELECT file_id FROM workspace_files
           WHERE project_id=? AND seq<=? AND file_id=?""",
        (scope.pid, scope.files["through"], file_id),
    ).fetchone()
    return row[0] if row else None


def scoped_file_ids(db, scope, paths):
    """Resolve declared paths together, without reading any file or listing siblings."""
    require_access(db, scope)
    return dict(
        db.execute(
            """SELECT path,file_id FROM workspace_files
               WHERE project_id=? AND seq<=? AND path IN (SELECT value FROM json_each(?))""",
            (scope.pid, scope.files["through"], json.dumps(tuple(paths))),
        )
    )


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


class Validation:
    """One viewer and one operation. Retain proof depths, never the file bodies."""

    def __init__(self, viewer):
        self.viewer = viewer
        self.active = set()
        self.depths = []
        self.verified = {}

    def _account(self, height):
        # A cached suffix still counts against the depth limit of this path.
        if len(self.depths) + height > 32:
            raise FileNotFoundError
        if self.depths:
            self.depths[-1] = max(self.depths[-1], height + 1)

    def verify(self, db, file_id, version, *, row=None, want_text=False):
        key = (file_id, version)
        if key in self.active or len(self.depths) >= 32:
            raise FileNotFoundError
        if key in self.verified:
            self._account(self.verified[key])
            if not want_text:
                return
            return _read(db, row)
        if row is None:
            row = _current(db, self.viewer.pid, file_id, version)
        if row["seq"] > self.viewer.files["through"]:
            raise FileNotFoundError
        self.active.add(key)
        self.depths.append(1)
        try:
            for tid, refs in json.loads(row["origins"]).items():
                self.viewer.check_origin(db, tid, refs, self)
            text = _read(db, row)
        except Failure:
            raise FileNotFoundError from None
        finally:
            self.active.remove(key)
            height = self.depths.pop()
        self._account(height)
        self.verified[key] = height
        return text if want_text else None

    def text(self, db, row, *, required=True):
        return self.verify(db, row["file_id"], row["version"], row=row, want_text=required)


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
    validation = Validation(scope) if scope else None
    prefix = folder + "/" if folder else ""
    identity = json.dumps([pid, scope.files if scope else None, folder, query])
    files = []
    after = None
    # The cursor identifies a visible item. It never contains a count, title or path.
    for row in db.execute("SELECT * FROM workspace_files WHERE project_id=? ORDER BY path", (pid,)):
        if not row["path"].startswith(prefix):
            continue
        try:
            text = validation.text(db, row, required=bool(query)) if validation else _read(db, row)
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
    body = Validation(scope).text(db, row)
    text = body[offset : offset + limit]
    end = offset + len(text)
    return FileSlice(file_id, row["path"], version, offset, text, end if end < len(body) else None)


def input_refs(db, scope, packet, trail):
    """Only the fitted text window becomes citable. A result ID grants no authority."""
    refs = set()
    for item in packet.get("tool_results", ()):
        data = item["data"]
        if item.get("tool") == "write_file" and item.get("status") == "applied":
            # A receipt shares its target name. It never grants a read of the new version.
            refs.add(_ACCESS_REF)
        elif data.get("kind") == "file_list":
            for hit in data.get("files", ()):
                refs.add(f"file:{hit['file_id']}:{hit['version']}")
        elif data.get("kind") == "file":
            fid, version = data["file_id"], data["version"]
            refs.add(f"file:{fid}:{version}")
            if data.get("text"):
                refs.add(f"slice:{fid}:{version}:{data['offset']}:{len(data['text'])}")
    if refs:
        check_refs(db, scope, refs, trail)
    return refs


def retire_refs(refs, retired):
    """A retired version cannot remain citable. Its access epoch still applies."""
    keep = {_ACCESS_REF}
    for ref in refs:
        if ref.startswith(("file:", "slice:")):
            parts = ref.split(":")
            if len(parts) >= 3 and (parts[1], parts[2]) in retired:
                continue
        keep.add(ref)
    return tuple(sorted(keep))


def history_refs(refs):
    """Carry file permissions and versions across replies without granting new citable slices."""
    return tuple(ref for ref in refs if ref == _ACCESS_REF or ref.startswith("file:"))


def check_refs(db, scope, refs, trail=None):
    validation = trail or Validation(scope)
    if validation.viewer is not scope:
        raise Failure("scope_changed")
    files = history_refs(refs)
    if files:
        require_access(db, scope)
    for ref in files:
        if ref == _ACCESS_REF:
            continue
        try:
            _, fid, version = ref.split(":")
            validation.verify(db, fid, int(version))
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
