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

export function useLearningRoute() {
  const hash = useSyncExternalStore(subscribe, () => window.location.hash);
  if (!hash || hash === '#/' || hash === '#') return { view: 'home' } as const;
  if (hash === '#/new') return { view: 'new' } as const;
  const [pathname, search] = hash.split('?');
  const params = new URLSearchParams(search);
  const match = /^#\/projects\/([^/]+)(?:\/(chat|path|study|records|practice|library|activities|organizer))?$/.exec(pathname);
  if (match) {
    try {
      return { id: decodeURIComponent(match[1]), view: (match[2] || 'chat') as ProjectView, params };
    } catch {
      /* A malformed bookmark opens the recovery screen. */
    }
  }
  return { view: 'missing' } as const;
}
