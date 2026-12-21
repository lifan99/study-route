import { useCallback, useEffect, useRef, useState } from 'react';
import { message, projectUrl, request } from '../api/client';
import { chatLink } from '../learning/navigation';

export type ChatSession = {
  session_id: string | null;
  legacy_id: string | null;
  title: string;
};
export type SessionPage = {sessions: ChatSession[]; before: number | null};
export type ChatSessions = {
  sessions: ChatSession[];
  before: number | null;
  loading: boolean;
  error: string;
  more(): Promise<void>;
  create(tab?: string | null, options?: {replace?: boolean}): Promise<void>;
  refresh(): void;
};

function sessionKey(session: ChatSession) {
  return session.session_id ? 'chat:' + session.session_id : 'legacy:' + session.legacy_id;
}

function mergeSessions(old: ChatSession[], next: ChatSession[]) {
  const seen = new Set(old.map(sessionKey));
  return [...old, ...next.filter(session => !seen.has(sessionKey(session)))];
}

/** One lazy paged list per project; the shell passes it to the rail and chat. */
export function useChatSessions(project: string, readOnly: boolean): ChatSessions {
  const endpoint = projectUrl(project) + '/chats';
  const [generation, setGeneration] = useState(0);
  const [state, setState] = useState<{sessions: ChatSession[]; before: number | null; loading: boolean; error: string}>({
    sessions: [], before: null, loading: true, error: '',
  });
  const scope = useRef<AbortController | null>(null);
  const alive = useRef(true);
  const creating = useRef<AbortController | null>(null);
  const moreBusy = useRef(false);
  const currentProject = useRef(project);
  currentProject.current = project;

  // A send receipt refreshes the list. Only leaving this workspace cancels a create.
  useEffect(() => () => { creating.current?.abort(); }, [endpoint]);

  useEffect(() => {
    alive.current = true;
    const controller = new AbortController();
    scope.current = controller;
    const {signal} = controller;
    setState(old => ({...old, loading: true, error: ''}));
    request<SessionPage>(endpoint, {signal}).then(page => {
      if (signal.aborted || !alive.current) return;
      setState(old => ({
        sessions: Array.isArray(page?.sessions) ? page.sessions : old.sessions,
        before: page?.before ?? null,
        loading: false,
        error: '',
      }));
    }).catch(err => {
      if (signal.aborted || !alive.current) return;
      setState(old => ({...old, loading: false, error: message(err)}));
    });
    return () => {
      alive.current = false;
      controller.abort();
      if (scope.current === controller) scope.current = null;
    };
  }, [endpoint, generation]);

  const refresh = useCallback(() => setGeneration(value => value + 1), []);

  const more = useCallback(async () => {
    const cursor = state.before;
    const signal = scope.current?.signal;
    if (cursor === null || !signal || signal.aborted || moreBusy.current) return;
    const address = window.location.hash;
    const owner = project;
    moreBusy.current = true;
    try {
      const page = await request<SessionPage>(endpoint + '?before=' + encodeURIComponent(String(cursor)), {signal});
      if (signal.aborted || !alive.current || currentProject.current !== owner ||
          window.location.hash !== address) return;
      setState(old => old.before !== cursor ? old : ({
        ...old,
        sessions: mergeSessions(old.sessions, Array.isArray(page?.sessions) ? page.sessions : []),
        before: page?.before ?? null,
        error: '',
      }));
    } catch (err) {
      if (signal.aborted || !alive.current) return;
      setState(old => ({...old, error: message(err)}));
    } finally {
      moreBusy.current = false;
    }
  }, [endpoint, project, state.before]);

  const create = useCallback(async (tab?: string | null, options?: {replace?: boolean}) => {
    if (!alive.current || readOnly || creating.current) return;
    const controller = new AbortController();
    creating.current = controller;
    const {signal} = controller;
    const address = window.location.hash;
    const owner = project;
    try {
      const result = await request<{session_id: string}>(endpoint, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}', signal,
      });
      if (signal.aborted || !alive.current || currentProject.current !== owner) return;
      if (!result?.session_id) throw new Error('未能创建新对话。');
      // A late create must never pull a writer away from the page they chose.
      if (window.location.hash !== address) return;
      setState(old => ({
        ...old,
        error: '',
        sessions: old.sessions.some(session => session.session_id === result.session_id)
          ? old.sessions
          : [{session_id: result.session_id, legacy_id: null, title: '新对话'}, ...old.sessions],
      }));
      const href = chatLink(project, result.session_id, undefined, tab);
      if (options?.replace) window.location.replace(href);
      else window.location.hash = href;
    } catch (err) {
      if (!signal.aborted && alive.current) {
        setState(old => ({...old, error: message(err)}));
      }
      throw err;
    } finally {
      creating.current = null;
    }
  }, [endpoint, project, readOnly]);

  return {sessions: state.sessions, before: state.before, loading: state.loading, error: state.error, more, create, refresh};
}


/** Reuse the session hook's guarded create path from any shell action. */
export function useNewChat(sessions: ChatSessions, readOnly = false) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const creating = useRef(false);
  const createSession = sessions.create;
  const clearError = useCallback(() => setError(''), []);
  const newChat = useCallback(async () => {
    if (creating.current || readOnly) return;
    creating.current = true;
    setBusy(true);
    setError('');
    try {
      await createSession();
    } catch (err) {
      setError(message(err));
    } finally {
      creating.current = false;
      setBusy(false);
    }
  }, [createSession, readOnly]);
  return {newChat, newChatBusy:busy, newChatError:error, clearNewChatError:clearError};
}
