from contextlib import closing

from test_app import api
from test_quiz_workflow import TEXT, setup_quiz

from study_route.db import connect
from study_route.materials import library, sync


def test_rebuilding_and_reactivating_cached_edition_restores_fts(tmp_path):
    with api(tmp_path) as c:
        u, q = setup_quiz(c)
        c.post(u + "/materials", files={"file": ("index.txt", b"changed")}).raise_for_status()
        pid = u.split("/")[-1]
        with closing(connect(tmp_path)) as db, db:
            sync.rebuild(db, pid)
        c.post(u + "/materials", files={"file": ("index.txt", TEXT.encode())}).raise_for_status()
        with closing(connect(tmp_path)) as db:
            assert library.search(db, pid, q["material_ids"], "label")


def test_due_poll_and_archive_preserve_history(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDERS", "1")
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDER_ROOTS", str(tmp_path))
    root = tmp_path / "app"
    folder = tmp_path / "source"
    folder.mkdir()
    (folder / "a.txt").write_text("recallword")
    with api(root) as c:
        u, _ = setup_quiz(c)
    pid = u.split("/")[-1]
    with closing(connect(root)) as db, db:
        sid = sync.register(db, pid, "folder", str(folder), 3600)
    import httpx

    with httpx.Client(transport=httpx.MockTransport(lambda _: None)) as client:
        assert sync.poll(root, client) == [sid]
        assert sync.poll(root, client) == []
        with closing(connect(root)) as db, db:
            ids = [x["id"] for x in library.list_materials(db, pid)]
            [old] = library.search(db, pid, ids, "recallword")
            sync.archive(db, sid)
            assert not library.search(db, pid, ids, "recallword")
            assert library.resolve_original(
                db, root, pid, old["material_id"], old["version"]
            ).exists()
        assert sync.poll(root, client) == []
        with closing(connect(root)) as db, db:
            assert sync.register(db, pid, "folder", str(folder), 3600) == sid
        assert sync.poll(root, client) == [sid]
        with closing(connect(root)) as db:
            assert library.search(db, pid, ids, "recallword")
