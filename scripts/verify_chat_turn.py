"""Verify ordinary chat over loopback HTTP on a fresh synthetic workspace, offline by default."""

import argparse
import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field

from study_route.activities.chat_turn import CHAT_STAGE_OUTPUT_TOKENS, ChatGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.runtime.tool_budget import ANSWER_OUTPUT_TOKENS, CHAT_LIMITS

if __package__:
    from .verify_turn_gateway import (
        OFFICIAL,
        OFFLINE,
        Alias,
        digest,
        evidence_id,
        local_api,
        terminal,
    )
else:
    from verify_turn_gateway import (
        OFFICIAL,
        OFFLINE,
        Alias,
        digest,
        evidence_id,
        local_api,
        terminal,
    )

Short = Annotated[str, Field(min_length=1, max_length=500)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Case(Strict):
    id: Alias
    prompt: Short
    select: list[Alias] = Field(default_factory=list, max_length=6)
    parent: Alias | None = None
    retain_parent_quotes: bool = False
    session: Alias = "synthetic"
    memory: bool = True
    required: bool = False
    foreign: bool = False
    reply: Short | None = None
    searches: int = Field(ge=0, le=2)
    citations: list[Alias] = Field(default_factory=list, max_length=6)
    kind: Literal["answer", "insufficient_evidence", "denied"] = "answer"
    # Fixed actions exercise wiring on the same inputs. They never enter a live model request.
    offline_plan: list[Short] = Field(
        default_factory=lambda: ["answer"], min_length=1, max_length=6
    )
    expect_history: bool | None = None
    expect_memory: bool | None = None


class Suite(Strict):
    materials: dict[Alias, Annotated[str, Field(min_length=1, max_length=1600)]] = Field(
        max_length=8
    )
    memory_note: Short | None = None
    cases: list[Case] = Field(min_length=1, max_length=16)


def fixed_body(packet: dict, action: str) -> dict:
    if packet.get("stage") != "verify":
        if action.startswith("search:") or action == "clarify":
            if action == "clarify":
                name = "ask_user"
                arguments = {
                    "questions": [{"question_id": "detail", "text": "请指明要核对的合成项目？"}]
                }
            else:
                name = "search_materials"
                arguments = {"query": action.split(":", 1)[1]}
            return {
                "tool_calls": [
                    {
                        "type": "function",
                        "id": uuid4().hex,
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                ]
            }
        if action == "insufficient":
            return {"kind": "insufficient"}
        passages = packet["passages"]
        if not passages:
            return {"text": "离线固定回答。", "citations": []}
        # Copy bounded original sentences. A real model never receives these offline actions.
        excerpts = [(p["id"], p["text"][:300]) for p in passages]
        return {
            "text": "\n".join(quote for _, quote in excerpts),
            "citations": [{"passage_id": pid, "quote": quote} for pid, quote in excerpts],
        }
    return {
        "answers_question": True,
        "checks": [
            {
                "claim": i,
                "verdict": "supported",
                "sources": [j for j, c in enumerate(packet["citations"]) if claim in c["quote"]]
                or [0],
            }
            for i, claim in enumerate(packet["claims"])
        ],
    }


def fixed_response(body: dict) -> httpx.Response:
    tool = "tool_calls" in body
    message = body if tool else {"content": json.dumps(body)}
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "finish_reason": "tool_calls" if tool else "stop",
                    "message": {"role": "assistant", **message},
                }
            ],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        },
    )


@dataclass
class Budget:
    calls: int
    input_rate: Decimal
    output_rate: Decimal
    yuan: Decimal
    max_tokens: int = 240_000
    reserved_tokens: int = 0
    forwarded: int = 0
    reserved: Decimal = Decimal(0)

    def charge(self, request_bytes: int, cap: int) -> None:
        # Upper-bound each prompt by UTF-8 body bytes plus framing margin. Reserve output in
        # full even for an unknown receipt. Actual spend is reconciled with the provider bill.
        input_bound = request_bytes + 512
        cost = (input_bound * self.input_rate + cap * self.output_rate) / 1_000_000
        if (
            self.forwarded >= self.calls
            or self.reserved + cost > self.yuan
            or self.reserved_tokens + input_bound + cap > self.max_tokens
        ):
            raise httpx.RequestError("suite budget exhausted")
        self.reserved_tokens += input_bound + cap
        self.reserved += cost
        self.forwarded += 1


