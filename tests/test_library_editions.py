import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest
from test_image_materials import photo
from test_materials import pdf_bytes

from study_route.app import create_app
from study_route.db import connect
from study_route.materials import editions as e
from study_route.materials import library
from study_route.source_library import catalog


def test_path_controls_identity_and_failed_swap_preserves_original(tmp_path, monkeypatch):
    create_app(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        x, y = catalog.create(db, "x"), catalog.create(db, "y")
        path = "第一册/练习.pdf"
        raw = pdf_bytes("Origin chapter")
        first = e.put(db, tmp_path, x, path, raw)
        assert e.put(db, tmp_path, x, path, raw).status == "skipped"
        ids = {
            e.put(db, tmp_path, lid, p, raw).material_id
            for lid, p in [(x, path), (x, "第一册/别名.pdf"), (x, "二/练习.pdf"), (y, path)]
        }
        assert len(ids) == 4
        db.commit()
        for bad in ("../x.pdf", "/x.pdf", "C:\\x.pdf", "a/../file.pdf", "a//b.pdf"):
            with pytest.raises(ValueError):
                e.put(db, tmp_path, x, bad, raw)

        def fail(*args):
            raise OSError("forced")

        for stage in ["prepare_material", "_store_original"]:
            with monkeypatch.context() as m:
                m.setattr(library, stage, fail)
                with pytest.raises(OSError):
                    e.put(db, tmp_path, x, path, pdf_bytes("New"))
        db.execute(
            "CREATE TRIGGER fault BEFORE INSERT ON material_passages BEGIN SELECT RAISE(ABORT,'index'); END"
        )
        with pytest.raises(sqlite3.IntegrityError):
            e.put(db, tmp_path, x, path, pdf_bytes("New"))
        db.execute("DROP TRIGGER fault")
        assert (
            db.execute("SELECT version FROM materials WHERE id=?", (first.material_id,)).fetchone()[
                0
            ]
            == first.version
        )
        assert db.execute("SELECT count(*) FROM material_fts").fetchone()[0] == 4
        assert (
            tmp_path / "materials" / first.material_id / first.version / "original.pdf"
        ).read_bytes() == raw
        newer = e.put(db, tmp_path, x, path, pdf_bytes("Replaced"))
        assert newer.material_id == first.material_id and newer.version != first.version


def test_concurrent_publication(tmp_path, monkeypatch):
    create_app(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        lid = catalog.create(db, "shared")
        e.put(db, tmp_path, lid, "note.txt", b"original")
    barrier = Barrier(2)
    prepare = library.prepare_material

    def wait(*args):
        result = prepare(*args)
        barrier.wait(timeout=5)
        return result

    monkeypatch.setattr(library, "prepare_material", wait)

    def replace(raw):
        try:
            with closing(connect(tmp_path)) as db, db:
                return e.put(db, tmp_path, lid, "note.txt", raw).status
        except library.SourceChanged:
            return "conflict"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(replace, [b"alpha", b"beta"])) == ["conflict", "replaced"]


def test_scan_only_requires_renderable_pages(tmp_path):
    create_app(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        lid = catalog.create(db, "x")
        e.put(db, tmp_path, lid, "scan.png", photo("PNG"))
        assert not e.list_files(db, lid)[0]["full_text_available"]
        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        with Image.open(BytesIO(photo())) as im:
            im.save(buf, format="PDF", save_all=True, append_images=[im])
        e.put(db, tmp_path, lid, "scan.pdf", buf.getvalue())
        assert next(f for f in e.list_files(db, lid) if f["name"] == "scan.pdf")["pages"] == 2
        e.put(db, tmp_path, lid, "text.pdf", pdf_bytes("This must remain searchable"))
        roots = set((tmp_path / "materials").glob("*/*/original.*"))
        with pytest.raises(ValueError):
            e.put(db, tmp_path, lid, "text.pdf", buf.getvalue())
        assert set((tmp_path / "materials").glob("*/*/original.*")) == roots
