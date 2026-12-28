"""Turn-local authority and provenance. Only server projections supply source IDs."""

import hashlib
import json
from contextlib import closing
from dataclasses import asdict, dataclass

from pydantic import TypeAdapter, ValidationError

from study_route.agent.model import endpoint_identity
from study_route.runtime import effects, ledger, tasks
from study_route.runtime.contracts import Conflict, Denied
from study_route.runtime.gateway import Failure
from study_route.source_library import selection
from study_route.tools import library_tools
from study_route.turns import store
from study_route.workspace_files import store as file_store
from study_route.workspace_files import writes as file_writes

from . import chat_web, memory


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS chat_initial_recipient(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), recipient TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS chat_recipients(
        project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
        recipient TEXT NOT NULL, enabled INTEGER NOT NULL, revision INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS chat_private_inputs(
        project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
        grant_id TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS chat_model_inputs(
        turn_id TEXT NOT NULL REFERENCES runtime_chat_context(turn_id),
        step TEXT NOT NULL, refs TEXT NOT NULL, PRIMARY KEY(turn_id,step))""")

    # Runtime consumes opaque revisions only. Never include file contents,
    # material versions, or the mutable session recency in this identity.
    db.execute("""CREATE VIEW IF NOT EXISTS agent_task_policy AS
        SELECT a.id AS task_id,
          json_array(r.recipient,r.enabled,r.revision) AS recipient,
          json_array(coalesce(s.mode,'inherit'),coalesce(s.library_ids,'[]'),c.revision,
            CASE WHEN coalesce(s.mode,'inherit')='inherit' THEN d.revision END) AS selection,
          json_array(f.enabled,f.revision) AS files,
          w.revision AS web, v.revision AS vision, p.grant_id AS private_inputs
        FROM agent_tasks a
        LEFT JOIN chat_recipients r ON r.project_id=a.project_id
        LEFT JOIN workspace_file_access f ON f.project_id=a.project_id
        LEFT JOIN chat_private_inputs p ON p.project_id=a.project_id
        LEFT JOIN session_libraries s ON s.project_id=a.project_id AND s.session_id=a.session_id
        LEFT JOIN library_choice_revisions c ON c.project_id=a.project_id AND c.session_id=a.session_id
        LEFT JOIN library_choice_revisions d ON d.project_id=a.project_id AND d.session_id=''
        LEFT JOIN chat_web_settings w ON w.singleton=1
        LEFT JOIN chat_vision_settings v ON v.singleton=1""")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def bind_project(db, pid, gateway):
    """A project must have its own grant before displaying or using private defaults."""
    if gateway.shared_demo or gateway.dispatch_blocker(pid, {}) or gateway.require_confirmation:
        return
    current = _digest(gateway.model.route_id)
    # A new project can inherit personal memory, even when it has no history.
    # Only the instance's original recipient gets implicit defaults.
    db.execute(
        """INSERT OR IGNORE INTO chat_recipients
        SELECT ?,?,recipient=?,0 FROM chat_initial_recipient WHERE singleton=1""",
        (pid, current, current),
    )


def observe(db, gateway):
    """An intervening route change or project withdrawal invalidates outstanding work."""
    current = _digest(gateway.model.route_id)
    # V2 already recorded the operator route, but had no explicit recipient table.
    # Do not silently take a different endpoint as the first trusted V3 recipient.
    legacy = gateway.legacy_library_route
    db.execute(
        """INSERT OR IGNORE INTO chat_recipients
        SELECT t.project_id, ?, g.route_id = ?, 0 FROM runtime_turns t
        JOIN runtime_gateway_scopes g ON t.id=g.turn_id
        WHERE t.capability='chat' AND g.dispatch_blocker IS NULL
        AND t.rowid=(SELECT max(r.rowid) FROM runtime_turns r
            JOIN runtime_gateway_scopes s ON s.turn_id=r.id
            WHERE r.project_id=t.project_id AND r.capability='chat'
            AND s.dispatch_blocker IS NULL)""",
        (current, legacy),
    )
    # A later switch back must not silently share preferences created in
    # between. An empty digest permanently retires the implicit default.
    configured = (
        gateway.model.enabled
        and not gateway.shared_demo
        and (gateway.all_model_projects or bool(gateway.allowed_projects))
    )
    db.execute(
        "UPDATE chat_initial_recipient SET recipient='' WHERE recipient<>? OR NOT ?",
        (current, configured),
    )
    if configured:
        db.execute(
            """INSERT OR IGNORE INTO chat_initial_recipient VALUES(
            1,CASE WHEN EXISTS(SELECT 1 FROM chat_recipients WHERE recipient<>?)
                THEN '' ELSE ? END)""",
            (current, current),
        )
    # Losing the operator's private-input grant retires its identity. Re-enabling
    # it may grant a new turn, never a paused turn or its transitive derivatives.
    for (pid,) in db.execute("SELECT id FROM projects").fetchall():
        if configured:
            bind_project(db, pid, gateway)
        if (
            not configured
            or pid not in gateway.private_input_projects
            or not gateway.model_project(pid)
        ):
            db.execute("DELETE FROM chat_private_inputs WHERE project_id=?", (pid,))
    for pid, recipient, enabled in db.execute(
        "SELECT project_id,recipient,enabled FROM chat_recipients"
    ).fetchall():
        if current != recipient or (enabled and gateway.dispatch_blocker(pid, {})):
            db.execute(
                """UPDATE chat_recipients SET recipient=?, enabled=0,
                revision=revision+1 WHERE project_id=?""",
                (current, pid),
            )


def discard_revoked_waits(open_db, gateway, pid=None):
    """Recheck only pending write cards on policy edits and startup.

    A temporarily unavailable writer or a target conflict does not prove
    withdrawal. Never close an applied, staged or indeterminate operation.
    """
    pending = """SELECT t.project_id,t.id,w.step FROM runtime_turns t INDEXED BY runtime_work
        JOIN runtime_waits w ON w.turn_id=t.id AND w.wait_id=t.wait_id
        JOIN runtime_effects e ON e.turn_id=t.id AND e.step=w.step
        JOIN runtime_calls c ON c.turn_id=t.id AND c.step=w.step
        WHERE t.phase='waiting_input' AND t.capability='chat' AND e.staged=0
        AND e.kind IN ('preview','confirm') AND c.state='prepared'
        AND (? IS NULL OR t.project_id=?)"""
    with closing(open_db()) as db, db:
        if not db.execute(pending, (pid, pid)).fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        for project, tid, step in db.execute(pending, (pid, pid)).fetchall():
            try:
                _, scope = gateway.checked_sources(db, project, tid, action="resume")
                effects.check_pending(db, tid, scope, dependencies(db, tid), gateway)
            except Failure as exc:
                if exc.reason in {"scope_changed", "egress_denied"}:
                    effects.discard(db, tid, step)
            except Conflict:
                continue


def status(db, pid, gateway):
    store.get_project(db, pid)
    model = gateway.model
    target = _digest(model.route_id)
    row = db.execute(
        "SELECT recipient,enabled,revision FROM chat_recipients WHERE project_id=?", (pid,)
    ).fetchone()
    allowed = not gateway.shared_demo and not gateway.dispatch_blocker(pid, {})
    endpoint = endpoint_identity(getattr(model, "base_url", ""))
    display = None
    if endpoint and allowed:
        scheme, host, port, path = endpoint
        host = f"[{host}]" if ":" in host else host
        display = f"{scheme}://{host}:{port}{path} / {model.model}"
    return {
        "enabled": bool(allowed and row and row[0] == target and row[1]),
        "recipient": display,
        "revision": _digest(f"{pid}:{target}:{row[2] if row else 0}"),
    }


def confirm(db, pid, gateway, enabled, revision):
    before = status(db, pid, gateway)
    if revision != before["revision"]:
        raise Conflict("接收方已改变，请重新核对")
    if gateway.shared_demo or (enabled and gateway.dispatch_blocker(pid, {})):
        raise Denied("本工作区未开放聊天模型")
    if before["enabled"] == enabled:
        return before
    if not enabled:
        selection.withdraw_model_policy(db, pid)
    db.execute(
        """INSERT INTO chat_recipients VALUES(?,?,?,1)
        ON CONFLICT(project_id) DO UPDATE SET recipient=excluded.recipient,enabled=excluded.enabled,
        revision=revision+1""",
        (pid, _digest(gateway.model.route_id), enabled),
    )
    return status(db, pid, gateway)


@dataclass(frozen=True)
class ToolScope:
    pid: str
    tid: str
    recipient: str
    route: str
    revision: str
    private: bool
    demo: bool
    files: dict[str, int] | None = None
    private_inputs: str | None = None
    memories: dict[str, int] | None = None

    def check_origin(self, db, tid, refs, trail):
        check_origin(db, self, tid, refs, trail)


_STORED_SCOPE = TypeAdapter(ToolScope)


def _private_grant(db, pid):
    row = db.execute(
        "SELECT grant_id FROM chat_private_inputs WHERE project_id=?", (pid,)
    ).fetchone()
    return row[0] if row else None


def freeze(db, pid, tid, gateway, *, memories=False):
    current = status(db, pid, gateway)
    recipient = _digest(gateway.model.route_id)
    private = None
    if current["enabled"] and pid in gateway.private_input_projects:
        db.execute(
            "INSERT OR IGNORE INTO chat_private_inputs VALUES(?,hex(randomblob(16)))", (pid,)
        )
        private = _private_grant(db, pid)
    return asdict(
        ToolScope(
            pid,
            tid,
            recipient,
            gateway.route_id,
            current["revision"],
            current["enabled"],
            gateway.shared_demo,
            file_store.grant(db, pid) if current["enabled"] and not gateway.shared_demo else None,
            private,
            memory.grant(db, pid)
            if memories and current["enabled"] and not gateway.shared_demo
            else None,
        )
    )


def stored_scope(db, tid) -> ToolScope:
    """Fail closed for a damaged or misplaced grant, including during local history reads."""
    row = db.execute(
        """SELECT t.project_id, g.route_id,
                  CASE WHEN json_valid(c.context)
                       THEN json_quote(json_extract(c.context, '$.tool_scope')) END
             FROM runtime_chat_context c JOIN runtime_turns t ON t.id=c.turn_id
             JOIN runtime_gateway_scopes g ON g.turn_id=t.id
            WHERE c.turn_id=?""",
        (tid,),
    ).fetchone()
    if not row or not row[2]:
        raise Failure("scope_changed")
    try:
        scope = _STORED_SCOPE.validate_json(row[2], strict=True)
    except ValidationError:
        raise Failure("scope_changed") from None
    if (scope.pid, scope.tid, scope.route) != (row[0], tid, row[1]):
        raise Failure("scope_changed")
    if scope.files is not None and not {"through", "revision"} <= scope.files.keys():
        raise Failure("scope_changed")
    return scope


def pin(db, pid: str, tid: str, recipient: str) -> ToolScope:
    frozen = stored_scope(db, tid)
    if (pid, _digest(recipient)) != (frozen.pid, frozen.recipient):
        raise Failure("scope_changed")
    return frozen


def _retired_versions(db, tid: str):
    """None means no committed file operations. Only a continuous, same-task chain retires a read."""
    proofs = list(file_writes.committed(db, tid))
    if not proofs:
        return None
    viewer = stored_scope(db, tid)
    file_store.require_access(db, viewer)
    trail = file_store.Validation(viewer)
    retired = set()
    latest = {}
    for proof in proofs:
        if proof["project_id"] != viewer.pid or proof["revision"] != viewer.files["revision"]:
            raise Failure("scope_changed")
        fid = proof["file_id"]
        if prior := latest.get(fid):
            if (
                proof["path"] != prior["path"]
                or prior["operation"] == "delete"
                or proof["previous_stamp"] != prior["published_stamp"]
            ):
                raise Failure("scope_changed")
        if proof["previous"]:
            old = proof["version"] - int(proof["operation"] != "delete")
            if proof["previous"] != f"{fid}:{old}" or (prior and prior["version"] != old):
                raise Failure("scope_changed")
            retired.add((fid, str(old)))
        for origin, refs in json.loads(proof["prior_origins"]).items():
            viewer.check_origin(db, origin, refs, trail)
        latest[fid] = proof
    for proof in latest.values():
        file_writes.check_published(db, proof)
    return retired


def active_refs(db, tid: str, refs: tuple[str, ...]) -> tuple[str, ...]:
    """The historical union stays intact. Only retire proven self-replacements."""
    retired = _retired_versions(db, tid)
    return refs if retired is None else file_store.retire_refs(refs, retired)


def dependencies(db, tid: str) -> tuple[str, ...]:
    """Collect the complete dependency set for checked(); this is not a grant."""
    from . import task_inputs

    task_inputs.require_current(db, tid, checking_union=True)
    return recorded_refs(db, tid)


def recorded_refs(db, tid):
    """Read the original window union after its task or history proof has been checked."""
    saved = memory.saved_refs(db, tid)
    collected = {
        row[0]
        for row in db.execute(
            """SELECT DISTINCT j.value FROM chat_model_inputs i,
        json_each(i.refs) j WHERE i.turn_id=? ORDER BY j.value""",
            (tid,),
        )
    }
    return active_refs(db, tid, tuple(sorted(collected | saved)))


def remember_inputs(
    db, tid: str, step: str, refs: tuple[str, ...], *, parents: tuple[str, ...] = ()
) -> None:
    if tasks.is_task_turn(db, tid):
        from . import task_inputs

        task_inputs.record(db, tid, step, refs, parents)
        if parents:
            # The sender's old grant alone cannot authorize a new receiving turn.
            task_inputs.require_current(db, tid)
        return
    db.execute(
        "INSERT INTO chat_model_inputs VALUES(?,?,?)", (tid, step, json.dumps(sorted(set(refs))))
    )


def check_origin(db, scope, tid, refs, trail):
    """Revalidate the frozen private inputs of a locally retained file version."""
    owner = stored_scope(db, tid)
    if (
        not owner.private
        or owner.pid != scope.pid
        or owner.recipient != scope.recipient
        or owner.route != scope.route
    ):
        raise Failure("scope_changed")
    ctx, _ = checked(db, owner, "history", refs, trail=trail, viewer=scope)
    required = ctx["editions"]
    if tasks.is_task_turn(db, tid):
        from . import chat_context, task_inputs

        bound = chat_context.check_task_editions(db, ctx, refs)
        if bound or task_inputs.WINDOW in refs:
            required = bound
        chat_web.check_inputs(db, tid, refs)
    # Both the original grant and the requesting session have to admit private sources.
    # Reopening a saved file does not require live web access.
    private = ctx.get("attachments") or ctx.get("external_conversation")
    if ctx["editions"] or "memory" in refs or private:
        current = db.execute(
            "SELECT context,memory FROM runtime_chat_context WHERE turn_id=?", (scope.tid,)
        ).fetchone()
        if not current or ("memory" in refs and not current["memory"]):
            raise Failure("scope_changed")
        selected = json.loads(current["context"])
        if not required.items() <= selected["editions"].items():
            raise Failure("scope_changed")
        if private and (
            scope.private_inputs != owner.private_inputs
            or (
                ctx.get("attachments")
                and (
                    not ctx.get("attachment_ids")
                    or not set(ctx["attachment_ids"]).issubset(selected.get("attachment_ids", []))
                )
            )
            or (
                ctx.get("external_conversation")
                and (
                    not ctx.get("import_id")
                    or ctx["import_id"] != selected.get("import_id")
                    or not selected.get("external_conversation")
                )
            )
        ):
            raise Failure("scope_changed")


def packet_refs(db, tid, packet):
    """Called after packet fitting. Source contents, credentials and paths stay out of the ledger."""
    from . import course_history

    # The gateway already revalidated this context under the same write lock.
    ctx = json.loads(
        db.execute("SELECT context FROM runtime_chat_context WHERE turn_id=?", (tid,)).fetchone()[0]
    )
    viewer = ToolScope(**ctx["tool_scope"])
    trail = file_store.Validation(viewer)
    refs = set()
    if packet.get("selected_materials"):
        refs.add("editions")
    if packet.get("goal"):
        refs.add("goal")
    if packet.get("question"):
        refs.add("question")
    task = tasks.is_task_turn(db, tid)
    refs.update(memory.input_refs(packet, strict=task))
    if packet.get("attachments"):
        refs.update("attachment:" + aid for aid in ctx["attachment_ids"])
    if packet.get("external_conversation"):
        refs.add("import:" + ctx["import_id"])
    if packet.get("history") or packet.get("previous_quotes"):
        course_history.suffix(ctx, packet)
    if count := len(packet.get("history", ())):
        from . import task_inputs

        records = course_history.check_frozen(db, ctx)
        previous_ids = ctx["history_ids"][-count:]
        if len(previous_ids) != count:
            raise Failure("scope_changed")
        for previous, pair in zip(previous_ids, packet["history"], strict=True):
            refs.add("history:" + previous)
            if records:
                refs.add(records[previous])
            task_inputs.require_current(db, previous)
            prior_refs = recorded_refs(db, previous)
            if task and (
                pair.get("reply") or any(c.get("question") for c in pair.get("clarifications", ()))
            ):
                refs.add(task_inputs.history_ref(db, previous))
            previous_files = file_store.history_refs(prior_refs)
            refs.update(ref for ref in prior_refs if ref.startswith(("memory:", "saved_memory:")))
            if previous_files:
                check_origin(db, viewer, previous, previous_files, trail)
                refs.update(previous_files)
    refs.update("passage:" + p["id"] for p in packet["passages"])
    for item in packet.get("tool_results", ()):
        refs.add("slot:" + item["slot"])
        refs.update("ref:" + item["slot"] + ":" + r for r in item["refs"])
        refs.update(library_tools.directory_refs(item))
    if packet.get("web_evidence"):
        refs.add("slot:" + chat_web.STEP)
    memory.check_refs(db, viewer, refs)
    refs.update(file_store.input_refs(db, viewer, packet, trail))
    refs.update(chat_web.input_refs(db, tid, packet, strict=task))
    if task:
        from . import chat_context

        refs.update(chat_context.task_editions(db, ctx, packet, refs))
        chat_context.check_task_editions(db, ctx, refs)
    return tuple(sorted(refs))


def checked(
    db,
    scope,
    action,
    refs,
    *,
    policy=None,
    web_route=None,
    web_fetch=False,
    trail=None,
    viewer=None,
):
    from . import chat_context, task_inputs

    if action not in {"read", "send", "external", "commit", "publish", "resume", "history"}:
        raise Failure("scope_changed")
    if scope.demo and action not in {"read", "history"}:
        raise Failure("egress_denied")
    pid, tid = scope.pid, scope.tid
    if action == "history" and viewer is None:
        # Public projection always reopens the complete input graph, even if
        # no citation survived. Origin checks keep their exact frozen subset.
        refs = tuple(sorted(set(refs).union(dependencies(db, tid))))
    purpose = {"commit": "publish", "external": "send", "history": "resume"}.get(action, action)
    # A derived file carries exact memory versions. Do not let a later,
    # unrelated workspace edit revoke a file that never used that preference.
    ctx, verified = chat_context.checked_context(
        db,
        pid,
        tid,
        policy=policy,
        purpose=purpose,
        check_memory=viewer is None or scope.memories is None,
    )
    # Normalize older protocol-3 receipts using the dataclass defaults. An absent
    # grant stays absent even if file access has since been enabled.
    try:
        stored = ToolScope(**ctx["tool_scope"])
    except (KeyError, TypeError):
        raise Failure("scope_changed") from None
    if stored != scope:
        raise Failure("scope_changed")
    row = db.execute(
        "SELECT recipient,enabled,revision FROM chat_recipients WHERE project_id=?", (pid,)
    ).fetchone()
    if row and (row[0] != scope.recipient or scope.revision != _digest(f"{pid}:{row[0]}:{row[2]}")):
        raise Failure("scope_changed")
    if scope.private and (not row or not row[1]):
        raise Failure("scope_changed")
    if (ctx.get("attachments") or ctx.get("external_conversation")) and (
        not scope.private_inputs or scope.private_inputs != _private_grant(db, pid)
    ):
        raise Failure("scope_changed")
    if action != "history":
        file_writes.require_known(db, tid)
    for origin, historical in task_inputs.history_inputs(db, refs):
        check_origin(db, viewer or scope, origin, historical, trail)
    for origin, inherited in task_inputs.inherited_inputs(db, tid, refs):
        check_origin(db, viewer or scope, origin, inherited, trail)
    if viewer is None and tasks.is_task_turn(db, tid):
        # This is the complete window union for the current turn. An origin or
        # recovery node with its own viewer is validated by the narrower caller.
        chat_context.check_task_editions(db, ctx, refs)
        chat_web.check_inputs(db, tid, refs)
    memory.check_refs(db, viewer or scope, refs)
    file_store.check_refs(db, viewer or scope, refs, trail)
    web = ctx.get("web")
    if action == "external":
        # Only separately authorized public requests. Never forward private dependencies.
        if refs or not web:
            raise Failure("egress_denied")
    uses_web = any(ref.startswith("slot:external.") for ref in refs)
    if action == "external" or (uses_web and action != "history"):
        if not chat_web.has_consent(
            db,
            web,
            web_route if policy else (web or {}).get("route"),
            fetch=web_fetch if policy else (web or {}).get("fetch", False),
        ):
            raise Failure("scope_changed")
    return ctx, verified


def require(db, scope: ToolScope, action: str, refs: tuple[str, ...]):
    saved = ledger.scope(db, scope.tid)
    if not saved or saved["route_id"] != scope.route or saved["dispatch_blocker"]:
        raise Failure("scope_changed")
    seen = dependencies(db, scope.tid)
    if not set(refs).issubset(seen):
        raise Failure("scope_changed")
    # External requests carry only separately authorized public data. For any
    # derived result, omitted references cannot narrow the server-recorded union.
    if action == "external":
        # An external request carries no private refs. Recheck the complete
        # original union separately before authorizing that restricted packet.
        checked(db, scope, "send", seen)
    ctx, verified = checked(db, scope, action, refs if action == "external" else seen)
    return ctx, verified, seen


def for_write(db, pid: str, tid: str, recipient: str) -> tuple[ToolScope, tuple[str, ...]]:
    """A writer inherits every source seen by the planner, even without citations."""
    scope = pin(db, pid, tid, recipient)
    if not scope.private:
        raise Failure("egress_denied")
    _, _, refs = require(db, scope, "commit", ())
    return scope, refs


def retired_input(db, tid):
    """Has this turn seen a version that it later replaced or deleted?"""
    if not (retired := _retired_versions(db, tid)):
        return False
    seen = {
        ref
        for (ref,) in db.execute(
            """SELECT j.value FROM chat_model_inputs i, json_each(i.refs) j
               WHERE i.turn_id=? AND j.value LIKE 'file:%'""",
            (tid,),
        )
    }
    return any(f"file:{fid}:{version}" in seen for fid, version in retired)


def after_file_change(observations, receipt):
    """Keep sibling evidence intact. A slot is not permission to reuse its prior payload."""
    old = receipt["version"] - int(receipt["operation"] != "delete")

    def replaced(data):
        return data.get("file_id") == receipt["file_id"] and data.get("version") == old

    projected = []
    for item in observations:
        data = item["data"]
        if item["tool"] == library_tools.DIRECTORY_TOOL and data.get("name"):
            # The name filter echoes model prose, even on a miss. Preserve
            # verified entries and their page position, never imply full coverage.
            page = {k: v for k, v in data.items() if k != "name"}
            item = item | {"data": page, "truncated": True}
        elif data.get("kind") == "file_list":
            files = [entry for entry in data.get("files", ()) if not replaced(entry)]
            if len(files) != len(data.get("files", ())):
                item = item | {
                    "data": {"kind": "file_list", "files": files},
                    "refs": [],
                    "truncated": True,
                }
        elif replaced(data) or item["tool"] in {"update_plan", "ask_user"}:
            item = item | {"data": {}, "refs": [], "status": "superseded"}
        projected.append(item)
    return projected
