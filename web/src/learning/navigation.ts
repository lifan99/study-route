import { useSyncExternalStore } from 'react';

export type ProjectView = 'chat' | 'learn' | 'path' | 'study' | 'records' | 'practice' | 'library' | 'libraries' | 'activities' | 'organizer';

export const projectLink = (id: string, view: ProjectView = 'chat') =>
  '#/projects/' + encodeURIComponent(id) + '/' + view;

export function chatLink(project: string, session: string, message?: string) {
  const params = new URLSearchParams({session});
  if (message) params.set('message', message);
  return projectLink(project) + '?' + params;
}

export type ChatOrigin = {project: string; session: string; message?: string; topic?: string; receipt?: string};

function setChatOriginParams(params: URLSearchParams, project: string, origin?: ChatOrigin) {
  if (origin?.project === project && origin.session) {
    params.set('fromProject', project);
    params.set('fromSession', origin.session);
    if (origin.message) params.set('fromMessage', origin.message);
    if (origin.topic?.trim()) params.set('topic', origin.topic.trim().slice(0, 120));
  }
}

export function studyLink(project: string, view: ProjectView, origin?: ChatOrigin,
  options: {handoff?: boolean; create?: boolean; pathId?: string | null} = {}) {
  const params = new URLSearchParams();
  if (view === 'path' && options.create) params.set('new', '1');
  if (view === 'learn' && options.handoff) {
    params.set('handoff', '1');
    if (origin?.project === project && origin.receipt) params.set('receipt', origin.receipt);
  }
  if (view === 'learn' && options.pathId) params.set('path_id', options.pathId);
  setChatOriginParams(params, project, origin);
  return projectLink(project, view) + (params.size ? '?' + params : '');
}

export function chatOrigin(project: string, params: URLSearchParams): ChatOrigin | undefined {
  const session = params.get('fromSession');
  if (params.get('fromProject') !== project || !session) return;
  return {project, session, message: params.get('fromMessage') || undefined,
    receipt: params.get('handoff') === '1' ? params.get('receipt') ?? undefined : undefined,
    topic: params.get('topic')?.slice(0, 120) || undefined};
}

function subscribe(notify: () => void) {
  window.addEventListener('hashchange', notify);
  return () => window.removeEventListener('hashchange', notify);
}

export function projectRoute(hash: string) {
  const [pathname, search] = hash.split('?');
  const match = /^#\/projects\/([^/#]+)(?:\/(chat|learn|path|study|records|practice|library|libraries|activities|organizer))?$/.exec(pathname);
  if (!match) return;
  try {
    const id = decodeURIComponent(match[1]);
    const view = (match[2] || 'chat') as ProjectView;
    const params = new URLSearchParams(search);
    const returnParams = new URLSearchParams();
    const keys = view === 'chat' ? ['session', 'message'] : view === 'activities' ? ['run'] : [];
    for (const key of keys) {
      const value = params.get(key);
      if (value) returnParams.set(key, value);
    }
    const origin = chatOrigin(id, params);
    if (view === 'activities') setChatOriginParams(returnParams, id, origin);
    const pathId = view === 'learn' ? params.get('path_id') : null;
    const handoff = view === 'learn' && params.get('handoff') === '1';
    const create = view === 'path' && params.get('new') === '1';
    const href = view === 'chat' || view === 'activities'
      ? projectLink(id, view) + (returnParams.size ? '?' + returnParams : '')
      : studyLink(id, view, origin, {pathId, create, handoff});
    const session = view === 'chat' ? params.get('session') : null;
    return {
      id, view, params, pathId, create, handoff, origin,
      session: session && /^[\w-]{1,128}$/.test(session) ? session : null,
      href,
    };
  } catch {
    // A malformed bookmark opens the recovery screen.
  }
}

export function settingsLink(returnTo?: { href: string }) {
  return '#/settings' + (returnTo ? '?' + new URLSearchParams({ return: returnTo.href }) : '');
}

export function useLearningRoute() {
  const hash = useSyncExternalStore(subscribe, () => window.location.hash);
  if (!hash || hash === '#/' || hash === '#') return { view: 'home' } as const;
  if (hash === '#/new') return { view: 'new' } as const;
  const [pathname, search] = hash.split('?');
  if (pathname === '#/settings') {
    const returnTo = projectRoute(new URLSearchParams(search).get('return') || '');
    return { view: 'settings', returnTo } as const;
  }
  return projectRoute(hash) ?? { view: 'missing' } as const;
}
