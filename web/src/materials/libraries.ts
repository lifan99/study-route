import { projectUrl, request } from '../api/client';

export type Library = {id: string; name: string};
export type LibraryList = {libraries: Library[]; default_library_ids: string[]};
export type LibrarySelection = {mode: 'inherit' | 'selected' | 'none'; library_ids: string[]};
export const librariesUrl = (project: string) => projectUrl(project) + '/library-access';

export function putJson<T>(url: string, body: unknown) {
  return request<T>(url, {
    method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
  });
}
