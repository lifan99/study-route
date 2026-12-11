"""Bind each teaching HTTP send to a durable input, slot, original route and generation."""

import hashlib
import json

from study_route.agent.model import ModelUnavailable, before_model_call, complete, model_usage
from study_route.agent.runtime import READING_COVERAGE_MAX_TOKENS
from study_route.runtime import ledger

MAX_MODEL_SENDS = 3


class StageTransport:
    def __init__(self, execution, pin, guard, suggestion_tokens: int):
        self.execution = execution
        self.tid = execution.turn_id
        self.pin = pin
        self.guard = guard
        self.suggestion = None
        self.max_reserved_output = (
            READING_COVERAGE_MAX_TOKENS + (MAX_MODEL_SENDS - 1) * suggestion_tokens
        )

    def __call__(self, **request):
        name = request["name"]
        if name not in {"material_coverage", "teaching_suggestion"}:
            raise ValueError("未知教学阶段")
        identity = [
            self.pin["identity"],
            self.pin["route_id"],
            name,
            request["schema"],
            request["messages"],
            request["max_tokens"],
        ]
        # Keep the original digest for legacy phases without a thinking option.
        if request["reasoning_effort"] is not None:
            identity.append(request["reasoning_effort"])
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        with self.execution.write() as db:
            self.guard(db, self.execution, egress=True)
            attempts = db.execute(
                "SELECT * FROM runtime_calls WHERE turn_id=? AND step GLOB ? ORDER BY rowid",
                (self.tid, name + ".*"),
            ).fetchall()
            step = name + ".1" if not attempts else attempts[-1]["step"]
            if attempts and attempts[-1]["state"] == "failed" and name == "teaching_suggestion":
                step = name + "." + str(len(attempts) + 1)
            if name == "teaching_suggestion":
                self.suggestion = step
            saved = db.execute(
                "SELECT * FROM study_stage_receipts WHERE turn_id=? AND step=?", (self.tid, step)
            ).fetchone()
            if saved:
                if saved["input_digest"] != fingerprint:
                    raise ModelUnavailable("教学输入已改变", reason="scope_changed")
                call = ledger.call(db, self.tid, step)
                if call["state"] == "completed":
                    return saved["content"], json.loads(call["usage"])
                if call["state"] != "prepared":
                    raise ModelUnavailable("结果待核对", reason="model_result_unknown")
            else:
                db.execute(
                    "INSERT INTO study_stage_receipts VALUES(?,?,?,NULL)",
                    (self.tid, step, fingerprint),
                )
                db.execute(
                    "INSERT INTO runtime_calls(turn_id,step,state,generation) VALUES(?,?,'prepared',?)",
                    (self.tid, step, self.execution.generation),
                )

        def send():
            with self.execution.write() as db:
                self.guard(db, self.execution, egress=True)
                _, starts, reserved = ledger.spent(db, self.tid)
                if (
                    starts >= MAX_MODEL_SENDS
                    or reserved + request["max_tokens"] > self.max_reserved_output
                ):
                    raise ModelUnavailable("教学调用次数已用尽", reason="budget_exhausted")
                self.execution.require_owner(db)
                updated = db.execute(
                    """UPDATE runtime_calls SET state='sent',attempts=1,generation=?,max_tokens=?
                    WHERE turn_id=? AND step=? AND state='prepared' AND attempts=0""",
                    (self.execution.generation, request["max_tokens"], self.tid, step),
                )
                if not updated.rowcount:
                    raise ModelUnavailable("结果待核对", reason="model_result_unknown")

        def report(counts):
            with self.execution.write() as db:
                db.execute(
                    """UPDATE runtime_calls SET usage=? WHERE turn_id=? AND step=? AND generation=?
                    AND attempts=1 AND usage='{}'""",
                    (json.dumps(counts), self.tid, step, self.execution.generation),
                )

        fence = before_model_call.set(send)
        meter = model_usage.set(report)
        try:
            content, counts = complete(**request, require_final_200=True)
        except ModelUnavailable as exc:
            if exc.reason == "model_configuration":
                raise ModelUnavailable("教学调用尚未发出", reason="dispatch_not_started") from None
            raise
        finally:
            model_usage.reset(meter)
            before_model_call.reset(fence)
        with self.execution.write() as db:
            self.execution.require_owner(db)
            db.execute(
                "UPDATE study_stage_receipts SET content=? WHERE turn_id=? AND step=?",
                (content, self.tid, step),
            )
            db.execute(
                "UPDATE runtime_calls SET state='completed' WHERE turn_id=? AND step=? AND state='sent'",
                (self.tid, step),
            )
        return content, counts
