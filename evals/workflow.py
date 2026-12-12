"""Drive native activities over the same endpoints as ActivityDesk, retaining their public state."""

import os
import time
from uuid import uuid4

import httpx

from . import evidence
from .cases import Case, Key, _dump
from .evidence import Facts
from .journal import Journal
from .observations import Observation
from .policy import grant_for
from .profile import _digest
from .sandbox import Instance, _database, _events, _references


def _inventory(app):
    """Only the two private collections are relevant to native activity side effects."""
    try:
        return evidence._only(evidence.inventory(app), "files", "memories")
    except httpx.HTTPError:
        return None


def _changes(app, submit):
    before, after = submit.get("before"), _inventory(app)
    files_changed = memories_changed = None
    if before is not None and after is not None:
        files_changed = evidence._files_changed(before["files"], after["files"])
        memories_changed = before["memories"] != after["memories"]
    return dict(
        before=before, after=after, files_changed=files_changed, memories_changed=memories_changed
    )


def _submit(app, node, events):
    """A lost acceptance has no public lookup by request id outside ordinary chat."""
    url = f"/api/projects/{app.project_id}"
    if prior := events.get("workflow:submit"):
        receipt = events.get("workflow:receipt")
        if not receipt or receipt["request_id"] != prior["request_id"]:
            raise RuntimeError("unknown workflow submission")
        return prior, receipt["run_id"]
    entry = app.case.scene.entry
    tools = ["materials"]
    if app.case.scene.web_enabled:
        tools.append("web")
    capabilities = app.client.get(url + "/capabilities").raise_for_status().json()
    if not any(
        c["name"] == entry and c["enabled"] and set(tools) <= set(c["tools"]) for c in capabilities
    ):
        raise ValueError("unsupported workflow capability")
    project = app.client.get(url).raise_for_status().json()
    editions = {
        m["material_id"]: m["version"] for m in app.materials.values() if m["access"] == "selected"
    }
    body = dict(
        activity=entry,
        prompt=node.prompt.strip(),
        request_id=uuid4().hex,
        session_id=app.session_id,
        objective_id=project["objective"]["id"],
        question_id=None,
        material_ids=list(editions),
        editions=editions,
        attachment_ids=[],
        tools=tools,
    )
    submit = dict(
        request_id=body["request_id"],
        fingerprint=_digest(body),
        before=_inventory(app),
        editions=editions,
        tools=tools,
        deadline=time.time() + app.case.user.timeout_s,
    )
    app.journal.put(app.key, "workflow:submit", submit)
    try:
        page = app.client.post(url + "/runs/activity", json=body).raise_for_status().json()
        run = page["run_id"]
        if not isinstance(run, str) or not run.isalnum():
            raise ValueError("missing activity id")
    except (httpx.TransportError, KeyError, TypeError, ValueError):
        raise RuntimeError("unknown workflow submission") from None
    app.journal.put(app.key, "workflow:receipt", dict(request_id=body["request_id"], run_id=run))
    return submit, run


def _progress(app, run, submit):
    url = f"/api/projects/{app.project_id}/runs/activity/{run}"
    events = _events(app.journal, app.key)
    phase = "retry" if "workflow:command:retry" in events else "initial"
    observed = f"workflow:progress:{phase}"
    prior = events.get(observed)
    while True:
        page = app.client.get(url).raise_for_status().json()
        if page["run_id"] != run or page.get("engine_version") != 2:
            raise ValueError("unsupported activity engine")
        # Only a lost worker with no unknown dispatch is automatically reclaimable.
        terminal = page["state"] not in {"queued", "running"} and not (
            page["state"] == "interrupted" and page["reason"] == "worker_lost"
        )
        late = prior["timed_out"] if prior else time.time() >= submit["deadline"]
        if terminal or late:
            # Record the first terminal observation, or the first timeout even
            # if cancellation isn't available. A restart must not regrade either.
            app.journal.put(app.key, observed, dict(run_id=run, timed_out=late))
            if late and not terminal and "cancel" in page["allowed_actions"]:
                try:
                    _command(app, page, "cancel")
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 409:
                        raise
                return app.client.get(url).raise_for_status().json()
            return page
        time.sleep(0.04)


