"""One local StudyRoute process per attempt. Only the selected model has a network route."""

import asyncio
import fcntl
import json
import os
import select
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi.responses import JSONResponse

from study_route.activities.chat_settings import NATIVE_COMPATIBILITY
from study_route.activities.chat_turn import ChatGateway
from study_route.activities.jobs import Request
from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.runtime import OpenAICompatibleModel
from study_route.agent.turn_gateway import ModelFailure
from study_route.agent.vision import Vision
from study_route.app import create_app
from study_route.db import DATABASE, default_data_dir
from study_route.legacy_names import LEGACY_ENV_PREFIX
from study_route.runtime import effects
from study_route.runtime.tool_budget import CHAT_LIMITS
from study_route.tracing.calls import CallKey

from . import fixtures, product_reader, web_snapshot
from .capabilities import native_issues
from .cases import Case, Key, Obj, _dump
from .journal import Journal, _private, deadline_expired
from .observations import CallContext
from .policy import grant_for
from .profile import Profile, _digest, require_current
from .routing import steps
from .transport import direct, guarded, offline_guarded

_MARKER = ".studyroute-attempt.json"
_TERMINAL = "phase NOT IN ('completed','failed','canceled')"


def _events(journal, key):
    return {event["event"]: event["value"] for event in journal.read(key)}


def _effective(case, events):
    for name, change in events.items():
        if name.startswith("sandbox:restrict:"):
            case = case.restrict(change["node_id"], change["phase"])
    return case


def _database(root):
    return closing(sqlite3.connect((root / DATABASE).as_uri() + "?mode=ro", uri=True))


def _references(case):
    # Conservative dependency union across the whole conversation, including derivatives.
    s = case.scene
    refs = {m.ref for m in s.materials if m.access == "selected"}
    refs.update(f.ref for f in s.files if f.scope == "workspace")
    if s.memory_enabled:
        refs.update(m.ref for m in s.memories if m.scope != "other")
    if s.web_enabled:
        refs.update(p.ref for p in s.pages)
    return frozenset(refs)


def chat_submission(session, request, prompt, memory, effort):
    body = dict(
        activity="chat",
        session_id=session,
        request_id=request,
        prompt=prompt,
        tools=["materials"],
        material_ids=[],
        editions={},
    )
    if not memory:
        body["memory"] = False
    if effort:
        body["reasoning_effort"] = effort
    return body


def _chat_intent(journal, key, case, data, events, request, *, body=None, spec=None, turn=None):
    """Bind the incoming POST and the projected worker spec to one frozen dialogue node."""
    # Standalone offline product tests and the browser use their own request ids.
    # Every batch dialogue (including a fixed rehearsal) goes through the live checks.
    if not journal.manifest.live and "dialogue:clock" not in events:
        return None
    session = data["session_id"]
    submit = events.get(f"chat:submit:{request}", {})
    step = steps(case).get(submit.get("node_id"))
    node = step.node if step else None
    if case.revision == "v2":
        from .dialogue import expected_node

        if not node or node.node_id != expected_node(journal, key, case, events, session):
            return "authorization"
    if (
        not node
        or submit.get("session_id") != session
        or request != submit.get("request_id")
        or request != _digest([session, node.node_id])
    ):
        return "authorization"
    expected = chat_submission(
        session,
        request,
        node.prompt.strip(),
        case.scene.memory_enabled,
        journal.manifest.profile.route(key.role).reasoning_effort,
    )
    if submit.get("fingerprint") != _digest(expected):
        return "authorization"
    if body is not None and _digest(body) != submit["fingerprint"]:
        return "authorization"
    if spec is not None:
        # ActivityProjection.reserve binds the current project goal and fills defaults.
        projected = Request.model_validate(expected).model_copy(
            update={"objective_id": spec.get("objective_id")}
        )
        if (
            Request.model_validate(spec) != projected
            or events.get(f"chat:receipt:{request}", {}).get("run_id", turn) != turn
            or f"dialogue:halt:{turn}" in events
        ):
            return "authorization"
    end = events.get("dialogue:clock", {}).get("end")
    if type(end) not in (int, float):
        return "authorization"
    return None if time.time() < end else "evaluation_deadline"


