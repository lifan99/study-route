"""Freeze the chat's authorized lineage at admission and recheck revocation before dispatch."""

import hashlib
import json
import sqlite3
from dataclasses import asdict

from study_route.materials import library, turn_evidence
from study_route.materials.quotes import original_quote
from study_route.runtime import effects, ledger
from study_route.runtime.contracts import Conflict, Submission
from study_route.runtime.file_requests import DefinitionInsertion, FieldReplacement, literal_edit
from study_route.runtime.gateway import Failure
from study_route.source_library import scope, selection
from study_route.turns import questions, store

from . import chat_settings, jobs, memory, organizer, tool_scope
from .chat_support import comparison_prompt, presence_query


def migrate(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_chat_context(
        turn_id TEXT PRIMARY KEY REFERENCES activity_runs(id), parent TEXT,
        memory INTEGER NOT NULL, epoch INTEGER NOT NULL, context TEXT NOT NULL)""")

    tool_scope.migrate(db)


def bind_goal(db: sqlite3.Connection, pid: str, spec: jobs.Request) -> jobs.Request:
    goal = questions.objective_for(db, store.get_project(db, pid), spec.objective_id)
    if spec.question_id and not questions.public_card(db, goal["id"], spec.question_id):
        raise KeyError("关联题目不在项目目标中")
    return spec.model_copy(update={"objective_id": goal["id"]})


def _previous_chat(
    db: sqlite3.Connection, pid: str, session_id: str, *, before: str | None = None
) -> sqlite3.Row | None:
    return db.execute(
        """SELECT * FROM activity_runs WHERE project_id=? AND activity='chat'
        AND state='completed' AND json_extract(spec,'$.session_id')=?
        AND (? IS NULL OR rowid < (
            SELECT rowid FROM activity_runs WHERE project_id=? AND id=?
        ))
        ORDER BY rowid DESC LIMIT 1""",
        (pid, session_id, before, pid, before),
    ).fetchone()


def _parent(db, pid, spec, editions):
    if spec.parent_run_id:
        row = jobs.load(db, pid, spec.parent_run_id)
    elif spec.session_id:
        row = _previous_chat(db, pid, spec.session_id)
        if row is None:
            return None
    else:
        # An absent session never authorizes automatic history discovery.
        return None
    saved = jobs.Request.model_validate_json(row["spec"])
    if (
        row["engine_version"] == 2
        and row["state"] == "completed"
        and _same_conversation(spec, saved)
    ):
        if not spec.parent_run_id or _same_sources(spec, saved, row, editions):
            return row
    if spec.parent_run_id:
        raise Conflict("原问答与当前会话、目标或资料版本不符")
    return None


def _same_conversation(spec: jobs.Request, saved: jobs.Request) -> bool:
    return (
        saved.activity == "chat"
        and saved.attachment_ids == spec.attachment_ids
        and saved.import_id == spec.import_id
        and saved.session_id == spec.session_id
        and saved.objective_id == spec.objective_id
        and saved.question_id == spec.question_id
    )


def _same_sources(
    spec: jobs.Request, saved: jobs.Request, row: sqlite3.Row, editions: dict
) -> bool:
    return saved.source == spec.source and json.loads(row["editions"]) == editions


def checked_citations(db, pid, editions, sources, *, window=None):
    """Resolve only exact published quotes on the current parser and edition."""
    refs = []
    for source in sources:
        mid = source.get("material_id")
        if mid not in editions or source.get("version") != editions[mid]:
            raise Conflict("原引用已超出所选版本")
        rows = library.read_passages(
            db,
            editions if isinstance(editions, library.LibraryEditions) else pid,
            [mid],
            [{"material_id": mid, "id": source["passage_id"], "version": editions[mid]}],
        )
        if (
            not rows
            or source.get("parser_version") != rows[0]["parser_version"]
            or source.get("page") != rows[0]["page"]
        ):
            raise Conflict("原引用无法按当前版次回读")
        quote = original_quote(rows[0]["text"][:window], source.get("quote", ""))
        if quote is None or (window is not None and original_quote(rows[0]["text"], quote) is None):
            raise Conflict("原引用无法按当前版次回读")
        ref = turn_evidence.reference(rows[0])
        if any(source[key] != ref.get(key) for key in ("locator", "box") if key in source):
            raise Conflict("原引用的定位已改变")
        refs.append((ref, quote))
    return refs


def requires_source(db: sqlite3.Connection, tid: str, output: dict) -> bool:
    """Carry an established source obligation even after a no-answer or a memory opt-out."""
    pinned = db.execute(
        "SELECT json_extract(context,'$.source_required') FROM runtime_chat_context WHERE turn_id=?",
        (tid,),
    ).fetchone()
    planned = db.execute(
        """SELECT 1 FROM runtime_calls WHERE turn_id=?
        AND step LIKE 'plan.%' AND state='completed' AND
        (json_extract(checkpoint,'$.source_required')=1 OR json_extract(checkpoint,'$.action')='search') LIMIT 1""",
        (tid,),
    ).fetchone()
    return bool(
        output.get("sources")
        or output.get("kind") == "insufficient_evidence"
        or (pinned and pinned[0])
        or planned
    )


def _private_binding(row: sqlite3.Row | None) -> bool:
    if row is None:
        return False
    spec = jobs.Request.model_validate_json(row["spec"])
    return bool(
        json.loads(row["editions"])
        or spec.material_ids
        or spec.source
        or spec.question_id
        or spec.import_id
        or spec.attachment_ids
    )


def _history(
    db, pid, spec, editions, parent, epoch, gateway, ctx, seed, private_history, *, route=None
):
    """Bind completed pairs within the frozen authority. Never mint new grants here."""
    history_ids = []
    history = []
    previous_quotes = []
    authority = ctx.get("tool_scope")
    grant = getattr(editions, "pin", None)
    required = ctx["source_required"]
    first = parent["id"] if parent else None
    edit = literal_edit(spec.prompt) if parent else None
    budget = 6000
    while parent and len(history) < 4:
        private_history = private_history or _private_binding(parent)
        if route is not None:
            previous = ledger.scope(db, parent["id"])
            if not previous or previous["route_id"] != route:
                break
        if authority:
            try:
                from . import task_inputs

                task_inputs.require_current(db, parent["id"])
                prior = tool_scope.pin(db, pid, parent["id"], gateway.model.route_id)
                if not prior.private or prior.route != gateway.route_id:
                    break
                gateway.guard(db, pid, parent["id"], action="resume")
            except Failure:
                break
        prior_grant = scope.load_pin(db, pid, parent["id"])
        if prior_grant and prior_grant != grant:
            break
        saved = jobs.Request.model_validate_json(parent["spec"])
        if not _same_conversation(spec, saved):
            break
        stamp = db.execute(
            "SELECT epoch FROM chat_epochs WHERE run_id=?", (parent["id"],)
        ).fetchone()
        old = db.execute(
            "SELECT parent,memory FROM runtime_chat_context WHERE turn_id=?", (parent["id"],)
        ).fetchone()
        reply = json.loads(parent["output"])
        if spec.parent_run_id and parent["id"] == first:
            required = required or requires_source(db, first, reply)
        if not spec.memory or (old and not old["memory"]) or (stamp[0] if stamp else 0) != epoch:
            break
        pair = {"prompt": saved.prompt}
        clarifications = jobs._clarifications(db, parent["id"])
        if clarifications and authority and tool_scope.retired_input(db, parent["id"]):
            # A stored answer may include a model-written option label. The
            # questions and labels predate the safe, post-write final answer.
            clarifications = []
        # A self-contained field edit can use the user's context and a fresh
        # file read. Inheriting prior assistant prose would bind the next
        # answer to the very version the approved overwrite retires.
        same_sources = _same_sources(spec, saved, parent, editions) and not (
            isinstance(edit, FieldReplacement) and not required
        )
        if isinstance(edit, DefinitionInsertion) and any(
            ref.startswith("file:") for ref in tool_scope.recorded_refs(db, parent["id"])
        ):
            # This reply depends on an edition the overwrite may retire.
            same_sources = False
        if route and effects.replaces_prior_output(db, parent["id"], spec.prompt):
            # Its former receipt will cease to be current when this operation
            # succeeds. Keep user context without inheriting the model's claim.
            same_sources = False
        if reply.get("external_sources"):
            same_sources = False
        if same_sources:
            pair["reply"] = reply.get("text", "")
            if not pair["reply"]:
                break
        else:
            # Assistant prose and follow-up questions can carry original text too.
            # Across source scopes retain only text the user entered, not old evidence.
            clarifications = [{"answer": item["answer"]} for item in clarifications]
        if clarifications:
            pair["clarifications"] = clarifications
        pair_size = len(json.dumps(pair, ensure_ascii=False))
        if pair_size > budget:
            break
        published = reply.get("sources", []) if same_sources else []
        if spec.source and any(c.get("passage_id") != spec.source.passage_id for c in published):
            # A legacy answer may have cited a different passage in the same edition.
            break
        cited = checked_citations(db, pid, editions, published)
        if len(set(seed) | {ref["passage_id"] for ref, _ in cited}) > 5:
            break
        # History remembers the adopted slice independently of the evidence checkpoint.
        # The checkpoint identity still describes the full, currently readable paragraph.
        quotes = []
        for ref, quote in cited:
            item = {"passage_id": ref["passage_id"], "quote": quote}
            if len(quote) <= 1600 and item not in previous_quotes and item not in quotes:
                quotes.append(item)
        size = pair_size + (len(json.dumps(quotes, ensure_ascii=False)) if quotes else 0)
        if size > budget:
            break
        history_ids.append(parent["id"])
        history.append(pair)
        previous_quotes.extend(quotes)
        budget -= size
        for ref, _ in cited:
            seed.setdefault(ref["passage_id"], ref)
        ancestor = old["parent"] if old else saved.parent_run_id
        if ancestor:
            parent = jobs.load(db, pid, ancestor)
        elif old and saved.session_id:
            # Older V2 receipts could lose their parent on a source change.
            # Restore chronological history without looking for a matching source set.
            parent = _previous_chat(db, pid, saved.session_id, before=parent["id"])
        else:
            break
    history.reverse()
    # The last cited paragraph must be present in the actual request even
    # when the model chooses to re-read only the file on this turn.
    if previous_quotes and (
        isinstance(edit, DefinitionInsertion)
        or (
            presence_query(spec.prompt)
            and comparison_prompt(history)
            and len({q["passage_id"] for q in previous_quotes}) == 1
        )
    ):
        required = True
    ctx.update(history=history, previous_quotes=previous_quotes, source_required=required)
    if authority:
        ctx["history_ids"] = list(reversed(history_ids))
    return first, private_history


def bind_history(db, pid, tid, gateway):
    """Only the first successful claim can fill the deferred history and seed."""
    run = jobs.load(db, pid, tid)
    spec = jobs.Request.model_validate_json(run["spec"])
    if not spec.session_id and not spec.parent_run_id:
        return
    try:
        ctx, verified = checked_context(db, pid, tid)
        authority = ctx.get("tool_scope")
        if authority and (not authority["private"] or not gateway):
            return
        editions = verified if verified is not None else ctx["editions"]
        parent = _parent(db, pid, spec, editions)
        if not parent:
            return
        seed = {ref["passage_id"]: ref for ref in ledger.evidence(db, tid)}
        epoch = db.execute(
            "SELECT epoch FROM runtime_chat_context WHERE turn_id=?", (tid,)
        ).fetchone()[0]
        first, private = _history(
            db,
            pid,
            spec,
            editions,
            parent,
            epoch,
            gateway,
            ctx,
            seed,
            False,
            route=ledger.scope(db, tid)["route_id"],
        )
    except (Failure, Conflict, KeyError):
        # Revoked or stale history cannot extend the original scope. Dispatch
        # still checks the turn's own frozen sources and recipient independently.
        return
    if (private or ctx["source_required"]) and ctx.get("web", {}).get("mode") != "public":
        ctx.pop("web", None)
    db.execute(
        "UPDATE runtime_chat_context SET parent=?,context=? WHERE turn_id=?",
        (first, json.dumps(ctx, ensure_ascii=False), tid),
    )
    if seed:
        db.execute(
            """INSERT INTO runtime_calls(turn_id,step,state,generation,checkpoint)
                     VALUES(?,'search.seed','completed',0,?)
                     ON CONFLICT(turn_id,step) DO UPDATE SET checkpoint=excluded.checkpoint""",
            (tid, json.dumps(list(seed.values()), ensure_ascii=False)),
        )


def freeze(
    db: sqlite3.Connection,
    pid: str,
    tid: str,
    req: Submission,
    spec: jobs.Request,
    editions: dict[str, str],
    *,
    web_route: str | None = None,
    gateway=None,
    defer_history=False,
) -> None:
    from .chat_turn import CHAT_STAGE_OUTPUT_TOKENS

    authority = (
        tool_scope.freeze(db, pid, tid, gateway, memories=req.memory and not spec.source)
        if gateway
        else None
    )
    private = not authority or authority["private"]
    selection.touch_session(db, pid, spec.session_id)
    grant = getattr(editions, "pin", None)
    if grant:
        db.execute("INSERT OR REPLACE INTO library_model_routes VALUES(?,?)", (pid, grant.route))
    parent = _parent(db, pid, spec, editions) if private else None
    # A recent attachment/import is private even if its reply is ineligible for V2
    # history. A goal or ordinary memories alone do not make a query a private binding.
    recent = parent or (
        _previous_chat(db, pid, spec.session_id) if web_route and spec.session_id else None
    )
    private_history = _private_binding(recent)
    epoch = organizer.memory_epoch(db, pid)
    seed = {}
    required = req.source_required or spec.source is not None
    # Deferred history is bound on first claim. An explicit parent's established
    # obligation already constrains web admission, even with memory switched off.
    if defer_history and parent and spec.parent_run_id:
        required = required or requires_source(db, parent["id"], json.loads(parent["output"]))
    if spec.source:
        if editions != {spec.source.material_id: spec.source.version}:
            raise Conflict("选段只能绑定到本轮唯一的资料版本")
        for passage in jobs._selected_passage(db, pid, spec.source):
            seed[passage["id"]] = turn_evidence.reference(passage)
    prefs = (
        organizer.context(db, pid)
        if not authority and private and req.memory and not editions
        else {"memories": [], "style": organizer.settings(db, pid)["style"]}
    )
    if authority and authority["memories"] is not None:
        prefs["memories"] = [
            p.model_dump()
            for p in memory.effective(db, tool_scope.ToolScope(**authority), req.prompt)
        ]
    if not private:
        prefs["style"] = "standard"
    ctx = dict(
        stage_output_cap=CHAT_STAGE_OUTPUT_TOKENS,
        # The saved policy fixes claim indices for resumed citation reviews.
        answer_policy="review_citations",
        reasoning_effort=req.reasoning_effort,
        source_required=required,
        editions=editions,
        session_id=req.session_id,
        library_ids=list(grant.grants) if grant else [],
        library_pin=grant.dump() if grant else None,
        source=spec.source.model_dump(exclude_none=True) if spec.source else None,
        goal=questions.objective_for(db, store.get_project(db, pid), spec.objective_id)["goal"]
        if private
        else "",
        question=questions.public_card(db, spec.objective_id, spec.question_id)
        if spec.question_id
        else None,
        **prefs,
    )
    if authority:
        ctx.update(
            tool_scope=authority,
            attachment_ids=spec.attachment_ids,
            import_id=spec.import_id,
        )
    first, private_history = _history(
        db,
        pid,
        spec,
        editions,
        None if defer_history else parent,
        epoch,
        gateway,
        ctx,
        seed,
        private_history,
    )
    if spec.attachment_ids:
        ctx["attachments"] = jobs.attachment_text(db, pid, spec)
    if spec.import_id and not editions:
        imported = organizer.record(db, pid, "imports", spec.import_id)
        ctx["external_conversation"] = {"source": imported["source"], "text": imported["text"]}
    if req.web_requested is not False and not spec.source:
        web = chat_settings.web_grant(
            db, route=web_route, fetch=bool(gateway and gateway.web_fetch_available)
        )
        mixed = bool(
            ctx["library_ids"]
            or editions
            or spec.question_id
            or spec.import_id
            or spec.attachment_ids
            or ctx["source_required"]
            or private_history
        )
        # Only the server sees private history. An optional summary grant
        # can be dropped, but it cannot authorize a later switch to public.
        allowed = not mixed or (gateway and web.mode == "public")
        if web.available and allowed and (not req.auto_summary or web.mode == "summary"):
            ctx["web"] = asdict(web)
    if req.web_requested and not req.auto_summary and "web" not in ctx:
        raise jobs.Denied("本轮来源或会话范围不允许网页检索")
    db.execute(
        "INSERT INTO runtime_chat_context VALUES(?,?,?,?,?)",
        (tid, first, private and req.memory, epoch, json.dumps(ctx, ensure_ascii=False)),
    )
    db.execute("INSERT INTO chat_epochs VALUES(?,?)", (tid, epoch))
    if seed:
        db.execute(
            """INSERT INTO runtime_calls(turn_id,step,state,generation,checkpoint)
            VALUES(?,'search.seed','completed',0,?)""",
            (tid, json.dumps(list(seed.values()), ensure_ascii=False)),
        )


def checked_context(
    db: sqlite3.Connection,
    pid: str,
    tid: str,
    *,
    check_memory: bool = True,
    policy=None,
    purpose="read",
):
    row = db.execute(
        """SELECT c.*,a.editions,a.spec FROM runtime_chat_context c JOIN activity_runs a ON a.id=c.turn_id
         WHERE a.project_id=? AND c.turn_id=?""",
        (pid, tid),
    ).fetchone()
    if not row or (
        check_memory and row["memory"] and row["epoch"] != organizer.memory_epoch(db, pid)
    ):
        raise Failure("scope_changed")
    ctx = json.loads(row["context"])
    editions = json.loads(row["editions"])
    verified = None
    if ctx.get("library_pin"):
        verified = checked_library_scope(db, pid, tid, purpose, policy, ctx=ctx)
        if verified != editions:
            raise Failure("scope_changed")
        editions = verified
    if ctx.get("attachments") or ctx.get("external_conversation"):
        spec = jobs.Request.model_validate_json(row["spec"])
        try:
            if ctx.get("attachments") and jobs.attachment_text(db, pid, spec) != ctx["attachments"]:
                raise Failure("scope_changed")
            if ctx.get("external_conversation"):
                imp = organizer.record(db, pid, "imports", spec.import_id)
                if any(imp[k] != v for k, v in ctx["external_conversation"].items()):
                    raise Failure("scope_changed")
        except KeyError:
            raise Failure("scope_changed") from None
    if verified is None:
        try:
            turn_evidence.check_scope(db, pid, editions)
        except turn_evidence.ScopeChanged:
            raise Failure("scope_changed") from None
    return ctx, verified


def guard(db: sqlite3.Connection, pid: str, tid: str) -> None:
    """A revoked memory epoch cannot be used by a model or its late publication."""
    checked_context(db, pid, tid)


def load(db: sqlite3.Connection, pid: str, tid: str, *, check_memory: bool = True) -> dict:
    return checked_context(db, pid, tid, check_memory=check_memory)[0]


def checked_library_scope(db, pid, tid, purpose, policy=None, ctx=None):
    frozen = scope.Pin(**ctx["library_pin"]) if ctx else scope.load_pin(db, pid, tid)
    if not frozen or frozen.pid != pid:
        raise Failure("scope_changed")
    try:
        return scope.check(db, frozen, policy or scope.Policy(True, frozen.route), purpose)
    except scope.ScopeChanged:
        raise Failure("scope_changed") from None


def task_editions(db, ctx, packet, refs):
    """Bind only material identities present in the final packet, not every frozen edition."""
    from study_route.tools import library_tools

    mids = {ref.removeprefix("material:") for ref in refs if ref.startswith("material:")}
    passages = {p["id"] for p in packet.get("passages", ())}
    for item in packet.get("tool_results", ()):
        page = item["data"].get("page_ref")
        if page:
            if page.get("version") != ctx["editions"].get(page["material_id"]):
                raise Failure("scope_changed")
            mids.add(page["material_id"])
        if library_tools.is_directory(item):
            view = item["data"]
            if any(
                entry.get("version") != ctx["editions"].get(entry["id"]) for entry in view["files"]
            ):
                raise Failure("scope_changed")
            # A name filter may itself contain private text.
            window = [
                ctx.get("library_ids"),
                view.get("name"),
                view.get("offset"),
                view.get("next_offset"),
                view.get("total"),
                [f["id"] for f in view["files"]],
            ]
            yield "directory:" + hashlib.sha256(json.dumps(window).encode()).hexdigest()
    if passages:
        rows = db.execute(
            """SELECT id,material_id,version FROM material_passages
            WHERE id IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted(passages)),),
        )
        for pid, mid, version in rows:
            if ctx["editions"].get(mid) != version:
                raise Failure("scope_changed")
            passages.remove(pid)
            mids.add(mid)
        if passages:
            raise Failure("scope_changed")
    for mid in mids:
        if mid not in ctx["editions"]:
            raise Failure("scope_changed")
        yield f"edition:{mid}:{ctx['editions'][mid]}"


def check_task_editions(db, ctx, refs):
    """Existing pins can reopen a historical edition. A new draft needs current inputs."""
    if any(r.startswith("directory:") for r in refs):
        if not ctx.get("library_pin"):
            raise Failure("scope_changed")
        frozen = scope.Pin(**ctx["library_pin"])
        try:
            scope.refresh(db, frozen)
        except scope.ScopeChanged as exc:
            raise Failure("scope_changed") from exc
    mids = set()
    for ref in refs:
        if ref.startswith(("material:", "edition:")):
            kind, _, value = ref.partition(":")
            mid, _, version = value.partition(":")
            if kind == "edition" and version != ctx["editions"].get(mid):
                raise Failure("scope_changed")
            mids.add(mid)
    if not mids:
        return {}
    return check_current_editions(db, ctx["editions"], mids)


def check_current_editions(db, editions, mids):
    """New task inputs must still be current, even when the historic pin remains readable."""
    rows = db.execute(
        """SELECT id,version FROM current_materials
                       WHERE id IN (SELECT value FROM json_each(?))""",
        (json.dumps(sorted(mids)),),
    )
    actual = dict(rows)
    if actual != {mid: editions.get(mid) for mid in mids}:
        raise Failure("scope_changed")
    return actual
