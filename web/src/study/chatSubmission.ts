import type { TaskCommand } from '../api/client';

/** A tab-local receipt survives reloads until the submitted chat is linked to its saved activity. */
export type ChatSubmission = {
  id: string;
  sessionId: string;
  body: Record<string, unknown>;
  runId?: string;
};

const projectPrefix = (projectId: string) => 'zhibu.chat.submission:' + encodeURIComponent(projectId) + ':';
const sessionKey = (projectId: string, sessionId: string) => projectPrefix(projectId) + encodeURIComponent(sessionId);

// Old tabs used just the session key. Only the matching request may consume it.
function receiptKey(storage: Storage, project: string, sent: ChatSubmission) {
  const old = sessionKey(project, sent.sessionId);
  return read(storage, old)?.id === sent.id ? old : old + ':' + encodeURIComponent(sent.id);
}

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
    if (saved && key === receiptKey(storage, projectId, saved)) pending.push(saved);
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
  const saved = {id: crypto.randomUUID(), sessionId, body};
  const key = receiptKey(storage, projectId, saved);
  const encoded = JSON.stringify(saved);
  storage.setItem(key, encoded);
  return JSON.parse(encoded);
}

export function acceptChatReceipt(
  storage: Storage, projectId: string, sent: ChatSubmission, runId: string,
): ChatSubmission | null {
  const key = receiptKey(storage, projectId, sent);
  const current = read(storage, key);
  if (current?.id !== sent.id || !runId || (current.runId && current.runId !== runId)) return null;
  const received = {...current, runId};
  storage.setItem(key, JSON.stringify(received));
  return received;
}

export function clearChatSubmission(storage: Storage, projectId: string, sent: ChatSubmission) {
  const key = receiptKey(storage, projectId, sent);
  if (read(storage, key)?.id === sent.id) storage.removeItem(key);
}

// Task commands have their own idempotency keys. Only the user can retry a
// command. Tool responses (including write approvals) are never stored here.
export function taskCommands(project: string, session: string) {
  const key = 'zhibu.chat.commands.' + JSON.stringify([project,session]);
  function list(): TaskCommand[] {
    try {
      const value = JSON.parse(sessionStorage.getItem(key) ?? '[]');
      return Array.isArray(value) ? value.filter(c => c && typeof c.task_id === 'string'
        && typeof c.command_id === 'string' && Number.isInteger(c.expected_revision)) : [];
    } catch { return []; }
  }
  function save(commands: TaskCommand[]) {
    if (commands.length) sessionStorage.setItem(key, JSON.stringify(commands));
    else sessionStorage.removeItem(key);
  }
  return {
    list,
    remember(cmd: TaskCommand) {
      const prior = list();
      if (!prior.some(c => c.command_id === cmd.command_id)) save([...prior, cmd]);
    },
    forget(id: string) { save(list().filter(c => c.command_id !== id)); },
  };
}