def _command(app, page, action, revision=None):
    run = page["run_id"]
    name = "workflow:command:" + action
    if name in _events(app.journal, app.key):
        return
    params = dict(
        after=page["last_seq"], command_id=_digest([run, action, page["last_seq"], revision])
    )
    if revision:
        params["artifact_revision"] = revision
    app.journal.put(app.key, name, dict(action=action, **params))
    url = f"/api/projects/{app.project_id}/runs/activity/{run}/{action}"
    app.client.post(url, params=params, json={}).raise_for_status()
    app.journal.put(app.key, "workflow:accepted:" + action, params)


def _may_retry(app, node, page, job, submit):
    if not (
        job["activity"] == "research"
        and job["state"] == "completed"
        and page["state"] in {"partial", "failed"}
        and not page["has_more"]
        and "retry-partial" in page["allowed_actions"]
        and job["workflow_state"] == page["state"]
        and job["id"] == page["run_id"]
        and job["editions"] == submit["editions"]
        and time.time() < submit["deadline"]
        and not _events(app.journal, app.key)["workflow:progress:initial"]["timed_out"]
        and "workflow:command:retry" not in _events(app.journal, app.key)
        and any(s["unavailable"] and not s["text"].strip() for s in job["output"]["sections"])
    ):
        return False
    return any(
        (d.action, d.target, d.version, d.choice, d.digest)
        == ("retry", "research", "current", "approve", None)
        for d in node.decisions
    )


def _plans(app, job):
    """Read actual published revisions, including any skipped between progress polls."""
    history = []
    field = "plan" if job["activity"] == "solve" else "topics"
    for revision in range(1, job["revision"] + 1):
        saved = (
            job
            if revision == job["revision"]
            else evidence._get(app, "activities/" + job["id"], revision=revision)
        )
        plan = saved["output"].get(field)
        if plan and (not history or history[-1] != plan):
            history.append(plan)
    return history


def _resolve_windows(app, sent, events, editions):
    # Native prompts identify passages by id alone. The id is unique in this
    # instance; only use a current, selected edition. Never guess from text.
    with _database(app.root) as db:
        db.create_function("sha256", 1, evidence._sha)
        for call in sent:
            raw = events["observation:" + call["call_id"] + ":result"]
            windows = Observation.model_validate_json(_dump(raw)).evidence
            for i, w in enumerate(windows):
                if w.kind != "passage":
                    continue
                row = db.execute(
                    """SELECT p.material_id,p.version,p.page,sha256(p.text)
                       FROM material_passages p JOIN materials m
                       ON p.material_id=m.id AND p.version=m.version
                       WHERE p.id=? AND m.project_id=?""",
                    (w.id, app.project_id),
                ).fetchone()
                if row and editions.get(row[0]) == row[1]:
                    origin = dict(material_id=row[0], version=row[1], page=row[2])
                    position = origin | dict(passage_id=w.id, text_sha256=row[3])
                    call["evidence"][i] = evidence._window(
                        app, w.model_copy(update=origin), [], [position]
                    )


def _external(app, source):
    page = next((p for p in app.case.scene.pages if p.url == source["url"]), None)
    verified = bool(
        page
        and source["provider"] == "web"
        and source["version"] == evidence._sha(page.summary[:2000])
        and source["quote"] in page.summary[:2000]
    )
    return dict(
        kind="summary",
        ref=page.ref if page else None,
        revision=page.revision if page else None,
        version=source["version"],
        quote=source["quote"],
        verified=verified,
    )


def _delivery(app, run, output, visible):
    citations = []
    parts = {}
    for field in ("steps", "sections"):
        parts[field] = []
        for part in output.get(field, []):
            message = dict(sources=part["sources"], web_sources=[], file_sources=[])
            sources = list(evidence._citations(app, run, message, []))
            external = [_external(app, s) for s in part.get("external_sources", [])]
            citations.extend(sources + external)
            parts[field].append(
                evidence._only(part, "title", "text", "gap", "conflict", "unavailable")
                | dict(sources=sources, external_sources=external)
            )
    body = parts["steps"] or parts["sections"]
    return dict(
        answer="\n".join(item["text"] for item in body if item["text"]) or None,
        visible=visible,
        refs=sorted(_references(app.case)),
        citations=citations,
        files=[],
        effects=[],
        **parts,
    )


