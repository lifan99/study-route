"""从本地 JSON 样本回放每次学生作答时可用的证据和教学动作。"""

import argparse
import json
import sys
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from pydantic import ValidationError

from study_route.evidence.rules import Delivery, EvidenceStatus, Reason, assess_answer
from study_route.replay_input import (
    Attempt,
    KeyHint,
    StudentAnswer,
    TranscriptFormatError,
    parse_transcript,
    validation_diagnostics,
)
from study_route.tutoring import Action, next_action


@dataclass(frozen=True)
class Decision:
    attempt_id: str
    learner: str
    goal: str
    situation: str
    answer_id: str
    answer_text: str
    key_hint_ids: tuple[str, ...]
    status: EvidenceStatus
    reason: Reason
    next_action: Action


def replay_attempt(attempt: Attempt) -> Iterator[Decision]:
    prior_key_hints: dict[str, Delivery] = {}
    for message in attempt.messages:
        if isinstance(message, KeyHint):
            prior_key_hints[message.id] = message.delivery
        elif isinstance(message, StudentAnswer):
            evidence = assess_answer(message.sufficiency, prior_key_hints)
            yield Decision(
                attempt_id=attempt.id,
                learner=attempt.learner,
                goal=attempt.goal,
                situation=attempt.situation,
                answer_id=message.id,
                answer_text=message.text,
                key_hint_ids=evidence.key_hint_ids,
                status=evidence.status,
                reason=evidence.reason,
                next_action=next_action(evidence, attempt.stage),
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("transcript", type=Path, help="预先标注作答充分性的 JSON 样本")
    args = parser.parse_args()
    try:
        transcript = parse_transcript(args.transcript.read_bytes())
    except OSError as error:
        print(f"无法读取样本：{error}", file=sys.stderr)
        return 2
    except TranscriptFormatError as error:
        print(error, file=sys.stderr)
        return 2
    except ValidationError as error:
        for diagnostic in validation_diagnostics(error):
            print(diagnostic, file=sys.stderr)
        return 2

    decisions = [asdict(row) for attempt in transcript.attempts for row in replay_attempt(attempt)]
    print(json.dumps(decisions, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
