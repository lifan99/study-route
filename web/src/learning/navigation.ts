import { useSyncExternalStore } from 'react';

export type ProjectView = 'chat' | 'path' | 'study' | 'records' | 'practice' | 'library' | 'activities' | 'organizer';

export const projectLink = (id: string, view: ProjectView = 'chat') =>
  '#/projects/' + encodeURIComponent(id) + '/' + view;

export function chatLink(project: string, session: string, message?: string) {
  const params = new URLSearchParams({session});
  if (message) params.set('message', message);
  return projectLink(project) + '?' + params;
}

function subscribe(notify: () => void) {
  window.addEventListener('hashchange', notify);
  return () => window.removeEventListener('hashchange', notify);
}

function projectRoute(hash: string) {
  const [pathname, search] = hash.split('?');
  const match = /^#\/projects\/([^/#]+)(?:\/(chat|path|study|records|practice|library|activities|organizer))?$/.exec(pathname);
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
    const session = view === 'chat' ? params.get('session') : null;
    return {
      id, view, params,
      session: session && /^[\w-]{1,128}$/.test(session) ? session : null,
      href: projectLink(id, view) + (returnParams.size ? '?' + returnParams : ''),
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
