"""Reservations for ordinary chat using the general tool protocol."""

from .ledger import Limits

NATIVE_TOOL_PROTOCOL = 4
CHAT_LIMITS = Limits(8000, 48000, 8, 2)


def _required(stage: str, verify: bool) -> int:
    final = 1 + verify
    return {
        "decide": 1 + final,
        "plan": 1 + final,
        "vision": 1 + final,
        "answer": final,
        "verify": 1,
    }[stage]


def tool_rounds(limits: Limits, calls: int, reserved: int, *, verify: bool) -> int:
    """Upper bound for this segment, including the current tool decision."""
    available = min(limits.max_model_calls - calls, limits.turn_output_tokens - reserved)
    return max(0, available - _required("answer", verify))


def stage_cap(limits: Limits, calls: int, reserved: int, stage: str, *, verify: bool = True) -> int:
    """Leave a call for each required final stage and split scarce tokens fairly."""
    remaining = limits.turn_output_tokens - reserved
    needed = _required(stage, verify)
    if limits.max_model_calls - calls < needed or remaining < needed:
        return 0
    cap = min(8000, limits.stage_output_tokens)
    if stage in ("decide", "plan", "vision"):
        # Give the final stages full space when possible. With a small allowance
        # share the remaining tokens rather than starving the current decision.
        cap = min(1024 if stage == "vision" else 4000, cap)
    return min(cap, remaining // needed)
