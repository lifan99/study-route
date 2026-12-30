import { privatePage } from '../browserSession.ts';
import { useSyncExternalStore } from 'react';

export type ProjectView = 'chat' | 'learn' | 'path' | 'study' | 'records' | 'practice' | 'library' | 'libraries' | 'activities' | 'organizer';

// Only the views that really own sub-pages accept a tab. The URL keeps the
// original project/view pair so a saved section never remounts the workspace.
const projectTabs: Partial<Record<ProjectView, readonly string[]>> = {
  libraries: ['allow'],
  library: ['notebook'],
  activities: ['works'],
  organizer: ['calendar', 'mem', 'imports', 'refs'],
  chat: ['jobs', 'workfiles'],
};
export const settingTabs = ['net', 'habit'] as const;

function projectTab(view: ProjectView, tab?: string | null) {
  return tab && projectTabs[view]?.includes(tab) ? tab : null;
}

function settingTab(tab?: string | null) {
  return tab && (settingTabs as readonly string[]).includes(tab) ? tab : null;
}

export const projectLink = (id: string, view: ProjectView = 'chat') =>
  '#/projects/' + encodeURIComponent(id) + '/' + view;

export function sectionLink(href: string, tab: string) {
  const [base, query = ''] = href.split('?');
  const params = new URLSearchParams(query);
  if (tab) params.set('tab', tab);
  else params.delete('tab');
  return base + (params.size ? '?' + params : '');
}

export function chatLink(project: string, session: string, message?: string, tab?: string | null) {
  const params = new URLSearchParams({session});
  if (message) params.set('message', message);
  const safeTab = projectTab('chat', tab);
  if (safeTab) params.set('tab', safeTab);
  return projectLink(project) + '?' + params;
}

export type ChatOrigin = {project: string; session: string; message?: string; topic?: string; receipt?: string};

function setChatOriginParams(params: URLSearchParams, project: string, origin?: ChatOrigin) {
  if (origin?.project === project && origin.session) {
    params.set('fromProject', project);
    params.set('fromSession', origin.session);
    if (origin.message) params.set('fromMessage', origin.message);
    if (!privatePage && origin.topic?.trim()) params.set('topic', origin.topic.trim().slice(0, 120));
  }
}

export function studyLink(project: string, view: ProjectView, origin?: ChatOrigin,
  options: {handoff?: boolean; create?: boolean; pathId?: string | null; tab?: string | null} = {}) {
  const params = new URLSearchParams();
  if (view === 'path' && options.create) params.set('new', '1');
  if (view === 'learn' && options.handoff) {
    params.set('handoff', '1');
    if (origin?.project === project && origin.receipt) params.set('receipt', origin.receipt);
  }
  if (view === 'learn' && options.pathId) params.set('path_id', options.pathId);
  setChatOriginParams(params, project, origin);
  const safeTab = projectTab(view, options.tab);
  if (safeTab) params.set('tab', safeTab);
  return projectLink(project, view) + (params.size ? '?' + params : '');
}

export function chatOrigin(project: string, params: URLSearchParams): ChatOrigin | undefined {
  const session = params.get('fromSession');
  if (params.get('fromProject') !== project || !session) return;
  return {project, session, message: params.get('fromMessage') || undefined,
    receipt: params.get('handoff') === '1' ? params.get('receipt') ?? undefined : undefined,
    topic: privatePage ? undefined : params.get('topic')?.slice(0, 120) || undefined};
}

function subscribe(notify: () => void) {
  // A quick Back can commit before the previous hashchange is dispatched.
  // Read the route at popstate too, so a confirmed departure unmounts the editor.
  window.addEventListener('popstate', notify);
  window.addEventListener('hashchange', notify);
  return () => {
    window.removeEventListener('popstate', notify);
    window.removeEventListener('hashchange', notify);
  };
}

export function projectRoute(hash: string) {
  const [pathname, search] = hash.split('?');
  const match = /^#\/projects\/([^/#]+)(?:\/(chat|learn|path|study|records|practice|library|libraries|activities|organizer))?$/.exec(pathname);
  if (!match) return;
  try {
    const id = decodeURIComponent(match[1]);
    const view = (match[2] || 'chat') as ProjectView;
    const params = new URLSearchParams(search);
    const tab = projectTab(view, params.get('tab'));
    const returnParams = new URLSearchParams();
    const keys = view === 'chat' ? ['session', 'message'] : view === 'activities' ? ['run'] : [];
    for (const key of keys) {
      const value = params.get(key);
      if (value) returnParams.set(key, value);
    }
    const origin = chatOrigin(id, params);
    if (view === 'activities') setChatOriginParams(returnParams, id, origin);
    if (tab) returnParams.set('tab', tab);
    const pathId = view === 'learn' ? params.get('path_id') : null;
    const handoff = view === 'learn' && params.get('handoff') === '1';
    const create = view === 'path' && params.get('new') === '1';
    const href = view === 'chat' || view === 'activities'
      ? projectLink(id, view) + (returnParams.size ? '?' + returnParams : '')
      : studyLink(id, view, origin, {pathId, create, handoff, tab});
    const session = view === 'chat' ? params.get('session') : null;
    return {
      id, view, params, pathId, create, handoff, origin, tab,
      session: session && session.length <= 128 ? session : null,
      href,
    };
  } catch {
    // A malformed bookmark opens the recovery screen.
  }
}

export function settingsLink(returnTo?: { href: string }, tab?: string | null) {
  const params = new URLSearchParams();
  if (returnTo) params.set('return', returnTo.href);
  const safeTab = settingTab(tab);
  if (safeTab) params.set('tab', safeTab);
  return '#/settings' + (params.size ? '?' + params : '');
}

export function useLearningRoute() {
  const hash = useSyncExternalStore(subscribe, () => window.location.hash);
  if (!hash) return { view: 'default' } as const;
  if (hash === '#/' || hash === '#') return { view: 'home' } as const;
  if (hash === '#/new') return { view: 'new' } as const;
  const [pathname, search] = hash.split('?');
  if (pathname === '#/settings') {
    const params = new URLSearchParams(search);
    const returnTo = projectRoute(params.get('return') || '');
    return { view: 'settings', returnTo, tab: settingTab(params.get('tab')) } as const;
  }
  return projectRoute(hash) ?? { view: 'missing' } as const;
}