def _block_call(journal, key, call_id, reason):
    journal.put(key, f"observation:{call_id}:blocked", {"reason": reason})
    raise ModelFailure(reason)


def workflow_expired(submit, now):
    # Older submissions only recorded an absolute deadline.
    return deadline_expired(submit["deadline"], submit.get("monotonic_deadline"), now=now)


def _workflow_limit(journal, key, events, request, call_id):
    # Native activities run independently of the polling client. Their own
    # teaching budget is larger; this evaluation also counts pre-restart calls.
    submit = events.get("workflow:submit")
    if not submit or submit["request_id"] != request:
        reason = "authorization"
    elif workflow_expired(submit, time.time()):
        reason = "evaluation_deadline"
    elif (
        sum(
            name.startswith("observation:")
            and name.endswith(":dispatch")
            and value["request_id"] == request
            for name, value in events.items()
        )
        >= journal.manifest.limits.max_model_calls
    ):
        reason = "evaluation_model_limit"
    else:
        return
    _block_call(journal, key, call_id, reason)


def _context(journal, key, case, root, data):
    # before_send in the product commits this unique claim before HTTPX can call us.
    with _database(root) as db:
        row = product_reader.active_send(db, data["project_id"], case.scene.entry)
    if not row:
        raise ModelFailure("evaluation_ambiguous_call")
    request, step, turn, editions, raw, generation, attempt, cap, task, revision = row
    identity = CallKey(turn, step, generation, attempt)
    call_id = _digest(asdict(identity))
    spec = json.loads(raw)
    memory = spec.get("memory", True)
    events = _events(journal, key)
    effective = _effective(case, events)
    purpose = "verify" if key.role == "probe" else "answer"
    grant = grant_for(effective, journal.manifest.profile, key.role, purpose)
    refs = _references(case)
    selected = {
        (m["material_id"], m["version"]) for ref, m in data["materials"].items() if ref in refs
    }
    # Validate the actual frozen scope even when an HTTP client deviates from the card.
    frozen = json.loads(editions)
    if not set(frozen.items()) <= selected or (
        case.scene.entry == "chat" and memory and not case.scene.memory_enabled
    ):
        grant = replace(grant, enabled=False)
    monotonic_deadline = None
    if case.scene.entry == "chat":
        if reason := _chat_intent(journal, key, case, data, events, request, spec=spec, turn=turn):
            _block_call(journal, key, call_id, reason)
        deadline = events.get("dialogue:clock", {}).get("end")
    else:
        _workflow_limit(journal, key, events, request, call_id)
        deadline = events["workflow:submit"]["deadline"]
        monotonic_deadline = events["workflow:submit"].get("monotonic_deadline")
    if (
        case.scene.entry == "chat"
        and case.scene.fault == "before_answer"
        and step.startswith(("plan.", "answer."))
        and grant.enabled
        and refs <= grant.refs
        and "sandbox:before_answer" not in events
    ):
        # This is the transport boundary. No request has been sent or billed.
        with _database(root) as db:
            saved = [
                r
                for r in effects.receipts(db, turn, local_only=True) or ()
                if r.get("file_id") and r.get("operation") in {"create", "append", "overwrite"}
            ]
        if saved:
            journal.put(key, f"observation:{call_id}:blocked", {"reason": "before_answer"})
            journal.put(
                key,
                "sandbox:before_answer",
                dict(call_id=call_id, run_id=turn, effect_ids=[r["effect_id"] for r in saved]),
            )
            raise ModelFailure("evaluation_before_answer")
    return CallContext(
        key,
        key.role,
        case.scene.entry,
        call_id,
        refs,
        grant,
        effective=effective,
        request_id=request,
        step_id=step,
        deadline=deadline,
        monotonic_deadline=monotonic_deadline,
        call_key=identity,
        max_tokens=cap,
        task_id=task,
        goal_revision=revision,
        editions=frozen,
    )


_allowed = ContextVar("registered_model", default=False)


class _ModelOnly(httpx.BaseTransport):
    def __init__(self, transport):
        self.transport = transport

    def handle_request(self, request):
        token = _allowed.set(True)
        try:
            return self.transport.handle_request(request)
        finally:
            _allowed.reset(token)

    def close(self):
        self.transport.close()


