"""Reservations for ordinary chat using the general tool protocol."""

from .contracts import MAX_CHAT_STAGE_TOKENS
from .ledger import Limits

NATIVE_TOOL_PROTOCOL = 4
ANSWER_OUTPUT_TOKENS = 8_000
CHAT_LIMITS = Limits(MAX_CHAT_STAGE_TOKENS, 48_000, 8, 2)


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
    # Only the separate citation verifier can use the larger ceiling. A
    # frozen task, configured route or smaller turn can still cap it further.
    cap = min(
        limits.stage_output_tokens,
        MAX_CHAT_STAGE_TOKENS if stage == "verify" else ANSWER_OUTPUT_TOKENS,
    )
    if stage in ("decide", "plan", "vision"):
        # Give the final stages full space when possible. With a small allowance
        # share the remaining tokens rather than starving the current decision.
        cap = min(1024 if stage == "vision" else 4000, cap)
    return min(cap, remaining // needed)
