import { pageFetch } from '../browserSession.ts';
import type { components } from './generated';

type Schemas = components['schemas'];
export type ChatSettingsUpdate =
  | (Schemas['ChatWebSettingsUpdate'] & {web_search_enabled?: never})
  | (Schemas['LegacyChatWebSettingsUpdate'] & {web_mode?: never});
export type ActivityDraft = Omit<Schemas['Request'], 'request_id' | 'memory' | 'activity'> & (
  | {activity:'chat'; memory?: Schemas['Request']['memory']}
  | {activity:string; memory?: never}
);
export type Project = Schemas['Project'];
export type MaterialFormats = Schemas['MaterialFormats'];
export type MaterialPreview = MaterialFormats['previews'][string];
export type Material = Schemas['Material'];
export type Citation = Schemas['Citation'] & {citation_index?: number};
export type PageIssue = Schemas['PageIssue'];
export type QualityReport = Schemas['QualityReport'];
export type OcrPreview = Schemas['OcrPreview'];
export type Turn = Schemas['Turn'];
export type Snapshot = Schemas['Snapshot'];
export type ModelStatus = Schemas['ModelStatus'];

export const modelConfigurationText = (configured: boolean | undefined) =>
  configured === true ? '已配置' : configured === false ? '待配置' : '状态未知';

export const projectUrl = (id: string) => '/api/projects/' + encodeURIComponent(id);
/** Like runUrl, takes the project base returned by projectUrl. */
export function workspaceFileUrl(project: string, id: string, version: number): string {
  return project + '/workspace-files/' + encodeURIComponent(id) + '/versions/' + version;
}

type Edition = Pick<Citation, 'material_id' | 'version'>;
export function editionUrl(projectId: string, material: Edition) {
  return projectUrl(projectId) + '/materials/' + encodeURIComponent(material.material_id)
    + '/versions/' + encodeURIComponent(material.version);
}
export const pdfUrl = (projectId: string, material: Edition, page: number) =>
  editionUrl(projectId, material) + '/pdf#page=' + page;

export function pageToolUrl(edition: string, page: number, tool: 'region' | 'ocr', box?: Citation['box']) {
  const path = edition + '/pages/' + page + '/' + tool;
  if (!box) return path;
  const [left, top, right, bottom] = box;
  return path + '?' + new URLSearchParams({
    left: String(left), top: String(top), right: String(right), bottom: String(bottom),
  });
}

export function unitViewUrl(edition: string, unit: number, parser?: string | null,
                            passageId?: string, issue?: string | null) {
  const params = new URLSearchParams();
  if (parser) params.set('parser', parser);
  if (passageId) params.set('passage_id', passageId);
  if (issue) params.set('issue', issue);
  const anchor = passageId ? '#p-' + encodeURIComponent(passageId) : issue ? '#i-' + encodeURIComponent(issue) : '';
  return edition + '/units/' + unit + '/view' + (params.size ? '?' + params : '') + anchor;
}

export function imageToolUrl(edition: string, tool: 'view' | 'ocr', box?: Citation['box']) {
  const path = edition + (tool === 'ocr' ? '/image/ocr' : '/image');
  if (!box) return path;
  const [left, top, right, bottom] = box;
  return path + '?' + new URLSearchParams({
    left: String(left), top: String(top), right: String(right), bottom: String(bottom),
  });
}

export class ApiError extends Error {
  readonly status: number;
  constructor(status: number, detail: string) { super(detail); this.status = status; }
}

export async function request<T>(url: string, options?: RequestInit): Promise<T> {
  const response = await checkedResponse(url, options);
  return response.status === 204 ? undefined as T : await response.json() as T;
}

export async function checkedResponse(url: string, options?: RequestInit) {
  let response: Response;
  try { response = await pageFetch(url, options); }
  catch { throw new Error('连接中断。请确认 StudyRoute 正在运行后重试。'); }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const detail = typeof body.detail === 'string' ? body.detail : '请求未完成，请重试。';
    throw new ApiError(response.status, detail);
  }
  return response;
}

export function post<T>(url: string, body: unknown): Promise<T> {
  return request<T>(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
}
export function message(error: unknown): string {
  return error instanceof Error ? error.message : '操作未完成，请重试。';
}

export type TaskView = Schemas['TaskView'];
export type TaskList = Schemas['TaskList'];
export type TaskCommand = Schemas['TaskCommand'];
export type ChatRecipientStatus = Schemas['RecipientStatus'];

// FastAPI decodes path separators before matching a route. Keep legacy session
// IDs such as team/tasks in the query for history, listing and commands alike.
function chatUrl(pid: string, sid: string, tasks: boolean, suffix: string, query: Record<string,string>) {
  const params = new URLSearchParams();
  const slash = sid.includes('/');
  if (slash) params.set('session_id',sid);
  for (const [key,value] of Object.entries(query)) params.set(key,value);
  const path = slash ? (tasks ? '/chat-tasks' : '/chat-history')
    : '/chats/' + encodeURIComponent(sid) + (tasks ? '/tasks' : '');
  return projectUrl(pid) + path + suffix + (params.size ? '?' + params : '');
}

export function chatHistoryUrl(pid: string, sid: string, query: Record<string,string> = {}) {
  return chatUrl(pid,sid,false,'',query);
}

export function listTasks(pid: string, sid: string, signal?: AbortSignal): Promise<TaskList> {
  return request<TaskList>(chatUrl(pid,sid,true,'',{}), {signal, cache:'no-store'});
}

export function commandTask(pid: string, sid: string, cmd: TaskCommand): Promise<TaskView> {
  const suffix = '/' + encodeURIComponent(cmd.task_id) + '/commands';
  return post<TaskView>(chatUrl(pid,sid,true,suffix,{}), cmd);
}
