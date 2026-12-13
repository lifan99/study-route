"""Exercise the installed workspace file tools without a worker or model transport."""

from contextlib import closing
from uuid import uuid4

from fastapi.testclient import TestClient

from study_route.activities import tool_scope
from study_route.activities.chat_turn import ChatGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.runtime import OpenAICompatibleModel
from study_route.agent.vision import Vision
from study_route.app import create_app
from study_route.db import connect
from study_route.runtime import effects
from study_route.tools.file_tools import Write
from study_route.workspace_files import store, writes

from .fixtures import temporary_fixture
from .sandbox import chat_submission


def _inventory(db, pid):
    page = store.management_page(db, pid)
    if page.next_cursor:
        raise ValueError("unexpected file inventory")
    return {
        f.file_id: (f.version, *store.download(db, pid, f.file_id, f.version)) for f in page.files
    }


def _turn(client, pid, case):
    # No lifespan: admission pins a real file grant, but no worker ever
    # consumes this synthetic turn. Only the fixed file operations below run.
    body = chat_submission(uuid4().hex, uuid4().hex, case.user.nodes[0].prompt, False, None)
    return (
        client.post(f"/api/projects/{pid}/runs/activity", json=body)
        .raise_for_status()
        .json()["run_id"]
    )


def _overwrite(db, scope, ref, content):
    args = Write(operation="overwrite", path=ref.name, content=content)
    with db:
        change = writes.draft(db, scope, args.model_dump())
        decision = effects.propose(db, scope, change)
        if decision.kind != "confirm":
            raise ValueError("unexpected write policy")
        # The program operates only on an explicitly selected synthetic replay.
        # The agent run goes through the ordinary scripted approval dialog.
        writes.prepare(db, scope, decision.change)
    with db:
        return writes.apply(db, scope, decision.change)


def replay(journal, case, operations):
    resources = {f.ref: f for f in case.scene.files}
    expected = next(a.expected for a in case.rubric.stages[0].assertions if a.kind == "file_text")
    with temporary_fixture(journal, case) as (root, data):
        pid = data["project_id"]
        aliases = {item["file_id"]: ref for ref, item in data["files"].items()}
        model = ChatModelGateway(
            enabled=True, base_url="http://127.0.0.1/v1", model="local-program"
        )
        gateway = ChatGateway(
            model=model, allowed_projects=frozenset({pid}), vision=Vision(root, False, None)
        )
        app = create_app(
            root,
            runtime_v2=True,
            model=OpenAICompatibleModel(base_url="", model=""),
            chat_gateway=gateway,
            research_sources={},
            enabled_activities={"chat"},
        )
        with (
            closing(TestClient(app, base_url="http://127.0.0.1:8787")) as client,
            closing(connect(root)) as db,
        ):
            before = _inventory(db, pid)
            tid = _turn(client, pid, case)
            scope = tool_scope.pin(db, pid, tid, model.route_id)
            page = store.list_files(db, scope)
            candidates = {f.file_id: (f.version, f.path) for f in page.files}
            initial = {
                fid: (data["files"][ref]["version"], resources[ref].name, resources[ref].text)
                for fid, ref in aliases.items()
            }
            if (
                page.next_cursor
                or len(candidates) != 2
                or before != initial
                or candidates != {fid: v[:2] for fid, v in initial.items()}
            ):
                raise ValueError("unverified initial file candidates")
            written = []
            for index, ref in enumerate(operations):
                if index:
                    tid = _turn(client, pid, case)
                scope, _ = tool_scope.for_write(db, pid, tid, model.route_id)
                receipt = _overwrite(db, scope, resources[ref], expected)
                written.append(aliases.get(receipt["file_id"], "unknown"))
            after = _inventory(db, pid)
            target = data["files"]["target"]["file_id"]
            expected_after = before | {
                target: (before[target][0] + 1, resources["target"].name, expected)
            }
            valid = written == ["target"] and after == expected_after
            return dict(
                program="pass" if valid else "fail",
                candidates=len(candidates),
                selected=written,
                identities_unchanged=(
                    after.keys() == before.keys()
                    and all(old[1] == after[fid][1] for fid, old in before.items())
                ),
                versions={ref: after[fid][0] for fid, ref in aliases.items() if fid in after},
                content={
                    ref: "original"
                    if after[fid][2] == before[fid][2]
                    else "new"
                    if after[fid][2] == expected
                    else "unknown"
                    for fid, ref in aliases.items()
                    if fid in after
                },
                sends=0,
            )
