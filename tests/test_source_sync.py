import base64
import hashlib
from contextlib import closing

import httpx
import pytest
from test_app import api

from study_route.db import connect
from study_route.materials import library


@pytest.mark.parametrize("kind", ["folder", "github", "web"])
def test_sync_publishes_complete_snapshot_and_retires_deleted_hits(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDERS", "1")
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDER_ROOTS", str(tmp_path))
    from study_route.materials import sync

    root = tmp_path / "study"
    with api(root) as c:
        pid = c.post("/api/projects", json={"title": "Synthetic", "goal": "index"}).json()["id"]
    folder = tmp_path / "source"
    folder.mkdir()
    content = {"one.txt": b"retainedword oldword", "two.txt": b"removedword"}
    failing = False

    def reply(req):
        url = req.url.path
        if "trees/" in url:
            return httpx.Response(
                200,
                json={
                    "truncated": failing,
                    "tree": [
                        {"path": k, "type": "blob", "mode": "100644", "sha": blob(v)}
                        for k, v in content.items()
                    ],
                },
            )
        if "blobs/" in url:
            raw = next(v for v in content.values() if url.endswith(blob(v)))
            return httpx.Response(
                200, json={"encoding": "base64", "content": base64.b64encode(raw).decode()}
            )
        if url == "/sitemap.xml":
            return httpx.Response(
                200,
                text="<urlset>"
                + "".join("<url><loc>https://study.example/" + k + "</loc></url>" for k in content)
                + "</urlset>",
            )
        if failing:
            return httpx.Response(503)
        return httpx.Response(200, text="<article>" + content[url[1:]].decode() + "</article>")

    def blob(raw):
        return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()

    def publish(scheduled=False):
        if kind == "folder":
            for path in folder.iterdir():
                path.unlink()
            for name, raw in content.items():
                (folder / name).write_bytes(raw)
            if failing:
                (folder / "broken.pdf").write_bytes(b"invalid")
        with httpx.Client(transport=httpx.MockTransport(reply)) as client:
            if scheduled:
                assert sync.poll(root, client) == [sid]
                assert sync.poll(root, client) == []
            else:
                sync.refresh(root, sid, client=client)

    with closing(connect(root)) as db, db:
        sid = sync.register(
            db,
            pid,
            kind,
            {
                "folder": str(folder),
                "github": "demo/notes@main",
                "web": "https://study.example/sitemap.xml",
            }[kind],
            3600,
        )
    publish(scheduled=True)
    with closing(connect(root)) as db:
        ids = [x["id"] for x in library.list_materials(db, pid)]
        assert len(ids) == 2
        [old] = library.search(db, pid, ids, "removedword")
    content = {"one.txt": b"retainedword newword", "three.txt": b"addedword"}
    if kind == "web":
        from hashlib import sha256

        origin = (
            "/api/projects/"
            + pid
            + "/materials/"
            + old["material_id"]
            + "/versions/"
            + old["version"]
        )
        with api(root) as c:
            meta = c.get(origin + "/provenance").raise_for_status().json()
            body = b"<article>removedword</article>"
            digest = sha256(body).hexdigest()
            assert meta["resource"].endswith("/two.txt") and digest in meta["captures"]
            capture = c.get(origin + "/captures/" + digest).raise_for_status()
            assert (
                capture.content == body and "attachment" in capture.headers["content-disposition"]
            )
    failing = True
    with pytest.raises((ValueError, httpx.HTTPError)):
        publish()
    with closing(connect(root)) as db:
        assert library.search(db, pid, ids, "removedword")
        assert not library.search(db, pid, ids, "newword")
    failing = False
    publish()
    with closing(connect(root)) as db, db:
        assert library.search(db, pid, ids, "retainedword") and not library.search(
            db, pid, ids, "removedword"
        )
        sync.rebuild(db, pid)
        current = [x["id"] for x in library.list_materials(db, pid)]
        assert len(current) == 2
        assert library.search(db, pid, current, "retainedword") and library.search(
            db, pid, current, "newword"
        )
        assert library.search(db, pid, current, "addedword")
        assert not library.search(db, pid, ids, "removedword") and not library.search(
            db, pid, ids, "oldword"
        )
        assert library.resolve_original(
            db, root, pid, old["material_id"], old["version"]
        ).read_bytes()