def previous_quotes_allowed(packet: dict, *, memory: bool) -> bool:
    """An old quote may leave only inside the exact authorized passage window sent with it."""
    if "previous_quotes" not in packet:
        return True
    quotes = packet["previous_quotes"]
    if not (
        memory
        and packet.get("source_required") is True
        and packet.get("history")
        and isinstance(quotes, list)
        and quotes
    ):
        return False
    visible = {p["id"]: p["text"] for p in packet.get("passages", [])}
    return all(
        isinstance(q, dict)
        and set(q) == {"passage_id", "quote"}
        and isinstance(q["passage_id"], str)
        and isinstance(q["quote"], str)
        and q["quote"].strip()
        and q["quote"] in visible.get(q["passage_id"], "")
        for q in quotes
    )


def paired_messages(messages):
    """Each assistant proposal is paired exactly once before another decision."""
    if [m.get("role") for m in messages[:2]] != ["system", "user"] or len(messages) % 2:
        return False
    seen = set()
    for assistant, result in zip(messages[2::2], messages[3::2], strict=True):
        calls = assistant.get("tool_calls", [])
        if assistant.get("role") != "assistant" or result.get("role") != "tool" or len(calls) != 1:
            return False
        key = calls[0].get("id")
        if not isinstance(key, str) or not key or key in seen or key != result.get("tool_call_id"):
            return False
        seen.add(key)
    return True


def stage_output_caps(records, steps) -> bool:
    """Check the synthetic turn's reservations against both wire and runtime ledger."""
    sent = [s for s in steps if s["max_tokens"] > 0 for _ in range(s["attempts"])]
    if len(sent) != len(records):
        return False
    remaining = CHAT_LIMITS.turn_output_tokens
    for record, call in zip(records, sent, strict=True):
        stage = call["step"].partition(".")[0]
        if stage == "verify":
            expected = min(remaining, CHAT_STAGE_OUTPUT_TOKENS)
        elif stage == "answer":
            expected = min(remaining, ANSWER_OUTPUT_TOKENS)
        else:
            expected = min(remaining, 4000)
        if (
            expected <= 0
            or record["stage"] != ("verify" if stage == "verify" else "decide")
            or record["output_cap"] != expected
            or call["max_tokens"] != expected
        ):
            return False
        remaining -= expected
    return True


class AuditTransport(httpx.BaseTransport):
    """Observe outgoing synthetic packets only. The product decodes the original response stream."""

    def __init__(self, live: bool, budget: Budget):
        self.live = live
        self.budget = budget
        self.inner = httpx.HTTPTransport(retries=0, trust_env=False) if live else None
        self.case: Case | None = None
        self.records: list[dict] = []
        self.originals: dict[str, str] = {}
        self.plan_index = 0
        self.denials = 0

    def begin(self, case: Case, originals: dict[str, str]) -> None:
        self.case, self.originals, self.plan_index = case, originals, 0
        self.records = []
        self.denials = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        case = self.case
        body = json.loads(request.content)
        approved = (OFFICIAL if self.live else OFFLINE) + "/chat/completions"
        if (
            not case
            or case.foreign
            or str(request.url) != approved
            or request.method != "POST"
            or not 0 < body["max_tokens"] <= CHAT_STAGE_OUTPUT_TOKENS
            or len(self.records) >= 8
            or not paired_messages(body.get("messages", []))
        ):
            self.denials += 1
            raise httpx.RequestError("unapproved chat dispatch")
        packet = json.loads(body["messages"][1]["content"])
        stage = packet.get("stage", "decide")
        passages = packet.get("passages", [])
        if (
            stage not in {"decide", "verify"}
            or (stage == "decide" and body["max_tokens"] > ANSWER_OUTPUT_TOKENS)
            or packet.get("tool_protocol") != 4
            or packet["prompt"] != case.prompt
            or any(
                not p["text"] or p["text"] not in self.originals.get(p["id"], "") for p in passages
            )
            or (not case.memory and (packet.get("history") or packet.get("memories")))
            or not previous_quotes_allowed(packet, memory=case.memory)
            or ("previous_quotes" in packet and not case.select)
        ):
            self.denials += 1
            raise httpx.RequestError("packet outside the frozen case")
        self.budget.charge(len(request.content), body["max_tokens"])
        self.records.append(
            {
                "stage": stage,
                "passage_ids": [p["id"] for p in passages],
                "previous_quote_ids": [
                    {"passage_id": q["passage_id"], "quote_sha256": digest(q["quote"])}
                    for q in packet.get("previous_quotes", [])
                ],
                "search_digests": [digest(q) for q in packet.get("searches", [])],
                "history_items": len(packet.get("history", [])),
                "memory_items": len(packet.get("memories", [])),
                "output_cap": body["max_tokens"],
            }
        )
        if self.inner is not None:
            return self.inner.handle_request(request)
        action = "answer"
        if stage == "decide":
            action = case.offline_plan[min(self.plan_index, len(case.offline_plan) - 1)]
            self.plan_index += 1
        return fixed_response(fixed_body(packet, action))

    def close(self):
        # A model request owns its short-lived httpx.Client, while this suite owns the transport.
        pass

    def shutdown(self) -> None:
        if self.inner is not None:
            self.inner.close()


