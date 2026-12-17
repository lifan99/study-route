import sqlite3

import pytest

from study_route.app import create_app
from study_route.db import connect
from study_route.turns.store import create_project


def test_default_workspace_and_selection_survive_reopen(tmp_path):
    create_app(tmp_path)
    db = connect(tmp_path)
    assert db.execute("select count(*) from projects").fetchone()[0] == 1
    from study_route.source_library import catalog as c
    from study_route.source_library import selection as s

    home = c.bootstrap(db)
    a, b = [create_project(db, n, "study")["id"] for n in ("a", "b")]
    x, y = [c.create(db, n) for n in ("X", "Y")]
    c.assign(db, a, [x, y])
    c.assign(db, b, [x])
    s.set_defaults(db, a, [x, y])
    s.set_selection(db, a, "s", "none", [])
    s.set_selection(db, b, "s", "selected", [x])
    with pytest.raises(ValueError):
        s.set_selection(db, b, "s", "selected", [y])
    db.commit()
    db.close()
    create_app(tmp_path)
    with connect(tmp_path) as db:
        assert c.bootstrap(db) == home
        assert c.allowed(db, home) == {x, y}
        assert not s.effective(db, home, "fresh")
        assert s.effective(db, a, "fresh") == {x, y}
        assert s.effective(db, a, "s") == set()
        assert s.effective(db, b, "s") == {x}
        c.assign(db, b, [])
        c.assign(db, b, [x])
        s.set_defaults(db, b, [x])
        assert s.selection(db, b, "s")["mode"] == "none"
        assert not s.effective(db, b, "s")
        insert = (
            "insert into materials(id,name,version,project_id,library_id) values(?, 'f','v',?,?)"
        )
        db.execute(insert, ("1", None, x))
        for record in [("2", a, x), ("2", None, None), ("2", None, x)]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(insert, record)


def test_old_schema_is_untouched(tmp_path):
    with connect(tmp_path) as db:
        db.execute("create table materials(project_id text not null)")
    db.close()
    f = tmp_path / "study-route.sqlite3"
    before = f.read_bytes()
    with pytest.raises(ValueError, match="新数据目录"):
        create_app(tmp_path)
    assert f.read_bytes() == before
