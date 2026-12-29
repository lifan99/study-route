"""Library identity and explicit workspace references. The caller owns the transaction."""

from uuid import uuid4

from study_route.turns import store


def bootstrap(db):
    # Session recency is mutable on every message. A separate counter changes
    # only when the actual selection changes, including change-and-restore.
    db.execute("""CREATE TABLE IF NOT EXISTS library_choice_revisions(
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        session_id TEXT NOT NULL, revision INTEGER NOT NULL,
        PRIMARY KEY(project_id,session_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS library_model_routes(
        project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE, route TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS library_folders(
        id TEXT PRIMARY KEY,library_id TEXT NOT NULL REFERENCES source_libraries(id) ON DELETE CASCADE,
        path TEXT NOT NULL, UNIQUE(library_id,path))""")
    db.execute("""CREATE TABLE IF NOT EXISTS library_revocations(
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,session_id TEXT NOT NULL,
        library_id TEXT NOT NULL REFERENCES source_libraries(id) ON DELETE CASCADE,
        generation INTEGER NOT NULL, PRIMARY KEY(project_id,session_id,library_id))""")
    db.execute("CREATE TABLE IF NOT EXISTS library_cleanup(material_id TEXT PRIMARY KEY)")
    db.execute("""CREATE TABLE IF NOT EXISTS home_workspace(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),project_id TEXT NOT NULL REFERENCES projects(id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS project_library_refs(
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        library_id TEXT NOT NULL REFERENCES source_libraries(id) ON DELETE CASCADE,
        PRIMARY KEY(project_id, library_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS library_defaults(
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        library_id TEXT NOT NULL REFERENCES source_libraries(id) ON DELETE CASCADE,
        PRIMARY KEY(project_id, library_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS session_libraries(
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        session_id TEXT NOT NULL,mode TEXT NOT NULL CHECK(mode IN ('inherit','selected','none')),
        library_ids TEXT NOT NULL, position INTEGER NOT NULL, PRIMARY KEY(project_id,session_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS hidden_chats(
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        session_id TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('archived','deleted')),
        PRIMARY KEY(project_id,session_id))""")
    row = db.execute("SELECT project_id FROM home_workspace").fetchone()
    if row:
        return row[0]
    pid = store.create_project(db, "默认工作区", "自由学习")["id"]
    db.execute("INSERT INTO home_workspace VALUES(1,?)", (pid,))
    return pid


def home(db):
    return db.execute("SELECT project_id FROM home_workspace").fetchone()[0]


def create(db, name):
    name = name.strip()
    if not name or len(name) > 120:
        raise ValueError("请填写资料库名称")
    if db.execute("SELECT 1 FROM source_libraries WHERE name=?", (name,)).fetchone():
        raise ValueError("已有同名资料库")
    lid = uuid4().hex
    db.execute("INSERT INTO source_libraries(id,name) VALUES(?,?)", (lid, name))
    return lid


def all_ids(db):
    return {r[0] for r in db.execute("SELECT id FROM source_libraries")}


def allowed(db, pid):
    store.get_project(db, pid)
    if pid == home(db):
        return all_ids(db)
    return {
        r[0]
        for r in db.execute(
            "SELECT library_id FROM project_library_refs WHERE project_id=?", (pid,)
        )
    }


def assign(db, pid, ids):
    from .selection import revoke

    requested = set(ids)
    if not requested <= all_ids(db) or (pid == home(db) and requested != all_ids(db)):
        raise ValueError("工作区可用范围无效")
    before = allowed(db, pid)
    for lid in before - requested:
        revoke(db, pid, lid)
        db.execute(
            "DELETE FROM project_library_refs WHERE project_id=? AND library_id=?", (pid, lid)
        )
    db.executemany(
        "INSERT INTO project_library_refs VALUES(?,?)", ((pid, k) for k in requested - before)
    )