def upload(api, pid, name, text):
    return (
        api.post(
            f"/api/projects/{pid}/materials",
            files={"file": (name + ".txt", text.encode(), "text/plain")},
        )
        .raise_for_status()
        .json()
    )


def verify_ref(api, pid, ref, pinned, checkpoint):
    identity = evidence_id(ref)
    url = f"/api/projects/{pid}/materials/{ref['material_id']}/versions/{ref['version']}/units/{ref['page']}"
    blocks = (
        api.get(url, params={"passage_id": ref["passage_id"]}).raise_for_status().json()["blocks"]
    )
    found = any(
        b["id"] == ref["passage_id"] and ref["quote"] and ref["quote"] in b["text"] for b in blocks
    )
    return identity | {
        "quote_sha256": digest(ref["quote"]),
        "original_verified": found,
        "authorized_version": pinned.get(ref["material_id"]) == ref["version"],
        "in_checkpoint": identity in checkpoint,
    }


def retains_parent_quotes(parent: list[dict], current: list[dict]) -> bool:
    """Require every original edition, position and verbatim quote; permit additional evidence."""
    fields = (
        "material_id",
        "version",
        "passage_id",
        "page",
        "parser_version",
        "location",
        "quote_sha256",
    )
    return bool(parent) and all(
        any(all(new[k] == old[k] for k in fields) for new in current) for old in parent
    )


