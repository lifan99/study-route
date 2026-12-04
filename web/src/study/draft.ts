import type { Snapshot } from '../api/client';
import type { components } from '../api/generated';

export type Submission = components['schemas']['Submission'];

export function prepareSubmission(
  answer: string,
  materialIds: string[],
  previous: Submission | null,
  inReplyTo: string | null = null,
): Submission {
  const ids = [...new Set(materialIds)].sort();
  if (
    previous &&
    previous.answer === answer &&
    JSON.stringify(previous.material_ids) === JSON.stringify(ids)
  ) {
    return previous;
  }
  return { submission_id: crypto.randomUUID(), in_reply_to: inReplyTo, answer, material_ids: ids };
}

interface Question {
  id: string | null;
  prompt: string;
}
export interface ArchivedDraft {
  question: Question;
  answer: string;
}
export interface Draft {
  answer: string;
  selected: string[] | null;
  pending: Submission | null;
  question: Question | null;
  archived: ArchivedDraft[];
}

export const emptyDraft: Draft = {
  answer: '',
  selected: null,
  pending: null,
  question: null,
  archived: [],
};

function isQuestion(value: unknown): value is Question {
  return (
    !!value &&
    typeof value === 'object' &&
    'id' in value &&
    (value.id === null || typeof value.id === 'string') &&
    'prompt' in value &&
    typeof value.prompt === 'string'
  );
}

export function loadDraft(projectId: string): Draft {
  try {
    const key = 'zhibu.draft.' + projectId;
    const value = JSON.parse(sessionStorage.getItem(key) || localStorage.getItem(key) || 'null');
    if (!value || typeof value.answer !== 'string') return emptyDraft;
    return {
      answer: value.answer,
      selected:
        Array.isArray(value.selected) &&
        value.selected.every((id: unknown) => typeof id === 'string')
          ? value.selected
          : null,
      pending:
        value.pending &&
        typeof value.pending.submission_id === 'string' &&
        typeof value.pending.answer === 'string' &&
        Array.isArray(value.pending.material_ids)
          ? value.pending
          : null,
      question: isQuestion(value.question) ? value.question : null,
      archived: Array.isArray(value.archived)
        ? value.archived.filter(
            (item: ArchivedDraft) =>
              item && typeof item.answer === 'string' && isQuestion(item.question),
          )
        : [],
    };
  } catch {
    return emptyDraft;
  }
}

export function saveDraft(projectId: string, draft: Draft) {
  const key = 'zhibu.draft.' + projectId,
    data = JSON.stringify(draft);
  // 同一浏览器里的另一个标签页可以推进到下一题，本标签页仍能恢复自己的草稿。
  sessionStorage.setItem(key, data);
  localStorage.setItem(key, data);
}

export function reconcileDraft(draft: Draft, snapshot: Snapshot): Draft {
  const current = snapshot.in_reply_to ?? null;
  if (
    draft.pending &&
    draft.answer === draft.pending.answer &&
    snapshot.turns.some(
      (t) => t.state === 'completed' && t.submission_id === draft.pending?.submission_id,
    )
  ) {
    return { ...draft, answer: '', pending: null, question: null };
  }
  if (draft.answer) {
    const question = draft.question ?? {
      id: draft.pending?.in_reply_to ?? null,
      prompt: '先前的问题',
    };
    if (question.id !== current) {
      const old = { question, answer: draft.answer };
      const exists = draft.archived.some(
        (a) => a.question.id === question.id && a.answer === old.answer,
      );
      return {
        ...draft,
        answer: '',
        pending: null,
        question: null,
        archived: exists ? draft.archived : [...draft.archived, old],
      };
    }
    return { ...draft, question };
  }
  const last = snapshot.turns.findLast(t=>t.purpose !== 'practice');
  if (
    !draft.pending &&
    last &&
    last.state !== 'completed' &&
    last.answer &&
    last.in_reply_to === current
  ) {
    return {
      ...draft,
      answer: last.answer,
      selected: last.material_ids,
      question: { id: current, prompt: last.prompt },
      pending: {
        submission_id: last.submission_id,
        in_reply_to: current,
        answer: last.answer,
        material_ids: last.material_ids,
      },
    };
  }
  return draft;
}
