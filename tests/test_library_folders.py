import sys
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from study_route.app import create_app
from study_route.db import connect
from study_route.materials import sync
from study_route.source_library import catalog


def test_manual_sync_is_upsert_only_and_demo_cannot_read_host(tmp_path, monkeypatch):
    root = tmp_path / "instance"
    source = tmp_path / "books"
    folder = source / "章一"
    folder.mkdir(parents=True)
    doc = folder / "a.txt"
    doc.write_text("hello")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    (source / "link.txt").symlink_to(outside)
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDERS", "1")
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDER_ROOTS", str(source))
    with TestClient(create_app(root), base_url="http://127.0.0.1") as client:
        lid = client.post("/api/source-libraries", json={"name": "biography"}).json()["id"]
        base = f"/api/source-libraries/{lid}"
        assert client.get("/api/status").json()["local_folders_enabled"]
        url = base + "/folders"
        assert client.post(url, json={"path": str(tmp_path)}).status_code == 403
        binding = client.post(url, json={"path": str(source)}).raise_for_status().json()["id"]
        synchronize = f"{url}/{binding}/sync"
        assert client.post(synchronize).raise_for_status().json()[0]["status"] == "created"
        doc.write_text("second")
        assert client.post(synchronize).json()[0]["status"] == "replaced"
        (source / "章二").mkdir()
        doc.rename(source / "章二" / "a.txt")
        client.post(synchronize).raise_for_status()
        (source / "章二" / "a.txt").unlink()
        client.post(synchronize).raise_for_status()
        files = client.get(base + "/files").json()
        assert {row["relative_directory"] for row in files} == {"章一", "章二"}
        with closing(connect(root)) as db, db:
            pid = catalog.home(db)
            sid = sync.register(db, pid, "folder", str(source), 60)
        monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDERS", "0")
        opened = []
        original = Path.open

        def record(path, *args, **kwargs):
            if path.is_relative_to(source):
                opened.append(path)
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", record)
        assert not client.get("/api/status").json()["local_folders_enabled"]
        assert client.post(url, json={"path": str(source)}).status_code == 403
        assert client.post(synchronize).status_code == 403
        with httpx.Client(trust_env=False) as provider:
            with pytest.raises(PermissionError):
                sync.refresh(root, sid, client=provider)
            assert sid not in sync.poll(root, provider)
        monkeypatch.setattr(
            sys, "argv", ["sync", "--data-dir", str(root), "add", pid, "folder", str(source)]
        )
        with pytest.raises(PermissionError):
            sync.main()
        assert opened == []
        assert (
            client.post(
                base + "/files",
                files=[("files", ("n.txt", b"note")), ("paths", (None, "folder/n.txt"))],
            ).status_code
            == 200
        )
        assert outside.read_text() == "secret"
