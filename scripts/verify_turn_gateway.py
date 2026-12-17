"""Run bounded synthetic prompts through the opt-in turn API in a fresh temporary workspace."""

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import monotonic, sleep
from typing import Annotated, Literal

import httpx
import uvicorn
from pydantic import BaseModel, ConfigDict, Field

from study_route.activities.turn_tools import TurnGateway
from study_route.agent.runtime import OpenAICompatibleModel
from study_route.agent.turn_gateway import ModelGateway
from study_route.app import create_app

OFFICIAL = "https://api.deepseek.com/v1"
OFFLINE = "http://127.0.0.1/v1"
CAP = 768
Alias = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,32}$")]


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Alias
    prompt: Annotated[str, Field(min_length=1, max_length=500)]
    select: list[Alias] = Field(max_length=6)
    expect: Literal["completed", "missing_evidence"] = "completed"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    materials: dict[Alias, Annotated[str, Field(min_length=1, max_length=1600)]] = Field(
        max_length=6
    )
    cases: list[Case] = Field(min_length=1, max_length=4)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def offline_reply(request: httpx.Request) -> httpx.Response:
    message = json.loads(request.content)["messages"][-1]["content"]
    passages = json.loads(message)["passages"]
    reply = {
        "text": "离线合成回执。",
        "citations": [{"passage_id": p["id"], "quote": p["text"]} for p in passages],
    }
    return httpx.Response(
        200,
        json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(reply)}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 6, "total_tokens": 17},
        },
    )


