"""Local console tickets. Only a fresh, authorized categorical projection can leave here."""

import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from uuid import uuid4

from study_route.activities import chat_visibility, tool_scope
from study_route.activities.chat_turn import ChatGateway
from study_route.activities.runtime_bridge import ActivityProjection
from study_route.activities.trace_view import read_turn
from study_route.agent.vision import Vision
from study_route.db import default_data_dir
from study_route.runtime import effects, ledger
from study_route.runtime.gateway import GatewayCapability
from study_route.runtime.service import TurnService
from study_route.runtime.tool_budget import GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL
from study_route.tools.searches import chat_tool_catalog
from study_route.workspace_files import store as files

from .store import TraceStore, _digest, _encode, _private


def _requested_path(prompt, paths):
    """Require one complete path. A second possible mention makes intent ambiguous."""
    candidates = [path for path in paths if path in prompt]
    if len(candidates) != 1:
        return None
    (path,) = candidates
    left = r"""(?:^|[\s"'“‘《（(【「：:，,])(?:请?只?(?:覆写|覆盖|修改|更新))?"""
    right = r"""(?=$|[\s"'”’》）)】」。，,！？!?；;])"""
    return path if re.search(left + re.escape(path) + right, prompt) else None


def _selection(db, project, turn, model):
    """Compare only an unambiguous requested path with an actual overwrite of one of two peers."""
    receipts = effects.receipts(db, turn) or []
    if (
        len(receipts) != 1
        or receipts[0].get("area") != "file"
        or receipts[0]["operation"] != "overwrite"
    ):
        return "unknown", ()
    changed = receipts[0]
    scope = tool_scope.pin(db, project, turn, model.route_id)
    files.require_access(db, scope)
    # The newly written version is beyond the original visibility bound. Check
    # only its published locator; never open it or widen the frozen file grant.
    row = db.execute(
        """SELECT path FROM workspace_files WHERE project_id=? AND file_id=? AND version=?""",
        (project, changed["file_id"], changed["version"]),
    ).fetchone()
    if not row or row[0] != changed["target"]:
        raise ValueError("文件版本已变化")
    name = Path(row[0]).name
    cursor = None
    peers = []
    while True:
        page = files.list_files(db, scope, cursor=cursor)
        peers.extend(f for f in page.files if Path(f.path).name == name)
        if not (cursor := page.next_cursor):
            break
    if len(peers) != 1:
        return "unknown", ()
    peer = peers[0]
    prompt = db.execute("SELECT prompt FROM runtime_turns WHERE id=?", (turn,)).fetchone()[0]
    requested = _requested_path(prompt, (row[0], peer.path))
    if requested is None:
        return "unknown", ()
    return ("target" if requested == row[0] else "other"), (peer.file_id, peer.version, changed)


def _project(runtime, store, project, session, turn):
    with closing(runtime.open_db()) as db:
        db.execute("BEGIN")
        view = read_turn(
            db, runtime, store, project, session, turn, discard_invalid=not store.readonly
        )
        phase = view["delivery"].get("phase")
        if (
            view["status"] != "recorded"
            or phase not in {"completed", "failed", "canceled"}
            or any(e["state"] == "unknown" for e in view["events"])
        ):
            raise ValueError("本机追踪不可用")
        actions = [
            slot["step"].partition(".")[0]
            for slot in ledger.action_slots(db, turn)
            if slot["attempts"]
        ]
        model = runtime.capabilities["chat"].ports.model
        selected, binding = _selection(db, project, turn, model)
        scene = dict(actions=actions, phase=phase, selected=selected)
        proof = _digest([view, binding, scene])
    if not store.still_current(project, session, turn, view["events"]):
        raise ValueError("追踪已清除或过期")
    return scene, proof


def mark(runtime, store, project, session, turn):
    scene, proof = _project(runtime, store, project, session, turn)
    route = runtime.capabilities["chat"].ports.model.route_id
    if not re.fullmatch("[0-9a-f]{64}", route):
        raise ValueError("不支持此接收方")
    ticket = uuid4().hex
    path = store.marker_path(ticket)
    if _project(runtime, store, project, session, turn) != (scene, proof):
        raise ValueError("当前权限已变化")
    store.issue(ticket, project, session, turn, route, proof, scene)
    return path.name


