"""Publish approved edits to immutable objects, then switch the manifest under the caller's lock."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from difflib import unified_diff
from pathlib import Path
from uuid import uuid4

from study_route.runtime import effects, task_commands
from study_route.runtime.contracts import Conflict
from study_route.runtime.file_requests import (
    DefinitionInsertion,
    FieldReplacement,
    field_request,
    literal_edit,
)
from study_route.runtime.gateway import Failure
from study_route.tools.draft import InvalidDraft

from . import paths, store


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS workspace_file_intents(
        effect_id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        turn_id TEXT,file_id TEXT NOT NULL,version INTEGER NOT NULL,path TEXT NOT NULL,
        operation TEXT NOT NULL,previous TEXT,previous_stamp TEXT,stamp TEXT,digest TEXT NOT NULL,
        approval TEXT NOT NULL,sources TEXT NOT NULL,state TEXT NOT NULL)""")
    if "previous_stamp" not in {
        r[1] for r in db.execute("PRAGMA table_info(workspace_file_intents)")
    }:
        db.execute("ALTER TABLE workspace_file_intents ADD COLUMN previous_stamp TEXT")
    db.execute("""CREATE INDEX IF NOT EXISTS pending_file_operations
        ON workspace_file_intents(state,turn_id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS workspace_file_commits(
        effect_id TEXT PRIMARY KEY REFERENCES workspace_file_intents(effect_id) ON DELETE CASCADE,
        revision INTEGER NOT NULL, prior_origins TEXT NOT NULL, published_stamp TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS workspace_file_retired(
        effect_id TEXT PRIMARY KEY,project_id TEXT NOT NULL,object_name TEXT NOT NULL,
        stamp TEXT NOT NULL,digest TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS workspace_file_removals(
        effect_id TEXT PRIMARY KEY,project_id TEXT NOT NULL,file_id TEXT NOT NULL,
        version INTEGER NOT NULL,approval TEXT NOT NULL)""")


@dataclass(frozen=True)
class FileIntent:
    effect_id: str
    project_id: str
    turn_id: str | None
    file_id: str
    version: int
    path: str
    operation: str
    previous: str | None
    previous_stamp: str | None
    stamp: str | None
    digest: str
    approval: str
    sources: str
    state: str = "prepared"


@dataclass(frozen=True)
class FileReceipt:
    file_id: str
    version: int
    path: str
    operation: str
    effect_id: str
    status: str
    sources: list[dict]


def _receipt(intent, status):
    return FileReceipt(
        intent.file_id,
        intent.version,
        intent.path,
        intent.operation,
        intent.effect_id,
        status,
        json.loads(intent.sources),
    )


def _target(db, pid, path):
    return db.execute(
        "SELECT * FROM workspace_files WHERE project_id=? AND path=?", (pid, paths.relative(path))
    ).fetchone()


def _preview_diff(before: str, after: str) -> str:
    if len(before) + len(after) <= 24000:
        return "\n".join(
            unified_diff(before.split("\n"), after.split("\n"), "原内容", "新内容", lineterm="")
        )
    # Keep the large-file preview bounded. Remove only common ends, so that
    # even disjoint changes fall inside the indicated range.
    if before == after:
        return "两版内容相同。"
    limit = min(len(before), len(after))
    start = 0
    while start < limit and before[start] == after[start]:
        start += 1
    suffix = 0
    while suffix < limit - start and before[-1 - suffix] == after[-1 - suffix]:
        suffix += 1

    def excerpt(text: str) -> str:
        left = max(0, start - 100)
        right = min(len(text), len(text) - suffix + 100)
        if right - left <= 4000:
            return text[left:right]
        skip = right - left - 4000
        return (
            text[left : left + 2000]
            + f"\n…中间省略 {skip} 个字符，可能还有其他改动…\n"
            + text[right - 2000 : right]
        )

    hint = "保存前请核对完整正文。" if after else ""
    return (
        f"首处变化在第 {start + 1} 个字符。以下为节选。{hint}\n"
        f"原内容\n{excerpt(before)}\n新内容\n{excerpt(after)}"
    )