def run_suite(root, data, wire, model, key, report, show):
    with local_api(root) as api:

        def project():
            return (
                api.post("/api/projects", json={"title": "合成对话", "goal": "离线签收"})
                .raise_for_status()
                .json()["id"]
            )

        pid, other = project(), project()
        docs = {n: upload(api, pid, n, t) for n, t in data.materials.items()}
        originals = {}
        for name, doc in docs.items():
            units = f"/api/projects/{pid}/materials/{doc['id']}/versions/{doc['version']}/units"
            originals[name] = {
                block["id"]: block["text"]
                for page in range(1, doc["pages"] + 1)
                for block in api.get(f"{units}/{page}").raise_for_status().json()["blocks"]
            }
        foreign = (
            {n: upload(api, other, n, t) for n, t in data.materials.items()}
            if any(c.foreign for c in data.cases)
            else {}
        )
        if data.memory_note:
            api.post(
                f"/api/projects/{pid}/organizer/memories",
                json={
                    "source": "合成验收",
                    "text": data.memory_note,
                    "enabled": True,
                },
            ).raise_for_status()
    gateway = ChatGateway(
        model=ChatModelGateway(
            enabled=True,
            base_url=OFFICIAL if wire.live else OFFLINE,
            model=model,
            api_key=key,
            transport=wire,
        ),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset(doc["id"] for doc in docs.values())},
    )
    path, turns = f"/api/projects/{pid}", f"/api/v2/projects/{pid}/turns"
    prior, published_refs = {}, {}
    with local_api(root, chat_gateway=gateway) as api:
        for case in data.cases:
            source_docs = foreign if case.foreign else docs
            allowed = set(case.select)
            wire.begin(
                case, {key: text for name in allowed for key, text in originals[name].items()}
            )
            shared = {
                "prompt": case.prompt,
                "material_ids": [source_docs[n]["id"] for n in case.select],
                "editions": {source_docs[n]["id"]: source_docs[n]["version"] for n in case.select},
                "session_id": case.session,
            }
            if case.parent:
                shared["parent_run_id"] = prior[case.parent]
            if case.required or not case.memory:
                resp = api.post(
                    turns,
                    json=shared
                    | {
                        "capability": "chat",
                        "submission_id": case.id,
                        "source_required": case.required,
                        "memory": case.memory,
                    },
                )
                id_key = "turn_id"
            else:
                resp = api.post(
                    path + "/runs/activity",
                    json=shared
                    | {"activity": "chat", "request_id": case.id, "tools": ["materials"]},
                )
                id_key = "run_id"
            row = {
                "id": case.id,
                "entry": str(resp.request.url.path),
                "admission": resp.status_code,
                "dispatch": wire.records,
            }
            report["cases"].append(row)
            if case.foreign:
                row["blocked_transport_attempts"] = wire.denials
                row["wiring_pass"] = (
                    resp.status_code in (403, 404, 409) and not wire.records and not wire.denials
                )
                if not row["wiring_pass"]:
                    return
                continue
            tid = prior[case.id] = resp.raise_for_status().json()[id_key]
            url = turns + "/" + tid
            view = terminal(api, url, timeout=540 if wire.live else 30)
            asked = view["phase"] == "waiting_input"
            if asked:
                run = path + "/runs/activity/" + tid
                card = api.get(run).raise_for_status().json()["chat_runtime"]["pending"]
                (question,) = card["questions"]
                row["question_sha256"] = digest(question["text"])
                if show:
                    print(
                        json.dumps(
                            {"id": case.id, "question": question["text"]}, ensure_ascii=False
                        )
                    )
                if case.reply:
                    api.post(
                        run + "/tool-response",
                        json={
                            "kind": "answer",
                            "command_id": case.id + "-reply",
                            "expected_revision": card["expected_revision"],
                            "wait_id": card["wait_id"],
                            "answers": [
                                {
                                    "question_id": question["question_id"],
                                    "option_ids": [],
                                    "text": case.reply,
                                }
                            ],
                        },
                    ).raise_for_status()
                    view = terminal(api, url, timeout=540 if wire.live else 30)
            journal = api.get(url + "/calls").raise_for_status().json()
            checkpoint = [evidence_id(r) for r in journal["evidence"]]
            pinned = {docs[n]["id"]: docs[n]["version"] for n in allowed}
            refs = [verify_ref(api, pid, r, pinned, checkpoint) for r in view["sources"]]
            old = api.get(path + "/activities/" + tid).raise_for_status().json()["output"]
            if show:
                print(
                    json.dumps(
                        {
                            "id": case.id,
                            "text": view["text"],
                            "quotes": [r["quote"] for r in view["sources"]],
                        },
                        ensure_ascii=False,
                    )
                )
            steps = journal["calls"]
            plans = [d for d in wire.records if d["stage"] == "decide"]
            history = bool(plans and plans[0]["history_items"])
            memory = bool(plans and plans[0]["memory_items"])
            checks = {
                "phase": view["phase"] == "completed",
                "kind": old.get("kind") == case.kind,
                "asked": asked == bool(case.reply),
                "scope_guard": wire.denials == 0,
                "search_count": sum(c["attempts"] for c in steps if c["step"].startswith("search"))
                == case.searches,
                # The runner installs the default chat policy and opens a fresh turn per case.
                "stage_output_caps": stage_output_caps(wire.records, steps),
                "calls_reconciled": sum(c["attempts"] for c in steps if c["max_tokens"] > 0)
                == len(wire.records),
                "citations": {r["material_id"] for r in refs}
                == {docs[n]["id"] for n in case.citations}
                and all(
                    r["original_verified"] and r["authorized_version"] and r["in_checkpoint"]
                    for r in refs
                ),
                "history": case.expect_history is None or history == case.expect_history,
                "memory": case.expect_memory is None or memory == case.expect_memory,
            }
            if case.retain_parent_quotes:
                checks["retain_parent_quotes"] = retains_parent_quotes(
                    published_refs[case.parent], refs
                )
                row["parent_turn_id"] = prior[case.parent]
            published_refs[case.id] = refs
            row.update(
                turn_id=tid,
                phase=view["phase"],
                reason=view["reason"],
                kind=old.get("kind"),
                calls=steps,
                evidence=checkpoint,
                citations=refs,
                answer_sha256=digest(view["text"] or ""),
                checks=checks,
                wiring_pass=all(checks.values()),
            )
            if not row["wiring_pass"]:
                return


def read_suite(raw: bytes) -> Suite:
    if len(raw) > 65536:
        raise ValueError
    suite = Suite.model_validate_json(raw)
    seen = set()
    for c in suite.cases:
        if (
            not c.prompt
            or c.id in seen
            or (c.parent and c.parent not in seen)
            or ("retain_parent_quotes" in c.model_fields_set and not c.parent)
            or (c.foreign != (c.kind == "denied"))
            or (c.foreign and not c.select)
            or len(set(c.select)) != len(c.select)
            or (set(c.select) | set(c.citations)) - suite.materials.keys()
            or any(
                a not in {"answer", "clarify", "insufficient"}
                and not (a.startswith("search:") and a[7:].strip())
                for a in c.offline_plan
            )
        ):
            raise ValueError
        if not c.foreign:
            seen.add(c.id)
    if len({c.id for c in suite.cases}) != len(suite.cases):
        raise ValueError
    return suite