@dataclass(frozen=True)
class _Recipient:
    """Digest of an observed local recipient, with no client, credentials or dispatch method."""

    route_id: str
    enabled: bool = True


def _open(root):
    path = root / "zhibu.sqlite3"
    if (
        path.resolve() != path
        or not path.is_file()
        or any(Path(str(path) + suffix).is_symlink() for suffix in ("-wal", "-shm", "-journal"))
    ):
        raise ValueError("本机工作区不可用")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return db


def _reader(store, ticket):
    # Only the installed product database identifies the current project and
    # recipient. Visible history still has to pass the ordinary gateway checks.
    with closing(_open(store.root)) as db:
        row = db.execute(
            """SELECT a.project_id, json_extract(a.spec,'$.session_id') FROM activity_runs a
            JOIN chat_recipients r ON a.project_id=r.project_id AND r.enabled=1 WHERE a.id=?""",
            (ticket["turn"],),
        ).fetchone()
        if not row or _digest(list(row)) != ticket["scope"]:
            raise ValueError("本机授权已失效")
        project, session = row
        protocol = (
            NATIVE_TOOL_PROTOCOL
            if db.execute(
                "SELECT 1 FROM agent_task_turns WHERE turn_id=?", (ticket["turn"],)
            ).fetchone()
            else GENERAL_TOOL_PROTOCOL
        )
    gateway = ChatGateway(
        allowed_projects=frozenset({project}),
        model=_Recipient(ticket["route"]),
        vision=Vision(store.root, False, None),
    )
    gateway = replace(
        gateway,
        tool_protocol_version=protocol,
        tool_catalog=chat_tool_catalog(gateway, None, protocol=protocol),
    )
    chat = GatewayCapability(gateway, version=2)
    runtime = TurnService(
        partial(_open, store.root),
        ActivityProjection(chat_gateway=gateway),
        {"chat": chat},
        accepting=False,
        lease_seconds=1,
        public_readers={
            "chat": partial(
                chat_visibility.runtime_visibility,
                chat_gateway=gateway,
                gateway_version=chat.version,
            )
        },
    )
    return runtime, project, session


def _store():
    if os.getenv("ZHIBU_SHARED_DEMO") == "1":
        raise ValueError("演示环境不能标记会话")
    return TraceStore(default_data_dir(), readonly=True)


def read_marker(file: Path):
    store = _store()
    match = re.fullmatch(r"marker-([0-9a-f]{32})\.json", file.name)
    if not match:
        raise ValueError("无效标记")
    path = store.marker_path(match[1])
    if file not in (path, Path(path.name)) or path.resolve() != path:
        raise ValueError("标记必须来自本机追踪目录")
    _private(path, False)
    if path.stat().st_size > 4096:
        raise ValueError("标记过大")
    text = path.read_text(encoding="utf-8")
    marker = json.loads(text)
    if (
        not isinstance(marker, dict)
        or _encode(marker) != text
        or set(marker) != {"ticket", "actions", "phase", "selected"}
        or marker["ticket"] != match[1]
        or marker["selected"] not in ("other", "target", "unknown")
        or marker["phase"] not in ("completed", "failed", "canceled")
        or not isinstance(marker["actions"], list)
        or any(not isinstance(a, str) or a not in ledger.ACTION_CHANNELS for a in marker["actions"])
    ):
        raise ValueError("标记已改变")
    return marker


def authorized_scene(marker):
    store = _store()
    ticket = store.ticket(marker["ticket"])
    runtime, project, session = _reader(store, ticket)
    scene, proof = _project(runtime, store, project, session, ticket["turn"])
    if (
        proof != ticket["proof"]
        or marker != scene | {"ticket": ticket["ticket"]}
        # A concurrent revocation may commit while looking up the twin.
        # Reopen the business snapshot before releasing any projection.
        or (scene, proof) != _project(runtime, store, project, session, ticket["turn"])
        or ticket != store.ticket(marker["ticket"])
    ):
        raise ValueError("标记、权限或内容已改变")
    return scene
