import { useSyncExternalStore } from 'react';

export type ProjectView = 'path' | 'study' | 'records' | 'practice' | 'library' | 'activities' | 'organizer';

export const projectLink = (id: string, view: ProjectView = 'path') =>
  '#/projects/' + encodeURIComponent(id) + '/' + view;

function subscribe(notify: () => void) {
  window.addEventListener('hashchange', notify);
  return () => window.removeEventListener('hashchange', notify);
}

export function useLearningRoute() {
  const hash = useSyncExternalStore(subscribe, () => window.location.hash);
  if (!hash || hash === '#/' || hash === '#') return { view: 'home' } as const;
  if (hash === '#/new') return { view: 'new' } as const;
  const match = /^#\/projects\/([^/]+)\/(path|study|records|practice|library|activities|organizer)$/.exec(hash);
  if (match) {
    try {
      return { id: decodeURIComponent(match[1]), view: match[2] as ProjectView };
    } catch {
      /* A malformed bookmark opens the recovery screen. */
    }
  }
  return { view: 'missing' } as const;
}