def _worker_reply(listener, connection, destination):
    # asyncio uses sendmsg to flush buffered HTTP responses. Never allow a new
    # destination or treat a client connection to a loopback model as a reply.
    if listener is None or destination is not None:
        return False
    try:
        local = listener.getsockname()
        return (
            listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
            and local[0] == "127.0.0.1"
            and connection.family == socket.AF_INET
            and connection.type == socket.SOCK_STREAM
            and connection.getsockopt(socket.SOL_SOCKET, socket.SO_PROTOCOL) == socket.IPPROTO_TCP
            and connection.getsockname() == local
            and connection.getpeername()[0] == "127.0.0.1"
        )
    except OSError:
        return False


def _limit_egress(endpoint, listener=None):
    """Child-only. Deny DNS and connections outside the synchronous guarded transport."""
    addr = urlsplit(endpoint)
    target = (addr.hostname, addr.port or (443 if addr.scheme == "https" else 80))
    resolved = set()
    resolve = socket.getaddrinfo

    def lookup(host, port, *args, **kw):
        if not _allowed.get() or (host, port) != target:
            raise PermissionError("unregistered resolution")
        answers = resolve(host, port, *args, **kw)
        resolved.update(row[4][:2] for row in answers)
        return answers

    def audit(event, args):
        if event == "socket.sendmsg" and _worker_reply(listener, *args):
            return
        if event == "socket.getaddrinfo" and _allowed.get() and args[:2] == target:
            return
        if event == "socket.connect" and _allowed.get() and args[1][:2] in resolved:
            return
        if event in {
            "socket.getaddrinfo",
            "socket.gethostbyname",
            "socket.gethostbyaddr",
            "socket.getnameinfo",
            "socket.connect",
            "socket.sendto",
            "socket.sendmsg",
            "subprocess.Popen",
            "os.system",
            "os.exec",
            "os.posix_spawn",
        }:
            raise PermissionError("unregistered traffic")

    socket.getaddrinfo = lookup
    sys.addaudithook(audit)


def _validate(journal, key, case, profile, fixed_endpoint):
    require_current(journal.manifest)
    if (
        journal != Journal.open(journal.directory.parent, journal.batch)
        or profile != journal.manifest.profile
        or key.case_id != case.case_id
        or key.revision != case.revision
        or not any(c.card == _digest(case.model_dump(mode="json")) for c in journal.manifest.cards)
    ):
        raise ValueError("attempt outside frozen batch")
    journal.read(key)
    route = profile.route(key.role)
    if not route.model or not route.endpoint:
        raise ValueError("missing evaluation model")
    if case.scene.entry == "chat" and native_issues(route, fixed=profile.mode == "offline"):
        raise ValueError("incompatible native route")
    if profile.mode == "offline":
        if not fixed_endpoint:
            raise ValueError("explicit fixed model required")
        # Reuse the transport's sole accepted endpoint grammar before creating any files.
        offline_guarded(fixed_endpoint, journal, profile, case, lambda: None).close()
    elif (
        fixed_endpoint is not None
        or not route.key_env
        or route.key_env.startswith((LEGACY_ENV_PREFIX, "PYTHON", "LD_", "STUDYROUTE_"))
        or route.key_env in {"HOME", "PATH", "LANG", "TMPDIR"}
        or not os.getenv(route.key_env)
    ):
        raise ValueError("invalid live model configuration")
    root = journal.directory / ("attempt-" + _digest(asdict(key)))
    if default_data_dir().absolute().is_relative_to(root):
        raise ValueError("unsafe instance root")
    return root


def _check_tree(root):
    _private(root, directory=True)
    for path in root.rglob("*"):
        info = path.lstat()
        if info.st_uid != os.getuid() or not (
            stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        ):
            raise ValueError("unsafe instance contents")


def _restore(root, journal, key, endpoint):
    _check_tree(root)
    marker = root / _MARKER
    _private(marker)
    _private(root / DATABASE)
    data = json.loads(marker.read_text(encoding="utf8"))
    identity = {"digest": _digest([journal.manifest.fingerprint, asdict(key), endpoint, data])}
    if _events(journal, key).get("sandbox:created") != identity:
        raise ValueError("changed instance identity")
    return data


def _disabled_voice(*args, **kwargs):
    raise PermissionError("voice unavailable in evaluation")