def _version(row):
    return f"{row['file_id']}:{row['version']}" if row else None


def _current(db, scope, path):
    store.require_access(db, scope)
    row = _target(db, scope.pid, path)
    try:
        return row, store.Validation(scope).text(db, row) if row else ""
    except FileNotFoundError:
        # An inaccessible collision must not reveal the existing name or its version.
        raise Failure("scope_changed") from None


def version(db, scope, area, target):
    if area != "file":
        raise Conflict("目标无效")
    pending = db.execute(
        """SELECT previous,state FROM workspace_file_intents
        WHERE turn_id=? AND path=? AND state IN ('prepared','reconciliation_required')""",
        (scope.tid, target),
    ).fetchone()
    if pending and (
        pending["state"] != "prepared"
        or pending["previous"] != _version(_target(db, scope.pid, target))
    ):
        raise Failure("external_result_unknown")
    return _version(_current(db, scope, target)[0])


def unchanged(db, scope, expected_version: str, target_hash: str) -> bool:
    """Check a declined change against the original object without retaining its path."""
    fid, _, _ = expected_version.partition(":")
    row = db.execute(
        "SELECT * FROM workspace_files WHERE project_id=? AND file_id=?", (scope.pid, fid)
    ).fetchone()
    return bool(
        row
        and _version(row) == expected_version
        and hashlib.sha256(row["path"].encode()).hexdigest() == target_hash
        and version(db, scope, "file", row["path"]) == expected_version
    )


def _alternative(db, scope, path):
    stem, ext = path.rsplit(".", 1)
    for i in range(2, 102):
        name = f"{stem}-{i}.{ext}"
        if len(name) > 240:
            return None
        if _current(db, scope, name)[0] is None:
            return name
    return None


