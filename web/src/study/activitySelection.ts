export type ActivityLocation = { id: string; revision?: number };

export function selectedActivity(projectId: string): ActivityLocation | null {
  const stored = sessionStorage.getItem('zhibu.activity.selected.' + projectId);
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
  const id = sessionStorage.getItem('zhibu.activity.current.' + projectId);
  if (!id) return null;
  const revision = Number(sessionStorage.getItem('zhibu.activity.revision.' + projectId));
  return Number.isSafeInteger(revision) && revision > 0 ? { id, revision } : { id };
}

export function rememberActivity(projectId: string, location: ActivityLocation, signal?: AbortSignal): boolean {
  if (signal?.aborted) return false;
  sessionStorage.setItem('zhibu.activity.selected.' + projectId, JSON.stringify(location));
  sessionStorage.removeItem('zhibu.activity.current.' + projectId);
  sessionStorage.removeItem('zhibu.activity.revision.' + projectId);
  return true;
}