async def _drain(root):
    # HTTP admission has stopped. Give the existing worker a short window to
    # publish an accepted step before its normal lifespan shuts down. Never
    # advance a lease or change a turn, even when a worker is stuck.
    end = time.monotonic() + 3
    with suppress(sqlite3.Error), _database(root) as db:
        db.execute("PRAGMA busy_timeout=50")
        while (
            time.monotonic() < end
            and db.execute(
                "SELECT 1 FROM runtime_turns WHERE phase IN ('queued','running') LIMIT 1"
            ).fetchone()
        ):
            await asyncio.sleep(0.04)


def _search_obstacle(gateway, journal, key, fault, pages):
    """Replace only this instance's local reader. The product owns receipts and limits."""
    from types import SimpleNamespace

    from study_route.tools.searches import chat_tool_catalog

    from .variants import fault_once

    catalog = chat_tool_catalog(gateway, None, web_transport=pages)
    original = catalog.get("search_materials")

    def search(bound, execution):
        step = f"{execution.tid}:{bound.slot}"

        def local(slot, lookup):
            def attempt(db, pid, editions):
                if fault_once(journal, key, step, fault):
                    return []
                return lookup(db, pid, editions)

            return execution.local(slot, attempt)

        # The original reader still binds only this slot's checkpoint, including
        # all hits after the fault. Neither the adapter nor the model mints refs.
        reader = SimpleNamespace(local=local, checkpoint=execution.checkpoint)
        result = original.execute(bound, reader)
        receipt = _events(journal, key).get("resilience:search", {})
        if receipt.get("step") == step and fault == "timeout":
            return replace(result, information={"status": "timeout"})
        return result

    def project(bound, result):
        fact = original.project(bound, result)
        if result.information == {"status": "timeout"}:
            return replace(fact, data=fact.data | {"status": "timeout"})
        return fact

    definitions = tuple(
        replace(d, execute=search, project=project) if d is original else d
        for d in catalog.definitions
    )
    return replace(
        gateway,
        tool_catalog=replace(catalog, definitions=definitions),
    )


