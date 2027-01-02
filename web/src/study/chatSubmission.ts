import { browserStore } from '../browserSession.ts';
import type { TaskCommand } from '../api/client';

type SubmissionOrigin = 'thread' | 'activity';

/** A tab-local receipt survives reloads until the submitted chat is linked to its saved activity. */
export type ChatSubmission = {
  id: string;
  sessionId: string;
  body: Record<string, unknown>;
  origin?: SubmissionOrigin;
  runId?: string;
};

const projectPrefix = (projectId: string) => 'studyroute.chat.submission:' + encodeURIComponent(projectId) + ':';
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
      || (saved.origin !== undefined && saved.origin !== 'thread' && saved.origin !== 'activity')
      || (saved.runId !== undefined && (typeof saved.runId !== 'string' || !saved.runId))) return null;
    return saved;
  } catch {
    return null;
  }
}

export function listChatSubmissions(storage: Storage, projectId: string, origin?: SubmissionOrigin): ChatSubmission[] {
  const pending: ChatSubmission[] = [];
  for (let i = 0; i < storage.length; i++) {
    const key = storage.key(i);
    if (!key?.startsWith(projectPrefix(projectId))) continue;
    const saved = read(storage, key);
    // The originating view owns retries and reconciliation. Older receipts have no origin.
    if (origin && saved?.origin && saved.origin !== origin) continue;
    if (saved && key === receiptKey(storage, projectId, saved)) pending.push(saved);
  }
  return pending;
}

export function startChatSubmission(
  storage: Storage, projectId: string, body: Record<string, unknown>, origin: SubmissionOrigin, tabSession?: string,
): ChatSubmission {
  // Old activities may regenerate without a server-side session ID. Only the local key needs one.
  const sessionId = body.session_id ?? tabSession;
  if (body.activity !== 'chat' || typeof sessionId !== 'string' || !sessionId) {
    throw new Error('缺少聊天会话，未发送');
  }
  const saved = {id: crypto.randomUUID(), sessionId, body, origin};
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
  const key = 'studyroute.chat.commands.' + JSON.stringify([project,session]);
  function list(): TaskCommand[] {
    try {
      const value = JSON.parse(browserStore.tab.getItem(key) ?? '[]');
      return Array.isArray(value) ? value.filter(c => c && typeof c.task_id === 'string'
        && typeof c.command_id === 'string' && Number.isInteger(c.expected_revision)) : [];
    } catch { return []; }
  }
  function save(commands: TaskCommand[]) {
    if (commands.length) browserStore.tab.setItem(key, JSON.stringify(commands));
    else browserStore.tab.removeItem(key);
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

export type ChatDraft = {
  prompt:string;
  memory?:boolean;
  materialsOnly?:boolean;
  recipientRevision?:string;
  limits?:NonNullable<TaskCommand['limits']>;
  editions?:Record<string,string>;
};

type Drafts = {current:ChatDraft; saved:ChatDraft[]};

// A late admission error must not discard the next draft typed in the meantime.
// These are editable, tab-local drafts, never requests to replay on reconnect.
export function chatDrafts(storage:Storage, project:string, session:string) {
  const suffix = JSON.stringify([project,session]);
  const key = 'studyroute.chat.composer.' + suffix;
  const legacy = 'studyroute.chat.draft.' + suffix;
  function load():Drafts {
    const raw = storage.getItem(key);
    if (raw) {
      try {
        const state:Drafts = JSON.parse(raw);
        if (typeof state?.current?.prompt === 'string' && Array.isArray(state.saved)) return state;
      } catch { /* A previous browser entry may not be readable. */ }
    }
    return {current:{prompt:storage.getItem(legacy) || ''}, saved:[]};
  }
  function save(value:Drafts) {
    storage.setItem(key,JSON.stringify(value));
    storage.removeItem(legacy);
    return value;
  }
  // Always preserve drafts returned by earlier requests, even if their
  // original chat view was replaced while the request was in flight.
  function replace(current:ChatDraft) {
    return save({...load(),current});
  }
  function discard(index:number) {
    const state = load();
    state.saved.splice(index,1);
    return save(state);
  }
  function occupied(draft:ChatDraft) {
    return !!(draft.prompt || draft.limits || draft.memory !== undefined || draft.editions || draft.materialsOnly);
  }
  function keepUnsent(draft: ChatDraft) {
    const state = load();
    if (JSON.stringify(state.current) === JSON.stringify(draft)) return;
    save({...state, saved:[...state.saved, draft]});
    window.dispatchEvent(new Event(key));
  }
  function restore(sent:ChatSubmission) {
    const state = load();
    const body = sent.body;
    const draft:ChatDraft = {
      prompt:String(body.prompt ?? ''), memory:body.memory !== false,
      materialsOnly:body.materials_only === true || undefined,
      recipientRevision:body.recipient_revision as string | undefined,
      limits:body.limits as ChatDraft['limits'],
      editions:body.editions as ChatDraft['editions'],
    };
    return save(occupied(state.current)
      ? {...state,saved:[...state.saved,draft]}
      : {...state,current:draft});
  }
  function edit(index:number) {
    const {current,saved} = load();
    const [draft] = saved.splice(index,1);
    if (occupied(current)) saved.push(current);
    return save({current:draft,saved});
  }
  // A storage event does not fire in the window that wrote sessionStorage.
  // Notify only the current view of this project and session, without payloads.
  function subscribe(update:()=>void) {
    window.addEventListener(key,update);
    return () => window.removeEventListener(key,update);
  }
  function clear() {
    storage.removeItem(key);
    storage.removeItem(legacy);
  }
  return {load,replace,restore,keepUnsent,edit,discard,subscribe,clear,notify:() => window.dispatchEvent(new Event(key))};
}
