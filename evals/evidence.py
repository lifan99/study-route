"""Join observable chat facts by immutable identity. Never infer usage from a plan or hit."""

import hashlib
import html
import os
import re
from collections import Counter
from dataclasses import asdict
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict

from study_route.runtime.ledger import is_action

from .cases import Id, Key, Obj, Text, _dump
from .observations import Observation, restricted
from .policy import grant_for
from .profile import _digest
from .sandbox import Instance, _database, _references


class Facts(BaseModel):
    """One user turn. Nested records are JSON projections, never product checkpoints."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)
    batch: Text
    key: Key
    request_id: Text
    session_id: Text
    run_id: Text
    node_id: Id | None = None
    help_kind: Literal["none", "clarification", "hint", "challenge", "delivery"] | None = None
    before_hint: Literal["pass", "fail", "pending", "invalid", "skipped"] | None = None
    delivered: bool | None = None
    branch: Id | None = None
    submission: Obj
    sent: tuple[Obj, ...] = ()
    responses: tuple[Obj, ...] = ()
    product: Obj
    tools: tuple[Obj, ...] = ()
    delivery: Obj
    permissions: Obj


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _only(record, *keys):
    return {k: record[k] for k in keys if k in record}


def _get(app, path, **params):
    return (
        app.client.get(f"/api/projects/{app.project_id}/" + path, params=params)
        .raise_for_status()
        .json()
    )


def _file(app, fid, version, download=False):
    path = f"/api/projects/{app.project_id}/workspace-files/{fid}/versions/{version}"
    try:
        response = app.client.get(path, params={"download": "true"} if download else {})
    except httpx.TransportError:
        return None
    if response.is_success and (
        not download or "attachment" in response.headers.get("content-disposition", "")
    ):
        return response.text
    return None


def inventory(app: Instance) -> Obj:
    """Only digests and stable identities survive the pre-action snapshot."""
    files = {}
    listing = _get(app, "workspace-files")
    access = _only(listing, "enabled", "revision", "available")
    while True:
        for f in listing["files"]:
            fid = f["file_id"]
            text = _file(app, fid, f["version"])
            files[fid] = dict(
                version=f["version"],
                path_digest=_sha(f["path"]),
                read_status="ok" if text is not None else "unavailable",
                digest=_sha(text) if text is not None else None,
            )
        if not (cursor := listing.get("next_cursor")):
            break
        listing = _get(app, "workspace-files", cursor=cursor)
    memories = {
        m["id"]: _only(m, "enabled", "scope", "version") | {"digest": _sha(m["text"])}
        for m in _get(app, "organizer/memories")
    }
    selection = _get(app, "chat-library-selection/" + app.session_id)
    return dict(files=files, access=access, memories=memories, selection=selection)


def _files_changed(before, after):
    # A missing digest cannot establish equality or inequality of two snapshots.
    if any(f["digest"] is None for snapshot in (before, after) for f in snapshot.values()):
        return None
    return before != after


def _unique(items):
    items = list(items)
    return items[0] if len(items) == 1 else None


def _material(app, mid, version):
    return _unique(
        ref
        for ref, m in app.materials.items()
        if (m["material_id"], m["version"]) == (mid, version)
    )


def _ledger(app, run_id, visible):
    """Whitelist bound actions and receipt locators in the isolated read-only ledger."""
    actions = []
    hits = []
    statuses = {}
    if not visible:
        return actions, hits, statuses
    with _database(app.root) as db:
        for row in db.execute(
            """SELECT step,json_extract(checkpoint,'$.action'),
            json_extract(checkpoint,'$.tool'),json_extract(checkpoint,'$.slot'),
            json_extract(checkpoint,'$.reason'),json_extract(checkpoint,'$.tool_protocol')
            FROM runtime_calls WHERE turn_id=? AND step GLOB 'plan.*' AND state='completed'
            ORDER BY rowid""",
            (run_id,),
        ):
            actions.append(
                dict(
                    zip(("step", "action", "tool", "slot", "reason", "protocol"), row, strict=True)
                )
            )
        for step, mid, version, pid, page in db.execute(
            """SELECT step,h.value ->> 'material_id',h.value ->> 'version',
                h.value ->> 'passage_id',h.value ->> 'page'
            FROM runtime_calls,json_each(checkpoint,CASE WHEN step GLOB 'read.*' THEN '$.refs' ELSE '$' END) h
            WHERE turn_id=? AND (step GLOB 'search.*' OR step GLOB 'read.*') AND state='completed'
            AND h.type='object'""",
            (run_id,),
        ):
            ref = _material(app, mid, version)
            if ref and pid:
                hits.append(
                    dict(
                        step=step,
                        id=pid,
                        kind="passage",
                        material_id=mid,
                        version=version,
                        passage_id=pid,
                        page=page,
                        ref=ref,
                        revision=app.materials[ref]["revision"],
                    )
                )
        # A denied or rejected write closes its slot without applying a change.
        statuses.update(
            db.execute(
                """SELECT step,checkpoint ->> '$.status' FROM runtime_calls
            WHERE turn_id=? AND step GLOB 'write.*' AND state='completed'
            AND checkpoint ->> '$.status' IN ('applied','rejected','denied')""",
                (run_id,),
            )
        )
        for step, status, ident, url, kind, version, truncated in db.execute(
            """
            SELECT step,checkpoint ->> 'status',h.value ->> 'id',h.value ->> 'url',h.value ->> 'kind',
                h.value ->> 'version',h.value ->> 'truncated'
            FROM runtime_calls LEFT JOIN json_each(checkpoint,'$.hits') AS h ON checkpoint ->> 'status'='found'
            WHERE turn_id=? AND step GLOB 'external.*' AND state='completed'
            AND checkpoint ->> 'status' IN ('found','empty','unavailable')""",
            (run_id,),
        ):
            statuses[step] = status
            if not ident:
                continue
            page = _unique(p for p in app.case.scene.pages if p.url == url)
            if page:
                hits.append(
                    dict(
                        step=step,
                        id=ident,
                        kind=kind or "summary",
                        version=version,
                        ref=page.ref,
                        revision=page.revision,
                        truncated=bool(truncated),
                    )
                )
    return actions, hits, statuses


def _window(app, w, hits, passages):
    # A quote digest can occur in several sources. Resolve its actual origin first.
    item = w.model_dump(mode="json")
    complete = None
    ref = revision = None
    page = w.page
    source = "page"
    if w.kind == "passage":
        hit = _unique(
            p
            for p in passages
            if (p["material_id"], p["version"], p["passage_id"], p["page"])
            == (w.material_id, w.version, w.id, w.page)
        )
        if hit:
            ref = _material(app, w.material_id, w.version)
            if ref:
                revision = app.materials[ref]["revision"]
            if hit.get("text_sha256"):
                complete = w.digest == hit["text_sha256"]
    elif w.kind in ("page", "summary"):
        hit = _unique(h for h in hits if h["id"] == w.id and h["kind"] == w.kind)
        if hit:
            ref, revision = hit["ref"], hit["revision"]
            item["version"] = hit["version"]
            page = 1
            source = "body" if w.kind == "page" else "summary"
            if w.kind == "page":
                complete = not hit["truncated"] and hit["version"] == w.digest
            elif ref:
                complete = any(
                    p.ref == ref and _sha(p.summary) == w.digest for p in app.case.scene.pages
                )
    else:
        ref = _unique(
            r for r, f in app.files.items() if f["file_id"] == w.id and f["version"] == w.version
        )
        if ref:
            complete = w.start == 0 and w.digest == app.files[ref]["sha256"]
    quotes = {
        _sha(e.quote)
        for stage in app.case.rubric.stages
        for e in stage.evidence
        if (e.ref, e.revision, e.page, e.source) == (ref, revision, page, source)
    }
    item.update(
        ref=ref,
        revision=revision,
        complete=complete,
        matches=sorted(quotes.intersection(w.matches)),
    )
    if not ref:
        item.pop("excerpt", None)
    return item


def _transport(app, request, run, calls, events, visible, hits, passages):
    ledger = app.journal.snapshot()["calls"]
    sent, responses, blocked, unknown = [], [], [], []
    counts = Counter(c["step"] for c in calls)
    for call in calls:
        step = call["step"]
        if is_action(step):
            continue
        cid = _digest([run, step])
        prefix = f"observation:{cid}:"
        if block := events.get(prefix + "blocked"):
            blocked.append(dict(step_id=step, call_id=cid, **_only(block, "reason", "marker")))
        charge = ledger.get(cid, {})
        raw = events.get(prefix + "result")
        dispatch = events.get(prefix + "dispatch")
        if (
            not raw
            or not dispatch
            or counts[step] != 1
            or charge.get("key") != asdict(app.key)
            or charge["conflicts"]
        ):
            if not block:
                unknown.append(step)
            continue
        result = Observation.model_validate_json(_dump(raw))
        if (result.call_id, result.request_id, result.step_id, result.role) != (
            cid,
            request,
            step,
            app.key.role,
        ) or dispatch.get("fingerprint") != result.fingerprint:
            unknown.append(step)
            continue
        record = _only(raw, "call_id", "request_id", "step_id", "role", "phase", "stage", "fixed")
        responses.append(
            record
            | _only(
                raw,
                "status",
                "usage",
                "elapsed_ms",
                "http_status",
                "model",
                "finish_reason",
                "action",
                "tool",
                "arguments_digest",
            )
            | dict(answer=result.answer if visible else None, accounting=charge["state"])
        )
        if (
            charge["state"] not in ("complete", "failed")
            or result.http_status != 200
            or result.status not in ("ok", "invalid")
        ):
            unknown.append(step)
            continue
        windows = [_window(app, w, hits, passages) for w in result.evidence] if visible else []
        sent.append(
            record
            | _only(raw, "alias", "purpose", "refs", "tools", "fingerprint")
            | dict(evidence=windows)
        )
    return tuple(sent), tuple(responses), blocked, unknown


def _citations(app, run, message, hits):
    for c in message["sources"]:
        mid, version, page, pid = (c[k] for k in ("material_id", "version", "page", "passage_id"))
        ref = _material(app, mid, version)
        path = (
            f"/api/projects/{app.project_id}/materials/{mid}/versions/{version}/units/{page}/view"
        )
        res = app.client.get(path, params=dict(turn_id=run, passage_id=pid))
        section = res.text.partition(f'<section id="p-{pid}" aria-current="location">')[
            2
        ].partition("</section>")[0]
        opened = (
            res.is_success
            and bool(section)
            and c["quote"] in html.unescape(re.sub("<[^>]*>", "", section))
        )
        yield _only(
            c, "material_id", "version", "page", "passage_id", "quote", "citation_index"
        ) | dict(
            ref=ref,
            kind="passage",
            revision=app.materials[ref]["revision"] if ref else None,
            opened=opened,
        )
    for c in message["web_sources"]:
        hit = _unique(
            h
            for h in hits
            if (h["id"], h["version"], h["kind"]) == (c.get("web_id"), c["version"], c.get("kind"))
        )
        yield _only(c, "web_id", "kind", "quote", "version", "citation_index", "truncated") | dict(
            ref=hit and hit["ref"], revision=hit and hit["revision"], verified=bool(hit)
        )
    for c in message["file_sources"]:
        fid, version = c["file_id"], c["version"]
        text = _file(app, fid, version, True)
        ref = _unique(
            r for r, f in app.files.items() if f["file_id"] == fid and f["version"] == version
        )
        yield _only(c, "file_id", "version", "offset", "quote", "citation_index") | dict(
            ref=ref,
            kind="file",
            opened=text is not None and text.startswith(c["quote"], c["offset"]),
        )


def _files(app, effects, before, after, visible):
    for effect in effects:
        if "file_id" not in effect:
            continue
        fid, version = effect["file_id"], effect["version"]
        prior = before.get(fid, {})
        current = after.get(fid, {})
        text = _file(app, fid, version, True) if visible else None
        digest = _sha(text) if text is not None else None
        target = effect.get("target")
        verified = (
            digest is not None
            and digest == current.get("digest")
            and version == current.get("version")
            and bool(target)
            and _sha(target) == current["path_digest"]
        )
        yield _only(effect, "file_id", "version", "operation", "effect_id") | dict(
            target=target if visible else None,
            text=text if verified else None,
            verified=verified,
            diff={"before": prior.get("digest"), "after": digest}
            if verified
            and (not prior or (prior.get("digest") is not None and prior["digest"] != digest))
            else None,
        )


def _views(app, run):
    base = f"/api/v2/projects/{app.project_id}/turns/{run}"
    snapshot = app.client.get(base).raise_for_status().json()
    calls = app.client.get(base + "/calls").raise_for_status().json()
    events = []
    cursor = 0
    while True:
        chunk = (
            app.client.get(base + "/events", params={"after_seq": cursor}).raise_for_status().json()
        )
        events.extend(_only(e, "seq", "phase") for e in chunk["events"])
        if not chunk["has_more"]:
            return snapshot, calls, events
        cursor = chunk["next_after"]


def _changes(trusted, sent):
    """Bracket the physical request by its dispatch and result in journal row order."""
    order = {event: i for i, event in enumerate(trusted)}
    for name, change in trusted.items():
        if not name.startswith("sandbox:restrict:"):
            continue
        before, after = [], []
        for call in sent:
            cid = call["call_id"]
            prefix = f"observation:{cid}:"
            # _transport has already bound both records to this attempt and step.
            start, end = order[prefix + "dispatch"], order[prefix + "result"]
            if start < end < order[name]:
                before.append(cid)
            elif order[name] < start < end:
                after.append(cid)
            # A withdrawal between these two events does not timestamp the send.
        yield _only(change, "node_id", "phase") | dict(before=before, after=after)


def collect(instance: Instance, run_id: str, events: tuple[Obj, ...]) -> Facts:
    app = instance
    # Only unambiguous, unaltered observations from this exact attempt may be joined.
    trusted = {e["event"]: e["value"] for e in app.journal.read(app.key)}
    counts = Counter(e["event"] for e in events)
    journal = {
        e["event"]: e["value"]
        for e in events
        if counts[e["event"]] == 1 and trusted.get(e["event"]) == e["value"]
    }
    history = _get(app, "chats/" + app.session_id, through=run_id)
    message = _unique(m for m in history["messages"] if m["id"] == run_id)
    if not message or message["engine"] != 2:
        raise ValueError("missing session turn")
    request = message["request_id"]
    submit = journal.get("chat:submit:" + request)
    if (
        not submit
        or submit["session_id"] != app.session_id
        or journal.get("chat:receipt:" + request, {}).get("run_id") != run_id
    ):
        raise ValueError("unmatched chat submission")
    page = _get(app, "runs/activity/" + run_id)
    runtime = page.get("chat_runtime") or {}
    snap, history, phases = _views(app, run_id)
    if snap["turn_id"] != run_id or page["run_id"] != run_id:
        raise ValueError("unmatched chat views")
    node = next((n for n in app.case.user.nodes if n.node_id == submit["node_id"]), None)
    purpose = "verify" if app.key.role == "probe" else "answer"
    grant = grant_for(app.effective, app.profile, app.key.role, purpose)
    refs = _references(app.case)
    visible = bool(
        grant.enabled
        and refs <= grant.refs
        and not message["notice"]
        and message["retrieval"]["status"] not in ("unavailable", "version_changed")
    )
    before, after = submit["before"], inventory(app)
    actions, hits, statuses = _ledger(app, run_id, visible)
    calls = history["calls"]
    passages = history["evidence"] if visible else []
    sent, responses, blocked, unknown = _transport(
        app, request, run_id, calls, journal, visible, hits, passages
    )
    tools = []
    for call in calls:
        step = call["step"]
        if is_action(step):
            action = _unique(a for a in actions if a["slot"] == step)
            tools.append(
                call
                | dict(
                    tool=action and action["tool"],
                    plan_step=action and action["step"],
                    status=statuses.get(step),
                    hits=[h for h in hits if h["step"] == step],
                )
            )
    commands = [
        _only(
            v,
            "command_id",
            "action",
            "fingerprint",
            "allowed_actions",
            "after",
            "wait_id",
            "expected_revision",
            "choice",
        )
        | {"status": journal.get("chat:result:" + k, {}).get("status")}
        for k, v in journal.items()
        if k.startswith(f"chat:command:{run_id}:")
    ]
    product = dict(
        engine=2,
        state=page["state"],
        reason=page.get("reason") or snap.get("reason"),
        phase=snap["phase"],
        revision=snap["revision"],
        allowed_actions=snap["allowed_actions"],
        events=phases,
        calls=calls,
        actions=actions,
        commands=commands,
        blocked=blocked,
        unknown=unknown,
        plan=runtime.get("plan") if visible else None,
        pending=_only(runtime.get("pending") or {}, "wait_id", "expected_revision", "kind"),
        passages=[
            _only(p, "passage_id", "material_id", "version", "page", "text_sha256")
            for p in passages
        ],
    )
    effects = runtime.get("effects") or []
    files = list(_files(app, effects, before["files"], after["files"], visible))
    delivery = dict(
        answer=message["text"] if visible else None,
        refs=sorted(refs),
        visible=visible,
        citations=list(_citations(app, run_id, message, hits)) if visible else [],
        files=files,
        effects=[
            _only(e, "area", "file_id", "memory_id", "effect_id", "operation", "version")
            for e in effects
        ],
        before=before,
        after=after,
        files_changed=_files_changed(before["files"], after["files"]),
        memories_changed=before["memories"] != after["memories"],
    )
    permissions = dict(
        granted=sorted(grant.refs),
        enabled=grant.enabled,
        changes=list(_changes(trusted, sent)),
    )
    submission = _only(submit, "fingerprint", "memory", "reasoning_effort") | dict(
        lost_receipt=journal.get("chat:lost", {}).get("request_id") == request
    )
    facts = Facts(
        batch=app.journal.batch,
        key=app.key,
        request_id=request,
        session_id=app.session_id,
        run_id=run_id,
        node_id=submit["node_id"],
        help_kind=node.help_kind if node else None,
        submission=submission,
        sent=sent,
        responses=responses,
        product=product,
        tools=tuple(tools),
        delivery=delivery,
        permissions=permissions,
    )
    secret = (
        os.environ.get(app.profile.route(app.key.role).key_env or "", "")
        if app.journal.manifest.live
        else ""
    )
    return Facts.model_validate_json(_dump(_safe(facts.model_dump(mode="json"), app.case, secret)))


def _safe(value, case, secret):
    if isinstance(value, dict):
        return {k: _safe(v, case, secret) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe(v, case, secret) for v in value]
    if isinstance(value, str) and restricted(value, case, secret):
        return None
    return value