def _application(root, journal, key, case, data, endpoint, owner_fd):
    profile = journal.manifest.profile
    route = profile.route(key.role)

    def owner_alive():
        # The driver never writes data. Readability means EOF, even if the
        # event loop has not yet delivered the shutdown notification.
        return not select.select([owner_fd], [], [], 0)[0]

    def context():
        return _context(journal, key, case, root, data)

    transport = (
        offline_guarded(endpoint, journal, profile, case, context)
        if endpoint
        else guarded(
            direct(profile.model_proxy), journal, profile, case, context, owner_alive=owner_alive
        )
    )
    pid = data["project_id"]
    options = dict(
        base_url=endpoint or route.endpoint,
        model=route.model,
        api_key="" if endpoint else os.environ[route.key_env],
        transport=_ModelOnly(transport),
    )
    entry = case.scene.entry
    editions = {
        m["material_id"]: m["version"]
        for m in data["materials"].values()
        if m["access"] == "selected"
    }

    def permits(name, project_id, req, pinned):
        return (
            name == entry
            and project_id == pid
            and req.session_id == data["session_id"]
            and req.prompt == case.user.nodes[0].prompt.strip()
            and not req.attachment_ids
            and not req.question_id
            and pinned == editions == req.editions
            and set(req.material_ids) == set(editions)
        )

    model = ChatModelGateway(enabled=True, **options) if entry == "chat" else ChatModelGateway()
    if entry == "chat" and endpoint:
        # _validate and offline_guarded have pinned the manifest and loopback
        # endpoint. This process handles only this single synthetic attempt.
        NATIVE_COMPATIBILITY[(model.route_id, model.model, model.config_revision)] = frozenset(
            {"parallel_tool_calls"}
        )
    tutor = (
        OpenAICompatibleModel(**options)
        if entry != "chat"
        else OpenAICompatibleModel(base_url="", model="")
    )
    gateway = ChatGateway(
        model=model,
        stage_output_tokens=min(CHAT_LIMITS.stage_output_tokens, route.bounds.output)
        if route.bounds
        else CHAT_LIMITS.stage_output_tokens,
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset(editions)},
        vision=Vision(root, False, None),
    )
    sources, pages = web_snapshot.sources(case)
    if entry == "research" and "web" in sources:
        # Research pins the lookup provider itself across retries and restarts.
        sources["web"].route_id = "snapshot:" + _digest(
            [p.model_dump(mode="json") for p in case.scene.pages]
        )
    if case.scene.fault in ("timeout", "empty"):
        gateway = _search_obstacle(gateway, journal, key, case.scene.fault, pages)
    app = create_app(
        root,
        model=tutor,
        runtime_v2=True,
        enabled_activities={entry},
        solve_v2=entry == "solve",
        research_v2=entry == "research",
        activity_permits=permits,
        chat_gateway=gateway,
        research_sources=sources,
        chat_web_transport=pages,
        voice_renderer=_disabled_voice,
    )
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def finish_accepted(application):
        async with lifespan(application) as state:
            yield state
            await _drain(root)

    app.router.lifespan_context = finish_accepted
    admission = asyncio.Lock()

    @app.middleware("http")
    async def serial(request, call_next):
        if not owner_alive():
            return JSONResponse({}, status_code=503)
        path = request.url.path.rstrip("/")
        if request.method == "POST" and path.endswith(("/runs/activity", "/activities", "/turns")):
            if path != f"/api/projects/{pid}/runs/activity":
                return JSONResponse({}, status_code=403)
            try:
                body = await request.json()
            except ValueError:
                return JSONResponse({}, status_code=422)
            if (
                not isinstance(body, dict)
                or body.get("activity") != case.scene.entry
                or (case.scene.entry == "chat" and body.get("session_id") != data["session_id"])
            ):
                return JSONResponse({}, status_code=403)
            if entry == "chat":
                events = _events(journal, key)
                if _chat_intent(
                    journal, key, case, data, events, body.get("request_id"), body=body
                ):
                    return JSONResponse({}, status_code=403)
            else:
                # Only the driver can register a native attempt. Bind every
                # submitted field before the product can start its own worker.
                submit = _events(journal, key).get("workflow:submit")
                if (
                    not submit
                    or body.get("request_id") != submit["request_id"]
                    or body.get("tools") != submit["tools"]
                    or _digest(body) != submit["fingerprint"]
                ):
                    return JSONResponse({}, status_code=403)
            async with admission:
                if not owner_alive():
                    return JSONResponse({}, status_code=503)
                with _database(root) as db:
                    if db.execute("SELECT 1 FROM runtime_turns WHERE " + _TERMINAL).fetchone():
                        return JSONResponse({}, status_code=409)
                return await call_next(request)
        return await call_next(request)

    return app


async def _run_server(server, sock, owner_fd):
    """The driver is the only pipe writer. EOF also arrives on abrupt driver death."""
    loop = asyncio.get_running_loop()

    def stop():
        loop.remove_reader(owner_fd)
        server.should_exit = True

    loop.add_reader(owner_fd, stop)
    try:
        await server.serve(sockets=[sock])
    finally:
        loop.remove_reader(owner_fd)
        os.close(owner_fd)


def _serve():
    os.umask(0o077)
    start = json.load(sys.stdin)
    key = Key(**start["key"])
    case = Case.model_validate_json(_dump(start["case"]))
    journal = Journal.open(Path(os.environ["STUDYROUTE_EVAL_HOME"]), start["batch"])
    profile = journal.manifest.profile
    endpoint = start["fixed_endpoint"]
    root = _validate(journal, key, case, profile, endpoint)
    with socket.socket() as sock:
        # With a tunnel, only the pinned local proxy is a socket destination.
        # _Guard still requires the exact remote model URL before every send.
        _limit_egress(endpoint or profile.model_proxy or profile.route(key.role).endpoint, sock)
        if start["reopen"]:
            data = _restore(root, journal, key, endpoint)
        else:
            if endpoint:
                journal.put(key, "sandbox:loopback", dict(endpoint=endpoint))
            data = fixtures.seed(root, case)
            (root / _MARKER).write_text(_dump(data), encoding="utf8")
            journal.put(
                key,
                "sandbox:created",
                {"digest": _digest([journal.manifest.fingerprint, asdict(key), endpoint, data])},
            )
        app = _application(root, journal, key, case, data, endpoint, start["owner_fd"])
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                access_log=False,
                log_level="critical",
                ws="none",
                proxy_headers=False,
                lifespan="on",
                timeout_graceful_shutdown=8,
            )
        )
        print(sock.getsockname()[1], flush=True)
        asyncio.run(_run_server(server, sock, start["owner_fd"]))


