import { browserStore } from '../browserSession.ts';
import { checkedResponse, projectUrl, request } from '../api/client';

export type Library = {id: string; name: string};
export type LibraryList = {libraries: Library[]; default_library_ids: string[]};
export type LibrarySelection = {mode: 'inherit' | 'selected' | 'none'; library_ids: string[]};
export const librariesUrl = (project: string) => projectUrl(project) + '/library-access';

export function putJson<T>(url: string, body: unknown) {
  return request<T>(url, {
    method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
  });
}

export async function readChatSelection(endpoint: string, signal: AbortSignal) {
  const response = await checkedResponse(endpoint, {signal, cache:'no-store'});
  return {choice: await response.json() as LibrarySelection, tag: response.headers.get('ETag')};
}

// A navigation to files and back can remount the picker while its PUT is in flight.
// Track only outstanding requests in this document, never a desired choice to replay.
const pending = new Map<string, number>();
export const selectionPending = (endpoint: string) => pending.has(endpoint);
export const selectionChanged = 'studyroute.chat-library.changed';

export async function saveChatSelection(endpoint: string, choice: LibrarySelection, tag: string | null) {
  if (!tag) throw new Error('无法确认选库版本，请重新读取后再保存。');
  pending.set(endpoint, (pending.get(endpoint) ?? 0) + 1);
  try {
    const response = await checkedResponse(endpoint, {
      method:'PUT', headers:{'Content-Type':'application/json', 'If-Match':tag},
      body:JSON.stringify(choice),
    });
    // Finish the PUT response before the follow-up GET or a page reload.
    await response.json();
    // Only invalidate other views. Never publish a response as authoritative state.
    try {
      browserStore.local.setItem(selectionChanged, JSON.stringify({endpoint, nonce:crypto.randomUUID()}));
    } catch { /* With storage disabled, returning to the tab will still reload. */ }
    window.dispatchEvent(new CustomEvent(selectionChanged, {detail:endpoint}));
    return response.headers.get('ETag');
  } finally {
    const remaining = pending.get(endpoint)! - 1;
    if (remaining) pending.set(endpoint, remaining);
    else pending.delete(endpoint);
  }
}