def _sources(db, scope, proposals, task, operation):
    from study_route.activities import chat_evidence
    from study_route.agent import learning

    checked = chat_evidence.verify_refs(db, scope, proposals)
    goal = task["goal"] if task else ""
    generated = operation != "delete" and not literal_edit(goal) and not field_request(goal)
    named_titles = set()
    if generated and checked.selected_materials and (names := learning.named_inputs(goal)):
        # A title cannot select a library, grant a read or stand in for an ID.
        # Within the checked editions, one verified source per exact title
        # suffices even if several directories contain a file with that name.
        for (title,) in db.execute(
            """SELECT DISTINCT m.name FROM materials m JOIN json_each(?) j ON j.value=m.id
               WHERE m.name IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted(checked.selected_materials)), json.dumps(sorted(names))),
        ):
            named_titles.add(title)
    required = generated and checked.material_required
    if (required or named_titles) and not checked.sources:
        raise InvalidDraft([dict(claim=1, reason="missing_source")])
    if named_titles - {ref["name"] for ref in checked.sources}:
        raise InvalidDraft([dict(claim=1, reason="wrong_source")])
    indices = frozenset(
        ref["citation_index"] for ref in checked.sources if ref["name"] in named_titles
    )
    return (
        sorted(
            checked.sources + checked.external_sources + checked.file_sources,
            key=lambda r: r["citation_index"],
        ),
        checked,
        required,
        indices,
    )


def _footer(sources):
    lines = ["", "", "参考出处 · 保存于 " + datetime.now(UTC).date().isoformat() + " UTC"]
    for ref in sources:
        if "passage_id" in ref:
            label = f"《{ref['name']}》 第 {ref['page']} 页 · 版本 {ref['version']}"
        elif "file_id" in ref:
            label = f"{ref['path']} · 版本 {ref['version']} · 字符 {ref['offset']}"
        else:
            grade = "已读正文" if ref["kind"] == "page" else "仅摘要"
            label = f"{ref['title']} · {grade} · {ref['url']}"
        lines.append(f"[{ref['citation_index'] + 1}] {label}\n    {ref['quote']}")
    return "\n".join(lines) + "\n"


def _sole_file(db, pid, fid):
    return not db.execute(
        "SELECT 1 FROM workspace_files WHERE project_id=? AND file_id<>? LIMIT 1", (pid, fid)
    ).fetchone()


def _exact_self_edit(db, scope, prior, body, sources, edit):
    """Keep evidence for an exact edit without adding a footer to the source itself."""
    if not prior or any(
        (ref.get("file_id"), ref.get("version")) != (prior["file_id"], prior["version"])
        for ref in sources
    ):
        return False
    if not isinstance(edit, FieldReplacement):
        return False
    if edit.path is None:
        if not _sole_file(db, scope.pid, prior["file_id"]):
            return False
    elif edit.path != prior["path"]:
        return False
    return edit.matches(body, prior["digest"]) is True


def draft(db, scope, arguments):
    """Compute complete bytes, including an existing prefix, before asking for a decision."""
    from study_route.activities import chat_context, chat_support, chat_web
    from study_route.agent import learning

    path, op = arguments["path"], arguments["operation"]
    prior, before = _current(db, scope, path)
    body = arguments["content"]
    proposals = arguments["citations"]
    task = task_commands.current(db, scope.tid)
    edit = literal_edit(task["goal"]) if task else None
    insertion = isinstance(edit, DefinitionInsertion)
    if insertion:
        if op != "overwrite" or not prior or not _sole_file(db, scope.pid, prior["file_id"]):
            raise InvalidDraft([dict(claim=1, reason="ambiguous_source")])
        if not proposals:
            # The user can refer back to an adopted quote. It must also pass
            # the normal current-window and commit-time checks in _sources.
            ctx = chat_context.load(db, scope.pid, scope.tid)
            proposals = [
                q
                for q in ctx.get("previous_quotes", ())
                if edit.candidate(body, prior["digest"], q["quote"]) is not None
            ]
    sources, checked, require_material, named = _sources(db, scope, proposals, task, op)
    levels = checked.levels()
    claims = body
    if insertion:
        verified = (
            edit.candidate(body, prior["digest"], sources[0]["quote"])
            if levels == {0: "material"}
            else None
        )
        if not verified:
            raise InvalidDraft(
                [dict(claim=1, reason="wrong_source" if sources else "missing_source")]
            )
        # The digest already proves every other character came from the old file.
        body, claims = verified
    if chat_web.contains_model_link(body):
        raise Failure("model_output_invalid")
    goal = task["goal"] if task else ""
    comparison = effects.saved_comparison(goal)
    # Only real, verified material references can make a draft a material note.
    # A create collision is an overwrite even before the approval UI labels it.
    synthesis = (
        bool(task)
        and not checked.restricted
        and set(levels.values()) == {"material"}
        and (op == "append" or (op == "create" and not prior))
        and not (edit or field_request(goal) or comparison)
        and learning.allows_note_synthesis(goal)
    )
    review = chat_support.review_file_claims(
        claims,
        levels,
        [ref["quote"] for ref in sources],
        require_material=require_material,
        named_materials=named,
        comparison=comparison,
        allow_synthesis=synthesis,
        material_pages={
            ref["citation_index"]: ref["page"] for ref in sources if "passage_id" in ref
        },
    )
    if review.issues:
        raise InvalidDraft(review.issues)
    if task and op in ("create", "overwrite") and not edit and not field_request(task["goal"]):
        minimum = learning.section_minimum(task["goal"], path)
        if minimum and (actual := chat_support.section_count(body)) < minimum:
            raise InvalidDraft([dict(claim=actual + 1, reason="incomplete_outline")])
    if sources:
        if Path(path).suffix.lower() not in {".md", ".txt"}:
            raise Failure("model_output_invalid")
        # Keep the original evidence for approval and commit-time validation.
        if not insertion and (
            op != "overwrite" or not _exact_self_edit(db, scope, prior, body, sources, edit)
        ):
            if review.has_synthesis:
                body += (
                    "\n\n核对范围：已核对引用的原文。其余整理和分析未逐句核实，可能包含模型推断。"
                )
            body += _footer(sources)
    if op == "append":
        body = before + body
    try:
        paths.decode(body.encode())
    except ValueError:
        raise Failure("model_output_invalid") from None
    collision = prior is not None and op in {"create", "overwrite"}
    return effects.Change(
        area="file",
        operation=op,
        target=path,
        content=body,
        expected_version=_version(prior),
        diff=_preview_diff(before, body) if prior else None,
        save_as=_alternative(db, scope, path) if collision else None,
        evidence=json.dumps([proposals, sources], ensure_ascii=False),
    )


def _verify(db, scope, change):
    store.require_access(db, scope)
    proposals, saved = json.loads(change.evidence)
    task = task_commands.current(db, scope.tid)
    if change.goal_revision is not None and (
        not task or task["goal_revision"] != change.goal_revision
    ):
        raise Failure("scope_changed")
    try:
        sources, _, _, _ = _sources(db, scope, proposals, task, change.operation)
    except InvalidDraft:
        # A stored decision can never open a fresh correction opportunity.
        raise Failure("scope_changed") from None
    if saved != sources:
        raise Failure("scope_changed")
    return sources


def _reserve(db, pid, tid, change, sources):
    prior = _target(db, pid, change.target)
    if _version(prior) != change.expected_version:
        raise Conflict("文件已改变，请重新确认")
    removing = change.operation == "delete"
    if bool(prior) == (change.operation == "create"):
        raise Conflict("目标文件已改变")
    fid = prior["file_id"] if prior else change.effect_id
    number = prior["version"] + int(not removing) if prior else 1
    stamp = previous_stamp = None
    with paths.directory(db, pid, create=prior is None) as folder:
        if prior:
            previous_stamp = paths.identity(
                folder, paths.object_name(fid, prior["version"]), prior["digest"]
            )
        if not removing:
            stamp = paths.stage(folder, change.effect_id, change.content.encode())
    intent = FileIntent(
        change.effect_id,
        pid,
        tid,
        fid,
        number,
        change.target,
        change.operation,
        change.expected_version,
        previous_stamp,
        stamp,
        change.digest,
        change.approval_digest(),
        json.dumps(sources, ensure_ascii=False),
    )
    db.execute(
        """INSERT INTO workspace_file_intents(
        effect_id,project_id,turn_id,file_id,version,path,operation,
        previous,previous_stamp,stamp,digest,approval,sources,state) VALUES(
        :effect_id,:project_id,:turn_id,:file_id,:version,:path,:operation,
        :previous,:previous_stamp,:stamp,:digest,:approval,:sources,:state)""",
        asdict(intent),
    )
    return intent


def prepare(db, scope, change):
    sources = _verify(db, scope, change)
    try:
        return _reserve(db, scope.pid, scope.tid, change, sources)
    except OSError:
        raise Failure("scope_changed") from None


def _find(db, effect_id):
    row = db.execute(
        "SELECT * FROM workspace_file_intents WHERE effect_id=?", (effect_id,)
    ).fetchone()
    if not row:
        raise Conflict("操作不存在")
    return FileIntent(**row)


def _inspect(db, intent, *, publish=False):
    prior = _target(db, intent.project_id, intent.path)
    if intent.state != "prepared" or _version(prior) != intent.previous:
        raise Conflict("目标已变化")
    with paths.directory(db, intent.project_id) as folder:
        if prior:
            old = paths.object_name(prior["file_id"], prior["version"])
            if paths.identity(folder, old, prior["digest"]) != intent.previous_stamp:
                raise Conflict("原文件已变化")
        raw = None
        if intent.operation != "delete":
            raw = paths.staged_object(
                folder,
                intent.effect_id,
                intent.stamp,
                paths.object_name(intent.file_id, intent.version),
                intent.digest,
                publish=publish,
            )
        if prior and publish:
            # Never adopt a replacement during recovery or while linking the new version.
            if paths.identity(folder, old, prior["digest"]) != intent.previous_stamp:
                raise Conflict("原文件已变化")
            db.execute(
                "INSERT INTO workspace_file_retired VALUES(?,?,?,?,?)",
                (intent.effect_id, intent.project_id, old, intent.previous_stamp, prior["digest"]),
            )
        return raw


def publish_file(db, intent, *, origins=None):
    """Never replay bytes from a draft. Either prove the original object or stop."""
    if _find(db, intent.effect_id) != intent:
        raise Conflict("操作已改变")
    raw = _inspect(db, intent, publish=True)
    if intent.operation == "delete":
        db.execute(
            "DELETE FROM workspace_files WHERE project_id=? AND file_id=? AND version=?",
            (intent.project_id, intent.file_id, intent.version),
        )
    else:
        store.register(
            db, intent.project_id, intent.file_id, intent.version, intent.path, raw, origins=origins
        )
    # The applied row for a removal is a durable tombstone. No worker replays old deletes.
    db.execute(
        "UPDATE workspace_file_intents SET state='applied' WHERE effect_id=?", (intent.effect_id,)
    )
    return _receipt(intent, "applied")


def apply(db, scope, change):
    sources = _verify(db, scope, change)
    intent = _find(db, change.effect_id)
    if change.expected_version:
        fid, old = change.expected_version.split(":")
        number = int(old) + int(change.operation != "delete")
    else:
        fid, number = change.effect_id, 1
    if (
        intent.project_id != scope.pid
        or intent.turn_id != scope.tid
        or intent.approval != change.approval_digest()
        or intent.file_id != fid
        or intent.version != number
        or intent.path != change.target
        or intent.operation != change.operation
        or intent.previous != change.expected_version
        or intent.digest != change.digest
        or json.loads(intent.sources) != sources
    ):
        raise Failure("external_result_unknown")
    try:
        prior = _target(db, scope.pid, change.target)
        receipt = publish_file(db, intent, origins={scope.tid: change.refs})
        # Under commit_once's lock. A rolled back manifest or missing checkpoint
        # must never turn a staged object into evidence of a completed change.
        stamp = None
        if intent.operation != "delete":
            with paths.directory(db, scope.pid) as folder:
                stamp = paths.identity(folder, paths.object_name(fid, number), intent.digest)
        db.execute(
            "INSERT INTO workspace_file_commits VALUES(?,?,?,?)",
            (intent.effect_id, scope.files["revision"], prior["origins"] if prior else "{}", stamp),
        )
    except (OSError, Conflict):
        raise Failure("external_result_unknown") from None
    return asdict(receipt)


def require_known(db, tid):
    """A missing input after an interrupted publication can require reconciliation."""
    if db.execute(
        """SELECT 1 FROM workspace_file_intents
           WHERE state='reconciliation_required' AND turn_id=?""",
        (tid,),
    ).fetchone():
        raise Failure("external_result_unknown")


def committed(db, tid):
    """Match both sides of a write. Management operations have no turn or checkpoint."""
    for owner, receipt in effects.applied(db, tid, tool="write_file"):
        row = db.execute(
            """SELECT i.*,p.revision,p.prior_origins,p.published_stamp
               FROM workspace_file_intents i JOIN workspace_file_commits p USING(effect_id)
               WHERE i.turn_id=? AND i.effect_id=? AND i.state='applied'""",
            (owner, receipt["effect_id"]),
        ).fetchone()
        if row and (row["file_id"], row["version"], row["path"], row["operation"]) == (
            receipt["file_id"],
            receipt["version"],
            receipt["target"],
            receipt["operation"],
        ):
            yield row


def check_published(db, proof):
    """Verify the exact final object without extending the frozen model read grant."""
    current = _target(db, proof["project_id"], proof["path"])
    if proof["operation"] == "delete":
        if current and current["file_id"] == proof["file_id"]:
            raise Failure("scope_changed")
        return
    if not current or any(current[k] != proof[k] for k in ("file_id", "version", "digest")):
        raise Failure("scope_changed")
    try:
        with paths.directory(db, proof["project_id"]) as folder:
            name = paths.object_name(proof["file_id"], proof["version"])
            if paths.identity(folder, name, proof["digest"]) != proof["published_stamp"]:
                raise Failure("scope_changed")
    except OSError:
        raise Failure("scope_changed") from None


def previous_digest(db, proof, *, sole_target: bool) -> str | None:
    """Identify the exact predecessor of a verified overwrite without reopening it."""
    pid, fid = proof["project_id"], proof["file_id"]
    version = proof["version"] - 1
    if proof["operation"] != "overwrite" or proof["previous"] != f"{fid}:{version}":
        return None
    if sole_target and not _sole_file(db, pid, fid):
        return None
    rows = db.execute(
        """SELECT digest FROM workspace_file_intents
           WHERE project_id=? AND file_id=? AND path=? AND version=?
           AND state='applied' AND operation<>'delete'""",
        (pid, fid, proof["path"], version),
    ).fetchmany(2)
    return rows[0][0] if len(rows) == 1 else None


def _cleanup(db, effect_id=None):
    for row in db.execute(
        """SELECT * FROM workspace_file_retired
        WHERE (? IS NULL OR effect_id=?)""",
        (effect_id, effect_id),
    ).fetchall():
        try:
            with paths.directory(db, row["project_id"]) as folder:
                paths.retire(folder, row["object_name"], row["stamp"], row["digest"])
        except OSError:
            continue
        db.execute("DELETE FROM workspace_file_retired WHERE effect_id=?", (row["effect_id"],))


def after_commit(open_db, effect_id):
    try:
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _cleanup(db, effect_id)
    except sqlite3.Error:
        # A durable cleanup row survives this failure. Recovery retries it.
        pass


def _discard_stopped(db, tid=None):
    """An aborted write has no right to change a manifest, even if its old target vanished."""
    rows = db.execute(
        """SELECT i.* FROM workspace_file_intents i JOIN runtime_turns t
           ON i.turn_id=t.id AND i.project_id=t.project_id
           JOIN runtime_effects e ON e.effect_id=i.effect_id AND e.turn_id=t.id
           JOIN runtime_calls c ON c.turn_id=e.turn_id AND c.step=e.step
           WHERE i.state='prepared' AND (? IS NULL OR t.id=?) AND c.state!='completed'
           AND (c.state='canceled' OR t.phase='canceled'
                OR (t.phase='failed' AND t.reason IN ('scope_changed','egress_denied')))""",
        (tid, tid),
    ).fetchall()
    for row in rows:
        intent = FileIntent(**row)
        state = "discarded"
        if intent.operation != "delete":
            visible = db.execute(
                "SELECT 1 FROM workspace_files WHERE project_id=? AND file_id=? AND version=?",
                (intent.project_id, intent.file_id, intent.version),
            ).fetchone()
            try:
                with paths.directory(db, intent.project_id) as folder:
                    paths.staged_object(
                        folder,
                        intent.effect_id,
                        intent.stamp,
                        None if visible else paths.object_name(intent.file_id, intent.version),
                        intent.digest,
                        discard=True,
                    )
            except OSError:
                state = "reconciliation_required"
        db.execute(
            "UPDATE workspace_file_intents SET state=? WHERE effect_id=?", (state, intent.effect_id)
        )


def after_stop(open_db, tid):
    try:
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _discard_stopped(db, tid)
    except sqlite3.Error:
        # The stop is durable even if cleanup must wait until startup.
        pass


def _reclaim_untracked(db):
    def registered(effect_id):
        return db.execute(
            "SELECT 1 FROM workspace_file_intents WHERE effect_id=?", (effect_id,)
        ).fetchone()

    # Preparation and this sweep both hold BEGIN IMMEDIATE. No live writer can
    # have private bytes on disk while its intent is still invisible to us.
    for (pid,) in db.execute("SELECT id FROM projects"):
        try:
            with paths.directory(db, pid) as folder:
                paths.reclaim_untracked(folder, registered)
        except OSError:
            continue


def reconcile(db, root: Path):
    """Inspect pending object proofs, never authorize a private write outside its live worker."""
    if Path(db.execute("PRAGMA database_list").fetchone()[2]).parent != root.resolve():
        raise Conflict("工作区存储位置不匹配")
    _reclaim_untracked(db)
    _cleanup(db)
    _discard_stopped(db)
    results = []
    for row in db.execute("SELECT * FROM workspace_file_intents WHERE state='prepared'").fetchall():
        intent = FileIntent(**row)
        try:
            if intent.turn_id is None:
                results.append(finish_upload(db, intent))
            else:
                _inspect(db, intent)
        except (OSError, Conflict):
            db.execute(
                "UPDATE workspace_file_intents SET state='reconciliation_required' WHERE effect_id=?",
                (intent.effect_id,),
            )
            results.append(_receipt(intent, "reconciliation_required"))
    return results


def _upload_change(path, raw, effect_id):
    return effects.Change(
        area="file",
        operation="create",
        target=path,
        content=paths.decode(raw),
        effect_id=effect_id,
        digest=hashlib.sha256(raw).hexdigest(),
    )


def prepare_upload(db, pid, path, raw):
    cfg = store.access(db, pid)
    if not cfg.available:
        raise Conflict(cfg.notice)
    change = _upload_change(path, raw, uuid4().hex)
    if (
        _target(db, pid, path)
        or db.execute(
            """SELECT 1 FROM workspace_file_intents WHERE project_id=?
        AND path=? AND state='prepared' AND turn_id IS NULL""",
            (pid, path),
        ).fetchone()
    ):
        raise Conflict("同名文件已存在，请换名上传")
    try:
        return _reserve(db, pid, None, change, [])
    except OSError:
        raise Conflict("文件无法安全保存，请检查工作区存储") from None


def finish_upload(db, intent):
    """Management can only resume an exact, user-submitted creation."""
    if (
        intent.turn_id is not None
        or intent.operation != "create"
        or intent.previous is not None
        or intent.file_id != intent.effect_id
        or intent.version != 1
        or intent.sources != "[]"
    ):
        raise Conflict("上传内容需要核对")
    try:
        raw = _inspect(db, intent)
        change = _upload_change(intent.path, raw, intent.effect_id)
        if change.approval_digest() != intent.approval:
            raise Conflict("上传目标已改变")
        return publish_file(db, intent)
    except OSError:
        raise Conflict("上传结果需要核对") from None


def _deletion(db, pid, fid, number, effect_id):
    path, _ = store.download(db, pid, fid, number)
    return effects.Change(
        area="file",
        operation="delete",
        target=path,
        expected_version=f"{fid}:{number}",
        effect_id=effect_id,
        digest=hashlib.sha256(b"").hexdigest(),
    )


def deletion_preview(db, pid, fid, number):
    existing = db.execute(
        "SELECT version FROM workspace_files WHERE project_id=? AND file_id=?", (pid, fid)
    ).fetchone()
    if not existing:
        raise FileNotFoundError
    if existing[0] != number:
        raise Conflict("版本已变更")
    change = _deletion(db, pid, fid, number, uuid4().hex)
    db.execute(
        "INSERT INTO workspace_file_removals VALUES(?,?,?,?,?)",
        (change.effect_id, pid, fid, number, change.approval_digest()),
    )
    return effects.preview_change(change)


def delete(db, pid, fid, number, approval):
    row = db.execute(
        """SELECT approval FROM workspace_file_removals WHERE
        effect_id=? AND project_id=? AND file_id=? AND version=?""",
        (approval, pid, fid, number),
    ).fetchone()
    if not row:
        raise Conflict("请重新确认删除")
    if db.execute(
        "SELECT 1 FROM workspace_file_intents WHERE effect_id=? AND state='applied'", (approval,)
    ).fetchone():
        return _receipt(_find(db, approval), "applied")
    try:
        change = _deletion(db, pid, fid, number, approval)
    except FileNotFoundError:
        raise Conflict("该版本已不存在，请刷新后重试") from None
    if change.approval_digest() != row[0]:
        raise Conflict("目标已改变")
    return publish_file(db, _reserve(db, pid, None, change, []))