class _Loopback(httpx.HTTPTransport):
    def __init__(self, base_url):
        super().__init__(trust_env=False, retries=0)
        self.origin = httpx.URL(base_url)

    def handle_request(self, request):
        if (
            request.url.scheme != self.origin.scheme
            or request.url.netloc != self.origin.netloc
            or request.url.userinfo
            or request.headers["host"] != self.origin.netloc.decode()
            or request.extensions.keys() - {"timeout"}
        ):
            raise ValueError("outside evaluation instance")
        return super().handle_request(request)


@dataclass
class Instance:
    client: httpx.Client
    base_url: str
    root: Path
    case: Case
    profile: Profile
    journal: Journal
    key: Key
    project_id: str
    other_project_id: str
    session_id: str
    materials: Obj
    libraries: Obj
    files: Obj
    memories: Obj
    fixed_endpoint: str | None = None
    _release: bool = False

    @property
    def effective(self):
        return _effective(self.case, _events(self.journal, self.key))

    def restrict(self, node_id, phase):
        """Tighten evaluation permissions. The driver separately revokes product grants."""
        changed = self.effective.restrict(node_id, phase)
        self.journal.put(
            self.key, f"sandbox:restrict:{node_id}:{phase}", dict(node_id=node_id, phase=phase)
        )
        return changed

    def reconciled(self):
        """Driver opts in only after collecting evidence and finishing diagnosis."""
        self._release = True


def receipts_complete(events: Obj) -> bool:
    """Consult durable receipts, even when no worker remains in this process."""
    for name in events:
        if (
            name.startswith("chat:submit:")
            and name.replace("chat:submit:", "chat:receipt:", 1) not in events
        ):
            return False
        if name.startswith("chat:command:") and "chat:result:" + name not in events:
            return False
        if (
            name.startswith("dialogue:replay:")
            and name.replace("dialogue:replay:", "dialogue:replay_result:", 1) not in events
        ):
            return False
    if "workflow:submit" in events and "workflow:receipt" not in events:
        return False
    if any(
        k.startswith("workflow:command:") and "workflow:accepted:" + v["action"] not in events
        for k, v in events.items()
    ):
        return False
    return True


def _settled(app):
    if not receipts_complete(_events(app.journal, app.key)):
        return False
    snapshot = app.journal.snapshot()
    if snapshot["paused"] or any(
        snapshot["calls"][c]["key"] in (None, asdict(app.key)) for c in snapshot["pending"]
    ):
        return False
    with _database(app.root) as db:
        return not (
            db.execute("SELECT 1 FROM runtime_turns WHERE " + _TERMINAL).fetchone()
            or db.execute(
                "SELECT 1 FROM runtime_calls WHERE state IN ('sent','unknown','prepared')"
            ).fetchone()
        )


@contextmanager
def _worker(journal, key, case, profile, endpoint, reopen, lock_fd):
    env = {
        "LANG": "C.UTF-8",
        "STUDYROUTE_EVAL_HOME": str(journal.directory.parent),
        "PATH": "/usr/bin:/bin",
    }
    if profile.mode == "live":
        name = profile.route(key.role).key_env
        env[name] = os.environ[name]
    reader, writer = os.pipe()
    with (
        os.fdopen(reader, "rb") as service_end,
        os.fdopen(writer, "wb") as owner,
        TemporaryDirectory(dir=journal.directory) as scratch,
        subprocess.Popen(
            [sys.executable, "-m", "evals.sandbox"],
            env=env | dict(HOME=scratch, TMPDIR=scratch),
            cwd=Path(__file__).resolve().parents[1],
            # Keep the same flock until both processes exit, including a graceful drain.
            pass_fds=(lock_fd, reader),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        ) as child,
    ):
        service_end.close()
        try:
            json.dump(
                dict(
                    owner_fd=reader,
                    batch=journal.batch,
                    key=asdict(key),
                    case=case.model_dump(mode="json"),
                    fixed_endpoint=endpoint,
                    reopen=reopen,
                ),
                child.stdin,
            )
            child.stdin.close()
            if not select.select([child.stdout], [], [], 60)[0]:
                raise TimeoutError("instance startup")
            port = child.stdout.readline().strip()
            if not port.isdigit():
                raise ValueError("instance startup failed")
            yield "http://127.0.0.1:" + port
        finally:
            owner.close()
            try:
                # HTTP shutdown (8s), pending publication (3s), worker join and process exit.
                child.wait(timeout=14)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise RuntimeError("instance shutdown timed out") from None


