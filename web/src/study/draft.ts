import { browserStore } from '../browserSession.ts';
import type { Snapshot } from '../api/client';
import type { components } from '../api/generated';

export type Submission = components['schemas']['Submission'];

export function guidedDraftKey(
  projectId: string,
  selection: {pathId: string; objectiveId: string; sessionId?: string},
  questionId: string,
) {
  return [projectId, selection.pathId, selection.objectiveId, selection.sessionId, questionId].join('.');
}

export function matchesSubmission(
  answer: string,
  ids: string[],
  previous: Submission | null,
  editions?: Record<string, string>,
): previous is Submission {
  if (!previous || previous.answer !== answer ||
      previous.material_ids.length !== ids.length ||
      !ids.every(id => previous.material_ids.includes(id))) return false;
  const saved = previous.editions;
  // Drafts reconstructed from old server records may already have a run, but no saved editions.
  return !editions || !saved ||
    (Object.keys(saved).length === Object.keys(editions).length &&
      Object.entries(editions).every(([id, version]) => saved[id] === version));
}

export function prepareSubmission(
  answer: string,
  materialIds: string[],
  previous: Submission | null,
  inReplyTo: string | null = null,
  editions?: Record<string, string>,
): Submission {
  const ids = [...new Set(materialIds)].sort();
  if (matchesSubmission(answer, ids, previous, editions)) return previous;
  return {
    submission_id: crypto.randomUUID(), in_reply_to: inReplyTo, answer, material_ids: ids,
    ...(editions ? {editions} : {}),
  };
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
  editions?: Record<string, string>;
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
    const key = 'studyroute.draft.' + projectId;
    const value = JSON.parse(browserStore.tab.getItem(key) || browserStore.local.getItem(key) || 'null');
    if (!value || typeof value.answer !== 'string') return emptyDraft;
    return {
      answer: value.answer,
      editions: value.editions && typeof value.editions === 'object' && !Array.isArray(value.editions) &&
        Object.values(value.editions).every(version => typeof version === 'string') ? value.editions : undefined,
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

export function questionDraft(project: string, selection: {pathId: string; objectiveId: string; sessionId: string},
  question: string, legacyKey: string) {
  const key = guidedDraftKey(project, selection, question);
  const draft = loadDraft(key);
  if (draft !== emptyDraft) return {key, draft};
  const old = loadDraft(legacyKey);
  const pending = old.pending;
  const verified = pending && old.answer === pending.answer && pending.path_id === selection.pathId && pending.objective_id === selection.objectiveId &&
    pending.session_id === selection.sessionId && pending.question_id === question;
  return {key, draft: verified ? old : draft};
}

export function saveDraft(projectId: string, draft: Draft) {
  const key = 'studyroute.draft.' + projectId,
    data = JSON.stringify(draft);
  // 同一浏览器里的另一个标签页可以推进到下一题，本标签页仍能恢复自己的草稿。
  browserStore.tab.setItem(key, data);
  browserStore.local.setItem(key, data);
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
