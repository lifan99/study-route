import type { Snapshot } from '../api/client';

export function goalComplete(snapshot: Snapshot) {
  return snapshot.study_state === 'completed';
}

export function visibleRecord(snapshot: Snapshot) {
  return {
    project: snapshot.project,
    stage: snapshot.stage,
    prompt: snapshot.prompt,
    turns: snapshot.turns.map((t) => ({
      id: t.id,
      submission_id: t.submission_id,
      question_id: t.question_id,
      attempt_id: t.attempt_id,
      submitted_at: t.submitted_at,
      score: t.score,
      learning_path_id: t.learning_path_id,
      in_reply_to: t.in_reply_to,
      stage: t.stage,
      question: t.prompt,
      answer: t.answer,
      state: t.state,
      evidence: {
        status: t.status,
        coverage: t.coverage,
        reason: t.reason,
        quote: t.evidence_quote,
        key_hint_ids: t.key_hint_ids,
      },
      feedback: {
        text: t.text,
        help_kind: t.help_kind,
        delivery: t.delivery,
        citations: t.citations,
      },
      ...(goalComplete(snapshot) && t.support?.length ? { support: t.support } : {}),
      next_action: t.next_action,
    })),
  };
}
