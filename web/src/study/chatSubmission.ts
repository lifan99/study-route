/** A tab-local receipt survives reloads until the submitted chat is linked to its saved activity. */
export type ChatSubmission = {
  id: string;
  sessionId: string;
  body: Record<string, unknown>;
  runId?: string;
};

const projectPrefix = (projectId: string) => 'zhibu.chat.submission:' + encodeURIComponent(projectId) + ':';
const sessionKey = (projectId: string, sessionId: string) => projectPrefix(projectId) + encodeURIComponent(sessionId);

function read(storage: Storage, key: string): ChatSubmission | null {
  try {
    const saved = JSON.parse(storage.getItem(key) ?? 'null');
    if (typeof saved?.id !== 'string' || !saved.id || typeof saved.sessionId !== 'string'
      || !saved.sessionId || saved.body?.activity !== 'chat'
      || (saved.body.session_id != null && saved.body.session_id !== saved.sessionId)
      || (saved.runId !== undefined && (typeof saved.runId !== 'string' || !saved.runId))) return null;
    return saved;
  } catch {
    return null;
  }
}

export function listChatSubmissions(storage: Storage, projectId: string): ChatSubmission[] {
  const pending: ChatSubmission[] = [];
  for (let i = 0; i < storage.length; i++) {
    const key = storage.key(i);
    if (!key?.startsWith(projectPrefix(projectId))) continue;
    const saved = read(storage, key);
    if (saved && key === sessionKey(projectId, saved.sessionId)) pending.push(saved);
  }
  return pending;
}

export function startChatSubmission(
  storage: Storage, projectId: string, body: Record<string, unknown>, tabSession?: string,
): ChatSubmission {
  // Old activities may regenerate without a server-side session ID. Only the local key needs one.
  const sessionId = body.session_id ?? tabSession;
  if (body.activity !== 'chat' || typeof sessionId !== 'string' || !sessionId) {
    throw new Error('缺少聊天会话，未发送');
  }
  const key = sessionKey(projectId, sessionId);
  if (read(storage, key)) throw new Error('上一条发送仍待确认，请先查看或处理该消息');
  const saved = {id: crypto.randomUUID(), sessionId, body};
  const encoded = JSON.stringify(saved);
  storage.setItem(key, encoded);
  return JSON.parse(encoded);
}

export function acceptChatReceipt(
  storage: Storage, projectId: string, sent: ChatSubmission, runId: string,
): ChatSubmission | null {
  const key = sessionKey(projectId, sent.sessionId);
  const current = read(storage, key);
  if (current?.id !== sent.id || !runId || (current.runId && current.runId !== runId)) return null;
  const received = {...current, runId};
  storage.setItem(key, JSON.stringify(received));
  return received;
}

export function clearChatSubmission(storage: Storage, projectId: string, sent: ChatSubmission) {
  const key = sessionKey(projectId, sent.sessionId);
  if (read(storage, key)?.id === sent.id) storage.removeItem(key);
}
