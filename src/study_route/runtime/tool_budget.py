"""Reservations for ordinary chat using the general tool protocol."""

from .ledger import Limits

GENERAL_TOOL_PROTOCOL = 3
NATIVE_TOOL_PROTOCOL = 4
CHAT_LIMITS = Limits(8000, 48000, 8, 2)


def stage_cap(limits: Limits, calls: int, reserved: int, stage: str, *, verify: bool = True) -> int:
    """Leave a call for each required final stage and split scarce tokens fairly."""
    remaining = limits.turn_output_tokens - reserved
    stages = {
        "decide": 2 + verify,
        "plan": 2 + verify,
        "vision": 2 + verify,
        "answer": 1 + verify,
        "verify": 1,
    }
    needed = stages[stage]
    if limits.max_model_calls - calls < needed or remaining < needed:
        return 0
    cap = min(8000, limits.stage_output_tokens)
    if stage in ("decide", "plan", "vision"):
        # Give the final stages full space when possible. With a small allowance
        # share the remaining tokens rather than starving the current decision.
        cap = min(1024 if stage == "vision" else 4000, cap)
    return min(cap, remaining // needed)
