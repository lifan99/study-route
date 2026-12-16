from contextlib import closing

import pytest

from study_route.app import create_app
from study_route.db import connect
from study_route.materials import editions, sync
from study_route.source_library import catalog, management, selection
from study_route.turns.store import create_project


def test_unlink_rebuild_and_permanent_delete_are_distinct(tmp_path, monkeypatch):
    create_app(tmp_path)
    external = tmp_path / "external.txt"
    external.write_bytes(b"public file")
    with closing(connect(tmp_path)) as db, db:
        a, b = [create_project(db, title, "study")["id"] for title in ("A", "B")]
        x, y = [catalog.create(db, title) for title in ("X", "Y")]
        doc = editions.put(db, tmp_path, x, "book.txt", external.read_bytes())
        mid = doc.material_id

        def counts():
            return tuple(
                db.execute("select count(*) from " + table).fetchone()[0]
                for table in ("materials", "material_versions", "material_passages", "material_fts")
            )

        before = counts()
        for pid in (a, b):
            catalog.assign(db, pid, [x])
            selection.set_defaults(db, pid, [x])
        assert before == counts() == (1, 1, 1, 1)
        preview = management.impact(db, x, mid)
        catalog.assign(db, b, [])
        sync.rebuild(db, b)
        assert counts() == before and selection.effective(db, a, "s") == {x}
        assert not selection.effective(db, b, "s")
        with pytest.raises(management.StaleImpact):
            management.delete(db, tmp_path, x, mid, preview["revision"])
        other = editions.put(db, tmp_path, y, "book.txt", external.read_bytes())
        management.rebuild_library(db, x)
        assert counts() == (2, 2, 2, 2)
        with pytest.raises(KeyError):
            management.impact(db, y, mid)
        with monkeypatch.context() as m:

            def fail(*args):
                raise OSError("busy")

            m.setattr(management, "_purge", fail)
            assert (
                management.delete(db, tmp_path, x, mid, management.impact(db, x, mid)["revision"])
                == "cleanup_pending"
            )
            assert counts() == before and not editions.list_files(db, x)
        assert management.retry_cleanup(db, tmp_path) == 0
        assert not (tmp_path / "materials" / mid).exists()
        assert (
            tmp_path / "materials" / other.material_id
        ).exists() and external.read_bytes() == b"public file"
        selection.set_selection(db, a, "s", "selected", [x])
        assert (
            management.delete(db, tmp_path, x, None, management.impact(db, x, None)["revision"])
            == "deleted"
        )
        assert selection.selection(db, a, "s")["mode"] == "none"
        assert db.execute("pragma foreign_key_check").fetchall() == []
