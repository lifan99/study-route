import { useLayoutEffect, useRef } from 'react';
import { post, projectUrl } from '../api/client';
import { projectRoute, studyLink } from '../learning/navigation';
import { repeatableRequest } from './activityRequest';
import type { StudySelection } from './LearningPaths';

/** Once the view closes, its late receipts cannot select a run or navigate. */
export function useActivityView() {
  const view = useRef<AbortSignal>(AbortSignal.abort());
  useLayoutEffect(() => {
    const controller = new AbortController();
    view.current = controller.signal;
    return () => controller.abort();
  }, []);
  return view;
}

export function rememberSelection(projectId: string, selection: StudySelection) {
  sessionStorage.setItem('studyroute.selection.' + projectId, JSON.stringify(selection));
}

export function sessionFor(projectId: string, selection: StudySelection | null) {
  if (selection?.sessionId) return selection.sessionId;
  const key = 'studyroute.session.' + projectId + '.' + (selection?.objectiveId || '');
  const id = sessionStorage.getItem(key) || crypto.randomUUID();
  sessionStorage.setItem(key, id);
  return id;
}

export async function repeatablePost<T>(url: string, body: Record<string, unknown>) {
  return repeatableRequest('studyroute.command.' + url, body, id => post<T>(url, { ...body, request_id: id }));
}

export function rememberPaper(projectId: string, id: string, questionId?: string) {
  const key = projectUrl(projectId);
  sessionStorage.setItem('studyroute.quiz.open.' + key, id);
  if (questionId) sessionStorage.setItem('studyroute.quiz.question.' + key, questionId);
  else sessionStorage.removeItem('studyroute.quiz.question.' + key);
}

export async function chapterQuiz(
  projectId: string,
  route: string,
  objective: string,
  materials: string[],
  source?: object,
) {
  const body = {
    objective_id: objective,
    material_ids: materials,
    count: 1,
    question_types: ['choice'],
    difficulty: 'medium',
  };
  // Reading accepts a location and a quiz specification in the same HTTP body.
  const key = 'studyroute.chapter.quiz.' + route;
  const paper = await repeatableRequest(key, [body, source], id => {
    const spec = { ...body, request_id: id };
    return post<{ id: string }>(route, source ? { source, body: spec } : spec);
  }, 'encoded');
  rememberPaper(projectId, paper.id);
  window.location.hash = studyLink(projectId, 'practice', projectRoute(window.location.hash)?.origin);
}
