import { browserStore } from '../browserSession.ts';
import { useLayoutEffect, useRef } from 'react';
import { post, projectUrl } from '../api/client';
import { projectRoute, studyLink } from '../learning/navigation';
import { repeatableRequest } from './activityRequest';
import type { StudySelection } from './LearningPaths';

/** Discard late receipts after unmount, or after leaving a route that shares this view. */
export function useActivityView(route?: string) {
  const view = useRef<AbortSignal>(AbortSignal.abort());
  useLayoutEffect(() => {
    const controller = new AbortController();
    view.current = controller.signal;
    return () => controller.abort();
  }, [route]);
  return view;
}

export function rememberSelection(projectId: string, selection: StudySelection) {
  browserStore.tab.setItem('studyroute.selection.' + projectId, JSON.stringify(selection));
}

export function sessionFor(projectId: string, selection: StudySelection | null) {
  if (selection?.sessionId) return selection.sessionId;
  const key = 'studyroute.session.' + projectId + '.' + (selection?.objectiveId || '');
  const id = browserStore.tab.getItem(key) || crypto.randomUUID();
  browserStore.tab.setItem(key, id);
  return id;
}

export async function repeatablePost<T>(url: string, body: Record<string, unknown>) {
  return repeatableRequest('studyroute.command.' + url, body, id => post<T>(url, { ...body, request_id: id }));
}

export function rememberPaper(projectId: string, id: string, questionId?: string) {
  const key = projectUrl(projectId);
  browserStore.tab.setItem('studyroute.quiz.open.' + key, id);
  if (questionId) browserStore.tab.setItem('studyroute.quiz.question.' + key, questionId);
  else browserStore.tab.removeItem('studyroute.quiz.question.' + key);
}

export async function chapterQuiz(
  view: AbortSignal,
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
  const start = window.location.hash;
  const key = 'studyroute.chapter.quiz.' + route;
  const paper = await repeatableRequest(key, [body, source], id => {
    const spec = { ...body, request_id: id };
    return post<{ id: string }>(route, source ? { source, body: spec } : spec);
  }, 'encoded');
  // The server may finish saving after navigation. Only the initiating view can open the result.
  if (view.aborted || window.location.hash !== start) return;
  rememberPaper(projectId, paper.id);
  window.location.hash = studyLink(projectId, 'practice', projectRoute(start)?.origin);
}