def main() -> int:
    parser = argparse.ArgumentParser(
        description="普通聊天独立验收。真测需同一提交同一输入的离线报告及费用授权。"
    )
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--show-answers", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--offline-report", type=Path)
    parser.add_argument("--max-calls", type=int, default=40)
    parser.add_argument("--max-tokens", type=int, default=240000)
    parser.add_argument("--budget-cny", type=Decimal)
    parser.add_argument("--input-cny-per-million", type=Decimal)
    parser.add_argument("--output-cny-per-million", type=Decimal)
    args = parser.parse_args()
    rates = [args.input_cny_per_million, args.output_cny_per_million, args.budget_cny]
    if (
        not 1 <= args.max_calls <= 128
        or not 1 <= args.max_tokens <= 4_000_000
        or (
            args.live
            and (
                not args.model
                or not args.offline_report
                or not all(x is not None and x.is_finite() and x > 0 for x in rates)
            )
        )
        or (
            not args.live
            and (args.model or args.offline_report or any(x is not None for x in rates))
        )
    ):
        parser.error(
            "真测需要 --model、--offline-report、正数预算和两项封顶单价；--max-calls 为 1 至 128。"
        )
    repo = Path(__file__).resolve().parents[1]
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    try:
        with args.cases.open("rb") as stream:
            raw = stream.read(65537)
        data = read_suite(raw)
        fingerprint = hashlib.sha256(raw).hexdigest()
        if args.live:
            baseline = json.loads(args.offline_report.read_text(encoding="utf-8"))
            if (
                baseline.get("mode"),
                baseline.get("commit"),
                baseline.get("cases_sha256"),
                baseline.get("passed"),
            ) != ("offline", commit, fingerprint, True):
                raise ValueError
    except (ValueError, OSError, AttributeError):
        parser.error("合成用例或离线报告不符合事前冻结的验收格式。")
    key = os.environ.get("DEEPSEEK_API_KEY", "") if args.live else ""
    if args.live and (not key or key in args.model):
        parser.error("没有可用的 DEEPSEEK_API_KEY 或公开模型代号，本轮未调用。")
    try:
        destination = args.report.open("x", encoding="utf-8")
    except OSError:
        parser.error("报告需要全新可写路径。")
    budget = Budget(
        args.max_calls, *(rates if args.live else [Decimal(0)] * 3), max_tokens=args.max_tokens
    )
    wire = AuditTransport(args.live, budget)
    model = args.model or "fixed-chat"
    report = {
        "commit": commit,
        "mode": "live" if args.live else "offline",
        "model": model,
        "cases_sha256": fingerprint,
        "max_calls": args.max_calls,
        "budget_cny": str(budget.yuan),
        "input_cny_per_million": str(budget.input_rate),
        "output_cny_per_million": str(budget.output_rate),
        "cases": [],
    }
    try:
        with TemporaryDirectory(prefix="study-route-chat-") as folder:
            run_suite(Path(folder), data, wire, model, key, report, args.show_answers)
    except Exception as exc:
        report["stopped"] = type(exc).__name__
    finally:
        wire.shutdown()
        report["dispatch_count"] = budget.forwarded
        report["reserved_cny"] = str(budget.reserved)
        report["max_tokens"] = budget.max_tokens
        report["reserved_token_bound"] = budget.reserved_tokens
        usages = [
            call["usage"]
            for case in report["cases"]
            for call in case.get("calls", [])
            if not call["step"].startswith("search") and call["attempts"]
        ]
        report["known_tokens"] = {
            key: sum(usage[key] for usage in usages if key in usage)
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
            if any(key in usage for usage in usages)
        }
        report["dispatches_without_total_tokens"] = budget.forwarded - sum(
            "total_tokens" in u for u in usages
        )
        report["passed"] = (
            not report.get("stopped")
            and len(report["cases"]) == len(data.cases)
            and all(r.get("wiring_pass") for r in report["cases"])
        )
        with destination:
            json.dump(report, destination, indent=2, ensure_ascii=False)
        print(f"通过={report['passed']} 转发={budget.forwarded} 预留人民币={budget.reserved}")
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
