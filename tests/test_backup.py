import hashlib
import json
import sqlite3
import subprocess
import sys
from zipfile import ZipFile


def command(operation, folder, archive):
    flag = "--output" if operation == "export" else "--input"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "study_route.backup",
            operation,
            "--data-dir",
            str(folder),
            flag,
            str(archive),
        ],
        capture_output=True,
        text=True,
    )


def database(folder):
    folder.mkdir()
    conn = sqlite3.connect(folder / "study-route.sqlite3")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE material_versions(material_id TEXT, version TEXT, pages INTEGER)")
    conn.execute("CREATE TABLE notes(body TEXT)")
    conn.execute("INSERT INTO notes VALUES ('学生首次解释')")
    content = b"%PDF-1.4 synthetic material"
    version = hashlib.sha256(content).hexdigest()
    material_id = "1" * 32
    relative = f"materials/{material_id}/{version}/original.pdf"
    doc = folder / relative
    doc.parent.mkdir(parents=True)
    doc.write_bytes(content)
    conn.execute("INSERT INTO material_versions VALUES (?, ?, 1)", (material_id, version))
    conn.commit()
    return conn, relative


def test_backup_restores_committed_wal_and_referenced_material_to_empty_folder(tmp_path):
    source = tmp_path / "study"
    conn, relative = database(source)
    archive = tmp_path / "copy.zip"
    try:
        assert (source / "study-route.sqlite3-wal").stat().st_size > 0
        (source / ".env").write_text("private environment")
        material_id = "1" * 32
        newer_bytes = b"%PDF-1.4 updated material"
        newer_hash = hashlib.sha256(newer_bytes).hexdigest()
        newer = source / "materials" / material_id / newer_hash / "original.pdf"
        newer.parent.mkdir(parents=True)
        newer.write_bytes(newer_bytes)
        conn.execute("INSERT INTO material_versions VALUES (?, ?, 1)", (material_id, newer_hash))
        conn.commit()
        orphan = source / "materials" / material_id / ("f" * 64) / "original.pdf"
        orphan.parent.mkdir(parents=True)
        orphan.write_bytes(b"unfinished import")
        exported = command("export", source, archive)
        assert exported.returncode == 0, exported.stderr
    finally:
        conn.close()
    target = tmp_path / "restored"
    target.mkdir()
    restored = command("restore", target, archive)
    assert restored.returncode == 0, restored.stderr
    with sqlite3.connect(target / "study-route.sqlite3") as reopened:
        assert reopened.execute("SELECT body FROM notes").fetchall() == [("学生首次解释",)]
    assert (target / relative).read_bytes() == (source / relative).read_bytes()
    assert (target / newer.relative_to(source)).read_bytes() == newer_bytes
    assert not (target / orphan.relative_to(source)).exists()
    assert not (target / ".env").exists()


def test_restore_preserves_existing_data_and_export_preserves_existing_archive(tmp_path):
    source = tmp_path / "study"
    conn, _ = database(source)
    conn.close()
    archive = tmp_path / "copy.zip"
    assert command("export", source, archive).returncode == 0
    archive_bytes = archive.read_bytes()
    assert command("export", source, archive).returncode == 2
    assert archive.read_bytes() == archive_bytes
    protected = tmp_path / "protected"
    protected.mkdir()
    (protected / "my-note").write_text("keep")
    assert command("restore", protected, archive).returncode == 2
    assert [p.name for p in protected.iterdir()] == ["my-note"]


def test_broken_archive_does_not_leave_partial_restore(tmp_path):
    source = tmp_path / "study"
    conn, relative = database(source)
    conn.close()
    good = tmp_path / "good.zip"
    assert command("export", source, good).returncode == 0
    bad = tmp_path / "bad.zip"
    with ZipFile(good) as before, ZipFile(bad, "w") as after:
        for name in before.namelist():
            after.writestr(name, b"corrupted" if name == relative else before.read(name))
    empty = tmp_path / "empty"
    empty.mkdir()
    assert command("restore", empty, bad).returncode == 2
    assert list(empty.iterdir()) == []


def test_restore_rejects_unexpected_member_and_missing_db(tmp_path):
    archive = tmp_path / "bad.zip"
    with ZipFile(archive, "w") as out:
        out.writestr("manifest.json", json.dumps({"format": 1, "files": {}}))
        out.writestr("unrelated.txt", "foreign")
    target = tmp_path / "new"
    assert command("restore", target, archive).returncode == 2
    assert not target.exists()


def test_export_missing_version_or_changed_original_publishes_nothing(tmp_path):
    source = tmp_path / "study"
    conn, relative = database(source)
    conn.close()
    doc = source / relative
    archive = tmp_path / "copy.zip"
    doc.write_bytes(b"changed")
    assert command("export", source, archive).returncode == 2
    assert not archive.exists()
    doc.unlink()
    assert command("export", source, archive).returncode == 2
    assert not archive.exists()


def test_mixed_originals_and_historical_versions_survive_backup(tmp_path):
    from contextlib import closing

    from study_route.materials import library

    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    samples = [
        ("讲义.MARKDOWN", "原稿 紫晶"),
        ("讲义.MARKDOWN", "修订 水晶"),
        ("定义.txt", "定义 黑曜石"),
    ]
    versions = []
    with closing(sqlite3.connect(source / "study-route.sqlite3")) as conn, conn:
        conn.row_factory = sqlite3.Row
        library.init_db(conn)
        for filename, body in samples:
            raw = body.encode()
            edition = library.ingest(conn, source, "p", filename, raw)
            versions.append((edition, raw))
    archive = tmp_path / "混合材料.zip"
    exported = command("export", source, archive)
    assert exported.returncode == 0, exported.stderr
    restored = command("restore", target, archive)
    assert restored.returncode == 0, restored.stderr
    with closing(sqlite3.connect(target / "study-route.sqlite3")) as conn:
        conn.row_factory = sqlite3.Row
        for edition, raw in versions:
            path = library.resolve_original(conn, target, "p", edition["id"], edition["version"])
            assert path.suffix == "." + edition["format"]
            assert path.read_bytes() == raw
            assert (
                library.unit_contents(conn, "p", edition["id"], edition["version"], 1)[0]["text"]
                in raw.decode()
            )