class CaseTransport(httpx.BaseTransport):
    """Independently limit a case to one dispatch to its exact endpoint, including on regressions."""

    def __init__(self, live: bool, case: Case, materials: dict[str, str]):
        self.endpoint = (OFFICIAL if live else OFFLINE) + "/chat/completions"
        self.permitted = case.expect == "completed"
        self.prompt = case.prompt.strip()
        self.originals = [
            materials[k].replace("\r\n", "\n").replace("\r", "\n") for k in case.select
        ]
        self.passage_digests: list[tuple[str, str]] = []
        self.attempts = 0
        self.forwarded = 0
        self.lock = Lock()
        self.inner = (
            httpx.HTTPTransport(retries=0, trust_env=False)
            if live
            else httpx.MockTransport(offline_reply)
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.attempts += 1
            payload = json.loads(request.content)
            if (
                not self.permitted
                or self.attempts != 1
                or request.method != "POST"
                or str(request.url) != self.endpoint
                or payload.get("max_tokens") != CAP
            ):
                raise httpx.RequestError("verification transport denied dispatch")
            messages = payload["messages"]
            if [m["role"] for m in messages] != ["system", "user"]:
                raise httpx.RequestError("unrecognized model context")
            packet = json.loads(messages[1]["content"])
            passages = packet["passages"]
            if (
                set(packet) != {"prompt", "passages"}
                or packet["prompt"] != self.prompt
                or bool(passages) != bool(self.originals)
                or any(
                    set(p) != {"id", "text"}
                    or not p["text"]
                    or not any(p["text"] in original for original in self.originals)
                    for p in passages
                )
            ):
                raise httpx.RequestError("unapproved synthetic material")
            self.passage_digests = [(p["id"], digest(p["text"])) for p in passages]
            self.forwarded += 1
        return self.inner.handle_request(request)

    def close(self) -> None:
        self.inner.close()


@contextmanager
def local_api(
    root: Path, gateway: TurnGateway | None = None, *, chat_gateway=None, lease_seconds=180
):
    # An explicit inert tutor prevents the old engine from reading any configured model routes.
    app = create_app(
        root,
        OpenAICompatibleModel(base_url="", model=""),
        enabled_activities={"chat"} if chat_gateway is not None else set(),
        research_sources={},
        runtime_v2=gateway is not None or chat_gateway is not None,
        chat_gateway=chat_gateway,
        runtime_lease_seconds=lease_seconds,
        turn_gateway=gateway,
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error", ws="none"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 20
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.02)
            if not server.started:
                raise RuntimeError("loopback_start")
            with httpx.Client(base_url=base, timeout=10, trust_env=False) as api:
                yield api
        finally:
            server.should_exit = True
            thread.join(5)
            if thread.is_alive():
                raise RuntimeError("loopback_shutdown")


def terminal(api: httpx.Client, url: str, *, timeout: float = 75) -> dict:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        view = api.get(url).raise_for_status().json()
        if view["phase"] not in {"queued", "running", "interrupted"}:
            return view
        sleep(0.1)
    # Preserve the observed phase, sent intent and accepted usage even on a timeout.
    return view


def evidence_id(ref: dict) -> dict:
    pos = ref.get("locator") or {}
    return {
        "material_id": ref["material_id"],
        "version": ref["version"],
        "passage_id": ref["passage_id"],
        "page": ref["page"],
        "parser_version": ref["parser_version"],
        "location": {
            k: pos[k] for k in ("kind", "start_line", "end_line", "start_column") if k in pos
        },
    }


def run_case(
    root: Path, data: Input, case: Case, live: bool, model: str, key: str, show: bool
) -> dict:
    with local_api(root) as api:
        pid = (
            api.post("/api/projects", json={"title": "合成验收", "goal": "网关签收"})
            .raise_for_status()
            .json()["id"]
        )
        project = f"/api/projects/{pid}"
        docs = {
            name: api.post(
                project + "/materials", files={"file": (name + ".txt", body.encode(), "text/plain")}
            )
            .raise_for_status()
            .json()
            for name, body in data.materials.items()
        }
    selected = [docs[name]["id"] for name in case.select]
    versions = {docs[name]["id"]: docs[name]["version"] for name in case.select}
    wire = CaseTransport(live, case, data.materials)
    gate = TurnGateway(
        model=ModelGateway(
            enabled=True,
            base_url=OFFICIAL if live else OFFLINE,
            model=model,
            api_key=key,
            transport=wire,
        ),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset(selected)},
        stage_output_tokens=CAP,
        turn_output_tokens=CAP,
        max_model_calls=1,
        max_searches=1,
    )
    path = f"/api/v2/projects/{pid}/turns"
    with local_api(root, gate) as api:
        tid = (
            api.post(
                path,
                json={
                    "submission_id": case.id,
                    "capability": "gateway_acceptance",
                    "prompt": case.prompt,
                    "material_ids": selected,
                    "editions": versions,
                },
            )
            .raise_for_status()
            .json()["turn_id"]
        )
        url = path + "/" + tid
        view = terminal(api, url)
        log = api.get(url + "/calls").raise_for_status().json()
        events = api.get(url + "/events").raise_for_status().json()["events"]
        old = api.get(project + "/activities/" + tid).raise_for_status().json()["output"]
        evidence = [evidence_id(ref) for ref in log["evidence"]]
        citations = []
        for ref in view["sources"]:
            identity = evidence_id(ref)
            origin = f"{project}/materials/{ref['material_id']}/versions/{ref['version']}/units/{ref['page']}"
            blocks = (
                api.get(
                    origin,
                    params={"passage_id": ref["passage_id"], "parser": ref["parser_version"]},
                )
                .raise_for_status()
                .json()["blocks"]
            )
            matched = any(
                b["id"] == ref["passage_id"] and ref["quote"] in b["text"] and ref["quote"]
                for b in blocks
            )
            citations.append(
                identity
                | {
                    "quote_sha256": digest(ref["quote"]),
                    "original_verified": matched,
                    "in_checkpoint": identity in evidence,
                }
            )
        if show:
            shown = json.dumps(
                {
                    "id": case.id,
                    "text": view["text"],
                    "quotes": [r["quote"] for r in view["sources"]],
                },
                ensure_ascii=False,
            )
            print(shown.replace(key, "[已隐藏]") if key else shown)
    steps = {call["step"]: call for call in log["calls"]}
    target = case.expect == "completed"
    checks = {
        "terminal": view["phase"] == ("completed" if target else "failed")
        and view["reason"] == (None if target else "missing_evidence"),
        "selection_and_versions": bool(evidence) == bool(selected and target)
        and all(versions.get(r["material_id"]) == r["version"] for r in evidence),
        "one_local_search_if_selected": (
            [(c["attempts"], c["state"]) for c in log["calls"] if c["step"] == "search"]
            == ([(1, "completed")] if selected else [])
        ),
        "bounded_dispatch": wire.forwarded == wire.attempts == int(target),
        "wire_matches_checkpoint_order_and_text": wire.passage_digests
        == [(r["passage_id"], r["text_sha256"]) for r in log["evidence"]],
        "model_receipt": (
            (steps.get("answer") or {}).get("state") == "completed"
            and steps["answer"]["attempts"] == 1
            and steps["answer"]["max_tokens"] == CAP
        )
        if target
        else "answer" not in steps,
        "original_citations": bool(citations) == bool(selected and target)
        and all(c["original_verified"] and c["in_checkpoint"] for c in citations),
        "both_views_agree": view["text"] == old.get("text")
        and view["sources"] == old.get("sources", []),
        "event_replay": [e["seq"] for e in events] == list(range(1, view["last_seq"] + 1))
        and events[-1]["phase"] == view["phase"],
    }
    return {
        "id": case.id,
        "turn_id": tid,
        "phase": view["phase"],
        "reason": view["reason"],
        "selected_versions": versions,
        "answer_sha256": digest(view["text"]) if view["text"] else None,
        "calls": log["calls"],
        "forwarded": wire.forwarded,
        "events": events,
        "evidence": evidence,
        "citations": citations,
        "checks": checks,
        "wiring_pass": all(checks.values()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="临时库、合成 UTF-8 JSON，用公开 HTTP 验收第 3 单。"
    )
    parser.add_argument(
        "--cases", required=True, type=Path, help="最多 4 例，含 materials 和 cases"
    )
    parser.add_argument("--report", type=Path, help="可选，将脱敏 JSON 记录另存到全新文件")
    parser.add_argument(
        "--show-answers", action="store_true", help="在本机终端显示合成回答与引用，供人工判分"
    )
    parser.add_argument(
        "--live", action="store_true", help="授权把本文件的提示和所选合成段落发往官方 DeepSeek"
    )
    parser.add_argument("--model", help="用户在自己的 DeepSeek 账户中确认可用的 JSON 输出型号")
    args = parser.parse_args()
    if args.live != bool(args.model):
        parser.error("--live 与 --model 必须同时指定。")
    destination = None
    try:
        with args.cases.open("rb") as file:
            raw = file.read(32769)
        if len(raw) > 32768:
            raise ValueError
        data = Input.model_validate_json(raw)
        if len({c.id for c in data.cases}) != len(data.cases) or any(
            not c.prompt.strip()
            or len(set(c.select)) != len(c.select)
            or set(c.select) - data.materials.keys()
            or (c.expect == "missing_evidence" and not c.select)
            for c in data.cases
        ):
            raise ValueError
    except (ValueError, OSError):
        parser.error("请检查合成 JSON 的格式、大小和资料别名。")
    key = os.environ.get("DEEPSEEK_API_KEY", "") if args.live else ""
    if args.live and (not key or key in args.model):
        parser.error(
            "本轮未调用。请在启动进程的环境中设置 DEEPSEEK_API_KEY，并单独指定公开的模型代号。"
        )
    if args.report:
        try:
            destination = args.report.open("x", encoding="utf-8")
        except OSError:
            parser.error("请提供可写的全新报告路径。")
    model = args.model or "offline-fixture"
    report = {
        "commit": subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parents[1],
            check=True,
            text=True,
            capture_output=True,
        ).stdout.strip(),
        "mode": "live" if args.live else "offline",
        "model": model,
        "endpoint": OFFICIAL if args.live else "in-process fixed response",
        "cases_sha256": hashlib.sha256(raw).hexdigest(),
        "case_count": len(data.cases),
        "stage_output_cap": CAP,
        "cases": [],
    }
    current_case = None
    try:
        with TemporaryDirectory(prefix="study-route-gateway-") as root:
            for case in data.cases:
                current_case = case.id
                result = run_case(
                    Path(root) / case.id, data, case, args.live, model, key, args.show_answers
                )
                report["cases"].append(result)
                if not result["wiring_pass"]:
                    break
    except Exception as exc:
        # Provider bodies, prompts, OS paths and headers may be present in exception messages.
        report["stopped"] = {"case": current_case, "error": type(exc).__name__}
    finally:
        output = json.dumps(report, ensure_ascii=False, indent=2)
        if destination:
            with destination:
                destination.write(output + "\n")
        print(output)
    return int(
        bool(report.get("stopped"))
        or len(report["cases"]) != len(data.cases)
        or not all(c["wiring_pass"] for c in report["cases"])
    )


if __name__ == "__main__":
    sys.exit(main())
