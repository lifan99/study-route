"""根据一份作答和当时的帮助记录，判定这一份证据。"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

Delivery = Literal["delivered", "not_delivered", "uncertain"]
Sufficiency = Literal["sufficient", "insufficient"]
EvidenceStatus = Literal["independent", "assisted", "unconfirmed"]
Reason = Literal[
    "no_key_help",
    "key_hint_delivered",
    "hint_delivery_uncertain",
    "insufficient_explanation",
    "situation_delivery_uncertain",
    "assessment_uncertain",
]


@dataclass(frozen=True)
class Evidence:
    status: EvidenceStatus
    reason: Reason
    key_hint_ids: tuple[str, ...]


def is_self_report(answer: str) -> bool:
    return answer.strip(" 。！!？?，,\n\t") in {
        "我懂了",
        "懂了",
        "我明白了",
        "明白了",
        "知道了",
        "会了",
        "我会了",
    }


def assess_answer(
    sufficiency: Sufficiency | Literal["unknown"],
    prior_key_hints: Mapping[str, Delivery],
    *,
    situation_delivered: bool = True,
) -> Evidence:
    relevant = {
        message_id: delivery
        for message_id, delivery in prior_key_hints.items()
        if delivery != "not_delivered"
    }
    hint_ids = tuple(relevant)
    if not situation_delivered:
        return Evidence("unconfirmed", "situation_delivery_uncertain", hint_ids)
    if sufficiency == "unknown":
        return Evidence("unconfirmed", "assessment_uncertain", hint_ids)
    if sufficiency == "insufficient":
        return Evidence("unconfirmed", "insufficient_explanation", hint_ids)
    if "delivered" in relevant.values():
        return Evidence("assisted", "key_hint_delivered", hint_ids)
    if "uncertain" in relevant.values():
        return Evidence("unconfirmed", "hint_delivery_uncertain", hint_ids)
    return Evidence("independent", "no_key_help", hint_ids)