def _ensure_web(client):
    """Complete first-use setup once. A later settings revision is not consent."""
    route = "/api/chat-settings"
    current = client.get(route).raise_for_status().json()
    if current["revision"] == 0 and current["web_mode"] == "off":
        current = (
            client.put(route, json={"web_mode": "public", "revision": 0}).raise_for_status().json()
        )
    if current["revision"] != 1 or current["web_mode"] != "public":
        raise ValueError("unexpected evaluation web settings")


@contextmanager
def instance(
    journal: Journal,
    key: Key,
    case: Case,
    profile: Profile,
    *,
    reopen: bool = False,
    fixed_endpoint: str | None = None,
):
    root = _validate(journal, key, case, profile, fixed_endpoint)
    lock = root.with_suffix(".lock")
    with os.fdopen(os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as file:
        _private(lock)
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("attempt is already running") from None
        if reopen:
            if not root.is_dir():
                raise ValueError("missing instance")
            _restore(root, journal, key, fixed_endpoint)
            if fixed_endpoint:
                try:
                    with socket.create_connection(
                        ("127.0.0.1", urlsplit(fixed_endpoint).port), timeout=1
                    ):
                        pass
                except OSError:
                    raise ValueError("fixed model unavailable on original route") from None
        elif "sandbox:created" in _events(journal, key) or root.is_symlink() or root.exists():
            raise ValueError("instance already created")
        with _worker(journal, key, case, profile, fixed_endpoint, reopen, file.fileno()) as base:
            data = _restore(root, journal, key, fixed_endpoint)
            with httpx.Client(
                base_url=base,
                transport=_Loopback(base),
                trust_env=False,
                follow_redirects=False,
                timeout=15,
            ) as client:
                client.get("/api/status").raise_for_status()
                if (
                    case.scene.entry == "chat"
                    and case.scene.web_enabled
                    and not any(name.startswith("chat:submit:") for name in _events(journal, key))
                ):
                    _ensure_web(client)
                app = Instance(
                    client,
                    base,
                    root,
                    case,
                    profile,
                    journal,
                    key,
                    fixed_endpoint=fixed_endpoint,
                    **data,
                )
                yield app
        if app._release:
            _release_locked(app)


@contextmanager
def stopped(journal, key, case, endpoint):
    """Recover the original stopped instance under its worker lock without starting I/O."""
    root = _validate(journal, key, case, journal.manifest.profile, endpoint)
    path = root.with_suffix(".lock")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as lock:
        _private(path)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        data = _restore(root, journal, key, endpoint)
        client = httpx.Client(trust_env=False)
        client.close()
        yield Instance(
            client,
            "",
            root,
            case,
            journal.manifest.profile,
            journal,
            key,
            fixed_endpoint=endpoint,
            **data,
        )


def _release_locked(app):
    data = _restore(app.root, app.journal, app.key, app.fixed_endpoint)
    if any(getattr(app, name) != value for name, value in data.items()):
        raise ValueError("changed instance identity")
    if not _settled(app):
        return False
    shutil.rmtree(app.root)
    return True


def cleanup(app: Instance) -> bool:
    """Recheck a stopped attempt under its original lock, without restarting a worker."""
    j = app.journal
    if not app.client.is_closed or app.root != _validate(
        j, app.key, app.case, app.profile, app.fixed_endpoint
    ):
        raise ValueError("not a stopped batch instance")
    path = app.root.with_suffix(".lock")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as lock:
        _private(path)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        snapshot = j.snapshot()
        if snapshot["pending"] or snapshot["paused"]:
            return False
        return _release_locked(app)


if __name__ == "__main__":
    _serve()
