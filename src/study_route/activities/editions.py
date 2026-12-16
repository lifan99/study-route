"""Revision-bound human edits retain the cited material and every rendered edition."""

import json

from pydantic import BaseModel, Field

from study_route.activities import jobs, media, previews
from study_route.runtime import store as runtime_store
from study_route.turns import questions, store


class Edit(BaseModel):
    chapter: int | None = Field(None, ge=0)
    node: int | None = Field(None, ge=0)
    text: str = Field(min_length=1, max_length=5000)


class Proposal(BaseModel):
    edit: Edit
    revision: int = Field(ge=1)
    token: str = Field(pattern="^[0-9a-f]{64}$")


def latest(db, rid):
    return db.execute(
        "SELECT COALESCE(MAX(revision),1) FROM artifact_editions WHERE run_id=?", (rid,)
    ).fetchone()[0]


def modified(row, edit):
    out = json.loads(row["output"])
    if row["state"] != "completed":
        raise ValueError("产物尚未完成")
    if row["activity"] == "book" and edit.node is None:
        items, index = out["chapters"], edit.chapter
    elif row["activity"] == "diagram" and edit.chapter is None and len(edit.text) <= 180:
        items, index = out["nodes"], edit.node
    else:
        raise ValueError("修改目标与产物不符")
    if index is None or index >= len(items):
        raise ValueError("修改位置超出范围")
    if row["activity"] == "book" and any(part.get("gap") for part in items):
        raise ValueError("教材尚有未完成章节，不能创建编辑版本")
    items[index]["text"] = edit.text
    return out


def preview(db, pid, rid, edit, expected_revision=None):
    modified(jobs.load(db, pid, rid), edit)
    rev = latest(db, rid)
    if expected_revision is not None and rev != expected_revision:
        raise questions.SubmissionConflict("所查看的产物版本已变化，请打开最新版再修改")
    return {
        "edit": edit.model_dump(),
        "revision": rev,
        "token": previews.sign(db, ["edit", pid, rid], rev, edit.model_dump()),
    }


def apply(db, pid, rid, proposal=None, undo_revision=None, *, publisher=None):
    row = jobs.load(db, pid, rid)
    rev = latest(db, rid)
    structured = (
        row["engine_version"] == 2
        and db.execute("SELECT 1 FROM activity_input_pins WHERE run_id=?", (rid,)).fetchone()
        is not None
    )
    if structured and publisher is None:
        raise ValueError("此产物需要同步两个读取入口")
    if proposal:
        if not previews.accept(
            db,
            ["edit", pid, rid],
            proposal.revision,
            proposal.edit.model_dump(),
            proposal.token,
            rev,
        ):
            return jobs.view(row) | {"revision": rev}
        output = modified(row, proposal.edit)
        blob = (
            media.render_diagram(output["title"], output["nodes"], output["edges"])
            if row["activity"] == "diagram"
            else None
        )
        encoded = store.encode(output)
    else:
        if (
            structured
            and not db.execute(
                "SELECT 1 FROM activity_edition_states WHERE run_id=? AND revision=? AND user_edit=1",
                (rid, rev),
            ).fetchone()
        ):
            raise questions.SubmissionConflict("此版本没有可撤销的人工修改")
        if rev != undo_revision or rev <= 1:
            raise questions.SubmissionConflict("没有此版本可撤销的修改")
        encoded, blob = db.execute(
            "SELECT output,content FROM artifact_editions WHERE run_id=? AND revision=?",
            (rid, rev - 1),
        ).fetchone()
    if rev == 1 and not structured:
        db.execute(
            "INSERT INTO artifact_editions VALUES(?,?,?,(SELECT content FROM activity_files WHERE run_id=?))",
            (rid, rev, row["output"], rid),
        )
    db.execute("INSERT INTO artifact_editions VALUES(?,?,?,?)", (rid, rev + 1, encoded, blob))
    db.execute("UPDATE activity_runs SET output=? WHERE id=?", (encoded, rid))
    if structured:
        runtime_row = runtime_store.load(db, pid, rid)
        if runtime_row["phase"] != "completed" or runtime_row["artifact_revision"] != rev:
            raise questions.SubmissionConflict("产物版本已改变")
        db.execute(
            "UPDATE runtime_turns SET artifact=?,artifact_revision=? WHERE id=?",
            (encoded, rev + 1, rid),
        )
        runtime_store.transition(
            db, publisher, runtime_row, "completed", reason=runtime_row["reason"]
        )
        if proposal:
            db.execute(
                "UPDATE activity_edition_states SET user_edit=1 WHERE run_id=? AND revision=?",
                (rid, rev + 1),
            )
    if blob is not None:
        db.execute("UPDATE activity_files SET content=? WHERE run_id=?", (blob, rid))
    return jobs.view(jobs.load(db, pid, rid)) | {"revision": rev + 1}


def read(db, pid, rid, revision=None):
    view = jobs.view(jobs.load(db, pid, rid))
    rev = latest(db, rid)
    if (
        view["activity"] == "book"
        and db.execute("SELECT 1 FROM activity_input_pins WHERE run_id=?", (rid,)).fetchone()
    ):
        view["can_undo"] = bool(
            (revision is None or revision == rev)
            and db.execute(
                "SELECT 1 FROM activity_edition_states WHERE run_id=? AND revision=? AND user_edit=1",
                (rid, rev),
            ).fetchone()
        )
    if revision is None:
        return view | {"revision": rev}
    snapshot = db.execute(
        """SELECT e.output,s.state,s.public_state FROM activity_edition_states s
        JOIN artifact_editions e USING(run_id,revision) WHERE s.run_id=? AND s.revision=?""",
        (rid, revision),
    ).fetchone()
    if snapshot:
        return view | {
            "revision": revision,
            "output": json.loads(snapshot["output"]),
            "state": snapshot["state"],
            "workflow_state": snapshot["public_state"],
        }
    if revision == rev:
        return view | {"revision": rev}
    row = db.execute(
        "SELECT output FROM artifact_editions WHERE run_id=? AND revision=?", (rid, revision)
    ).fetchone()
    if not row:
        raise KeyError("找不到该版产物")
    return view | {"revision": revision, "output": json.loads(row[0])}