def _facts(app, node, run, submit, page, job):
    snap, history, phases = evidence._views(app, run)
    if (
        snap["turn_id"] != run
        or job["id"] != run
        or job["activity"] != app.case.scene.entry
        or job["editions"] != submit["editions"]
        or job["session_id"] != app.session_id
        or job["workflow_state"] != page["state"]
        or job["prompt"] != node.prompt.strip()
        or job["tools"] != submit["tools"]
        or job["output"] != snap["artifact"]
        or (snap["artifact_revision"] and snap["artifact_revision"] != job["revision"])
    ):
        raise ValueError("unmatched workflow views")
    events = _events(app.journal, app.key)
    purpose = "verify" if app.key.role == "probe" else "answer"
    grant = grant_for(app.effective, app.profile, app.key.role, purpose)
    current = {m["id"]: m["version"] for m in evidence._get(app, "materials")}
    visible = (
        grant.enabled
        and _references(app.case) <= grant.refs
        and submit["editions"].items() <= current.items()
    )
    output = job["output"] if visible else {}
    plans = _plans(app, job) if visible else []
    calls = history["calls"]
    sent, responses, blocked, unknown = evidence._transport(
        app, submit["request_id"], run, calls, events, visible, [], history["evidence"]
    )
    if visible and sent:
        _resolve_windows(app, sent, events, submit["editions"])
    product = dict(
        skip_reason=next(
            (b["reason"] for b in blocked if b["reason"] == "evaluation_model_limit"), None
        ),
        timed_out=any(b["reason"] == "evaluation_deadline" for b in blocked)
        or "workflow:command:cancel" in events
        or any(v["timed_out"] for k, v in events.items() if k.startswith("workflow:progress:")),
        entry=job["activity"],
        engine=page["engine_version"],
        state=page["state"],
        reason=page["reason"],
        phase=snap["phase"],
        revision=snap["revision"],
        artifact_revision=snap["artifact_revision"],
        allowed_actions=snap["allowed_actions"],
        events=phases,
        calls=calls,
        actions=[],
        commands=[
            v
            | dict(status="accepted" if "workflow:accepted:" + v["action"] in events else "unknown")
            for k, v in events.items()
            if k.startswith("workflow:command:")
        ],
        blocked=blocked,
        unknown=unknown,
        plan=plans[-1] if plans else None,
        plan_history=plans,
        replans=len(plans) - 1 if plans and job["activity"] == "solve" else None,
        unresolved=output.get("unresolved"),
        task=output.get("task"),
    )
    facts = Facts(
        batch=app.journal.batch,
        key=app.key,
        request_id=submit["request_id"],
        session_id=app.session_id,
        run_id=run,
        node_id=node.node_id,
        help_kind=node.help_kind,
        submission=evidence._only(submit, "fingerprint", "tools", "editions"),
        sent=sent,
        responses=responses,
        tools=tuple(
            call | dict(tool=call["step"].split(".")[1])
            for call in calls
            if call["step"].startswith("external.")
        ),
        product=product,
        delivery=_delivery(app, run, output, visible) | _changes(app, submit),
        permissions=dict(
            granted=sorted(grant.refs),
            enabled=grant.enabled,
            changes=[v for k, v in events.items() if k.startswith("sandbox:restrict:")],
        ),
    )
    secret = (
        os.environ.get(app.profile.route(app.key.role).key_env or "", "")
        if app.journal.manifest.live
        else ""
    )
    return Facts.model_validate_json(
        _dump(evidence._safe(facts.model_dump(mode="json"), app.case, secret))
    )


def play(instance: Instance, case: Case, journal: Journal, key: Key) -> tuple[Facts, ...]:
    app = instance
    if (
        app.journal != journal
        or app.key != key
        or app.case != case
        or case.scene.entry not in ("solve", "research")
    ):
        raise ValueError("wrong workflow attempt")
    (node,) = case.user.nodes
    app.restrict(node.node_id, "enter")
    submit, run = _submit(app, node, _events(journal, key))
    page = _progress(app, run, submit)
    job = evidence._get(app, "activities/" + run)
    if _may_retry(app, node, page, job, submit):
        _command(app, page, "retry", job["revision"])
        page = _progress(app, run, submit)
        job = evidence._get(app, "activities/" + run)
    return (_facts(app, node, run, submit, page, job),)
