export type ActivityLocation = { id: string; revision?: number };

export function selectedActivity(projectId: string): ActivityLocation | null {
  const stored = sessionStorage.getItem('studyroute.activity.selected.' + projectId);
  if (stored) {
    try {
      const value = JSON.parse(stored);
      if (typeof value?.id === 'string' && value.id) {
        return Number.isSafeInteger(value.revision) && value.revision > 0
          ? { id: value.id, revision: value.revision } : { id: value.id };
      }
    } catch {
      // An incomplete browser write can still have a legacy bookmark.
    }
  }
  const id = sessionStorage.getItem('studyroute.activity.current.' + projectId);
  if (!id) return null;
  const revision = Number(sessionStorage.getItem('studyroute.activity.revision.' + projectId));
  return Number.isSafeInteger(revision) && revision > 0 ? { id, revision } : { id };
}

export function rememberActivity(projectId: string, location: ActivityLocation, signal?: AbortSignal): boolean {
  if (signal?.aborted) return false;
  sessionStorage.setItem('studyroute.activity.selected.' + projectId, JSON.stringify(location));
  sessionStorage.removeItem('studyroute.activity.current.' + projectId);
  sessionStorage.removeItem('studyroute.activity.revision.' + projectId);
  return true;
}
