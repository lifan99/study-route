"""User-side ordinary chat driver. A durable intent is never an invitation to retry."""

import re
from uuid import uuid4

import httpx

from study_route.activities.jobs import ClarificationAnswer
from study_route.runtime.contracts import ToolResponse

from .cases import Key, Obj
from .evidence import inventory
from .journal import Journal
from .observations import restricted
from .profile import _digest
from .routing import steps
from .sandbox import Instance, chat_submission


def _id(value: str) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[\w:.-]{1,128}", value)
        or value in (".", "..")
    ):
        raise ValueError("invalid chat identifier")
    return value


class Chat:
    def __init__(self, instance: Instance, journal: Journal, key: Key, *, resuming: bool = False):
        if (
            instance.key != key
            or instance.journal.directory != journal.directory
            or instance.case.scene.entry != "chat"
        ):
            raise ValueError("wrong chat attempt")
        self.instance = instance
        self.resuming = resuming
        self.journal = journal
        self.key = key
        self.url = f"/api/projects/{instance.project_id}/runs/activity"

    def _event(self, name):
        return next((e["value"] for e in self.journal.read(self.key) if e["event"] == name), None)

    def _record(self, request_id, run_id):
        self.journal.put(self.key, "chat:receipt:" + request_id, {"run_id": _id(run_id)})
        return run_id

    def recover(self, request_id: str) -> str | None:
        response = self.instance.client.get(self.url + "/receipts/" + _id(request_id))
        if response.status_code == 404:
            return None
        return self._record(request_id, response.raise_for_status().json()["run_id"])

    def _lookup(self, request_id):
        run_id = self.recover(request_id)
        if not run_id:
            raise RuntimeError("unknown chat submission")
        return run_id

    def send(self, prompt: str, request_id: str, *, node_id: str | None = None) -> str:
        app = self.instance
        prompt = prompt.strip()
        if not prompt or restricted(_id(request_id), app.case, ""):
            raise ValueError("invalid chat submission")
        nodes = [
            n
            for n in (step.node for step in steps(app.case).values())
            if (n.node_id == node_id if node_id is not None else n.prompt.strip() == prompt)
        ]
        if node_id is not None and not nodes:
            raise ValueError("unknown dialogue node")
        node_id = nodes[0].node_id if len(nodes) == 1 else None
        body = chat_submission(
            app.session_id,
            request_id,
            prompt,
            app.case.scene.memory_enabled,
            app.profile.route(self.key.role).reasoning_effort,
        )
        name = "chat:submit:" + request_id
        fingerprint = _digest(body)
        if prior := self._event(name):
            if prior["fingerprint"] != fingerprint or prior["node_id"] != node_id:
                raise ValueError("request identity conflict")
            return self._lookup(request_id)
        # The nonce makes competing writes conflict even for identical submissions.
        self.journal.put(
            self.key,
            name,
            dict(
                request_id=request_id,
                session_id=app.session_id,
                node_id=node_id,
                fingerprint=fingerprint,
                nonce=uuid4().hex,
                before=inventory(app),
                memory=body.get("memory", True),
                reasoning_effort=body.get("reasoning_effort"),
            ),
        )
        try:
            response = app.client.post(self.url, json=body).raise_for_status()
        except httpx.TimeoutException:
            run_id = self._lookup(request_id)
            self._stop_expired(run_id)
            return run_id
        except httpx.TransportError:
            return self._lookup(request_id)
        if app.case.scene.fault == "lost_receipt" and not self._event("chat:lost"):
            # Drop a real accepted response before decoding its body.
            self.journal.put(self.key, "chat:lost", {"request_id": request_id})
            return self._lookup(request_id)
        return self._record(request_id, response.json()["run_id"])

    def _stop_expired(self, run_id):
        snapshot = (
            self.instance.client.get(f"/api/v2/projects/{self.instance.project_id}/turns/{run_id}")
            .raise_for_status()
            .json()
        )
        if "cancel" in snapshot["allowed_actions"]:
            self.cancel(run_id, _digest([run_id, "deadline"]))
        return self.page(run_id)

    def page(self, run_id: str) -> Obj:
        return self.instance.client.get(self.url + "/" + _id(run_id)).raise_for_status().json()

    def respond(self, run_id: str, command: Obj) -> Obj:
        if "answer" in command:
            payload = ClarificationAnswer.model_validate(
                {k: v for k, v in command.items() if k != "command_id"}, strict=True
            )
            return self._command(
                run_id,
                "answer",
                command.get("command_id", _digest([run_id, command])),
                payload.model_dump(),
            )
        payload = ToolResponse.model_validate(command, strict=True)
        return self._command(
            run_id, "tool-response", payload.command_id, payload.model_dump(exclude_none=True)
        )

    def cancel(self, run_id: str, command_id: str) -> Obj:
        return self._command(run_id, "cancel", command_id, {})

    def _resume_input(self, run_id):
        """Release a restart pause only to answer this same, still authorized wait.

        The driver reconciled the original submission and commands before reopening.
        A canceled, withdrawn or stale card must never trigger a resume.
        """
        app = self.instance
        url = f"/api/projects/{app.project_id}/chats/{app.session_id}/tasks"
        tasks = app.client.get(url).raise_for_status().json()["tasks"]
        (task,) = [t for t in tasks if t["current_turn_id"] == run_id]
        if task["state"] != "waiting_input" or task["scope_diff"]:
            raise ValueError("cannot resume changed task")
        if task["pause_reason"] is None:
            return
        if task["pause_reason"] != "restart" or "resume" not in task["allowed"]:
            raise ValueError("cannot release task pause")
        task_id = _id(task["task_id"])
        revision = task["revision"]
        command = dict(
            kind="resume",
            task_id=task_id,
            expected_revision=revision,
            command_id=_digest(["resume", task_id, revision]),
        )
        resumed = (
            app.client.post(f"{url}/{task_id}/commands", json=command).raise_for_status().json()
        )
        if (
            any(
                task[k] != resumed[k]
                for k in ("current_turn_id", "task_id", "goal_revision", "budget")
            )
            or resumed["pause_reason"]
        ):
            raise ValueError("changed task after resume")
        self.journal.put(self.key, "recovery:resume:" + command["command_id"], command)

    def _command(self, run_id, action, command_id, payload):
        app = self.instance
        if restricted(_id(command_id), app.case, ""):
            raise ValueError("invalid command id")
        name = f"chat:command:{_id(run_id)}:{command_id}"
        fingerprint = _digest([action, payload])
        page = self.page(run_id)
        if prior := self._event(name):
            if prior["fingerprint"] != fingerprint:
                raise ValueError("command identity conflict")
            return page
        runtime = page.get("chat_runtime") or {}
        allowed = runtime.get("allowed_actions")
        if allowed is None:
            url = f"/api/v2/projects/{app.project_id}/turns/{run_id}"
            allowed = app.client.get(url).raise_for_status().json()["allowed_actions"]
        pending = runtime.get("pending") or {}
        if (
            action not in allowed
            or (
                action == "tool-response"
                and any(payload[k] != pending.get(k) for k in ("wait_id", "expected_revision"))
            )
            or (action == "answer" and page["last_seq"] != payload["after"])
        ):
            raise ValueError("stale or unavailable chat action")
        if self.resuming and action == "tool-response":
            self._resume_input(run_id)
        self.journal.put(
            self.key,
            name,
            dict(
                command_id=command_id,
                action=action,
                fingerprint=fingerprint,
                nonce=uuid4().hex,
                allowed_actions=allowed,
                after=page["last_seq"],
                wait_id=pending.get("wait_id"),
                expected_revision=pending.get("expected_revision"),
                choice=payload.get("choice"),
            ),
        )
        kwargs = {"json": payload} if action != "cancel" else {"params": {"command_id": command_id}}
        try:
            response = app.client.post(f"{self.url}/{run_id}/{action}", **kwargs)
        except httpx.TimeoutException:
            return self.page(run_id) if action == "cancel" else self._stop_expired(run_id)
        except httpx.TransportError:
            return self.page(run_id)
        self.journal.put(self.key, "chat:result:" + name, {"status": response.status_code})
        return response.raise_for_status().json()
