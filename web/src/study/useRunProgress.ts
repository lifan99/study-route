import { browserStore } from '../browserSession.ts';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ApiError, commandTask, listTasks, message, projectUrl, request,
  type ChatRecipientStatus, type TaskCommand, type TaskView } from '../api/client';
import { taskCommands } from './chatSubmission';
import { consumeEvents, readRunUpdates, restorePosition, runUrl, type RunKind, type RunPage } from './runProgress';

export function useRunProgress(project: string, kind: RunKind, id: string | null) {
  const key = id ? 'studyroute.run.cursor.' + runUrl(project, kind, id) : '';
  const [observed, setObserved] = useState<{key: string; generation: number; page: RunPage; events: RunPage['events']} | null>(null);
  const [failure, setFailure] = useState<{key: string; text: string} | null>(null);
  const [generation, setGeneration] = useState(0);
  const reconnect = useCallback(() => setGeneration(n => n + 1), []);
  useEffect(() => {
    if (!id) return;
    const controller = new AbortController();
    const {signal} = controller;
    let timer: ReturnType<typeof setTimeout>;
    let position = restorePosition(browserStore.tab.getItem(key));

    async function observe(runId: string) {
      try {
        const page = await readRunUpdates(project, kind, runId, position.cursor, signal, next => {
          position = consumeEvents(position, next.events);
          browserStore.tab.setItem(key, JSON.stringify(position));
          setObserved({key, generation, page: next, events: position.events});
          setFailure(null);
        }, (url, s) => request<RunPage>(url, {signal: s}));
        if (['completed', 'partial', 'canceled'].includes(page.state)) return;
      } catch (e) {
        if (signal.aborted) return;
        if (e instanceof ApiError && e.status === 409 && position.cursor > 0) {
          position = restorePosition(null);
          browserStore.tab.removeItem(key);
        }
        const missing = e instanceof ApiError && e.status === 404;
        setFailure({key, text: missing ? '此项目中找不到该运行' : '进度连接中断，正在从已读位置重连'});
        if (missing) return;
      }
      if (!signal.aborted) timer = setTimeout(() => { void observe(runId); }, 900);
    }
    void observe(id);
    // 切换入口只释放读取请求。取消执行必须由停止按钮发起。
    return () => { controller.abort(); clearTimeout(timer); };
  }, [key, id, kind, project, generation]);

  // A response or conflict starts a new read. Never re-enable the preceding card.
  const current = observed?.key === key && observed.generation === generation ? observed : null;
  return {
    page: current?.page ?? null,
    events: current?.events ?? [],
    error: failure?.key === key ? failure.text : '',
    reconnect,
  };
}

// The queue owns the task revision and the current turn. Event cursors stay
// local to one turn. In particular, a stale history page cannot approve a card.
export function useTaskQueue(project:string, session:string, readOnly:boolean, onChanged:(invalidate?:boolean)=>void) {
  const [items,setItems] = useState<TaskView[]>([]);
  const [recipient,setRecipient] = useState<ChatRecipientStatus>();
  const [recipientVerified,setRecipientVerified] = useState(false);
  const failed = useRef(false);
  const [error,setError] = useState('');
  const journal = useMemo(() => taskCommands(project,session), [project,session]);
  const [pending,setPending] = useState(journal.list);
  const [replies,setReplies] = useState<Record<string,TaskView>>({});
  const last = useRef<TaskView[] | undefined>(undefined);
  const requestId = useRef(0);
  const active = useRef<AbortController | null>(null);
  const polling = useRef(false);
  const wake = useRef<() => void>(() => {});
  const wakeQueued = useRef(false);
  const refresh = useCallback(async () => {
    const signal = active.current?.signal;
    if (!signal || signal.aborted) return;
    const ticket = ++requestId.current;
    const current = () => !signal.aborted && requestId.current === ticket;
    try {
      const {tasks} = await listTasks(project,session,signal);
      if (!current()) return;
      const prior = last.current;
      const index = new Map(prior?.map(t => [t.task_id,t]));
      if (tasks.some(t => (index.get(t.task_id)?.revision ?? 0) > t.revision)) return;
      last.current = tasks;
      setItems(tasks);
      setError('');
      // Scope withdrawal may not emit a turn event or increment the revision.
      const invalidate = failed.current || (prior && prior.length > tasks.length) || tasks.some(t => {
        const old = index.get(t.task_id);
        // The first queue response may already supersede the first history read.
        if (!old) return t.scope_diff.some(k => k !== 'budget') || t.results.some(r => r.visible === false);
        return old.scope_digest !== t.scope_digest || JSON.stringify(old.results) !== JSON.stringify(t.results);
      });
      if (invalidate) {
        setRecipientVerified(false);
        onChanged(true);
      } else if (prior && (prior.length !== tasks.length || tasks.some(t => {
        const old = index.get(t.task_id);
        return old?.current_turn_id !== t.current_turn_id || old?.state !== t.state;
      }))) onChanged();
      failed.current = false;
      // A send or a foreground refresh may discover a live task while the queue
      // is still on its idle timer. Re-arm that same poller for the active cadence.
      if (tasks.some(t => t.active || t.position !== null) && !document.hidden) wake.current();
      const status = await request<ChatRecipientStatus>(projectUrl(project) + '/chat-recipient',
        {signal,cache:'no-store'}).catch(() => undefined);
      if (current()) {
        // Keep the last display and the form. A failed lookup cannot authorize a send.
        if (status) setRecipient(status);
        setRecipientVerified(!!status?.revision && !!status.task_limits);
      }
    } catch (e) {
      if (!current()) return;
      // Existing read-only histories may predate session tasks.
      if (last.current || !(e instanceof ApiError && e.status === 404)) {
        setError(message(e));
        setRecipientVerified(false);
        failed.current = true;
      }
    }
  },[project,session,onChanged]);

  useEffect(() => {
    if (readOnly) return;
    const controller = new AbortController();
    active.current = controller;
    let timer: ReturnType<typeof setTimeout>;
    wakeQueued.current = false;
    async function poll() {
      if (controller.signal.aborted) return;
      polling.current = true;
      try {
        if (!document.hidden) await refresh();
      } finally {
        polling.current = false;
      }
      if (controller.signal.aborted) return;
      const busy = last.current?.some(t => t.active || t.position !== null);
      const soon = busy || wakeQueued.current;
      wakeQueued.current = false;
      clearTimeout(timer);
      timer = setTimeout(() => void poll(), soon ? 1400 : 8000);
    }
    const wakeNow = () => {
      if (controller.signal.aborted) return;
      if (polling.current) { wakeQueued.current = true; return; }
      clearTimeout(timer);
      timer = setTimeout(() => void poll(), 1400);
    };
    wake.current = wakeNow;
    const reconnect = () => { if (!document.hidden) void refresh(); };
    void poll();
    window.addEventListener('online',reconnect);
    window.addEventListener('focus',reconnect);
    document.addEventListener('visibilitychange',reconnect);
    return () => {
      controller.abort();
      clearTimeout(timer);
      if (wake.current === wakeNow) wake.current = () => {};
      window.removeEventListener('online',reconnect);
      window.removeEventListener('focus',reconnect);
      document.removeEventListener('visibilitychange',reconnect);
    };
  },[readOnly,refresh]);

  function forget(id:string) {
    journal.forget(id);
    setPending(journal.list());
  }

  async function send(cmd:TaskCommand) {
    const signal = active.current?.signal;
    if (!signal || signal.aborted) return;
    journal.remember(cmd);
    try {
      const result = await commandTask(project,session,cmd);
      if (result.task_id !== cmd.task_id) throw new Error('任务回执与原命令不一致。');
      journal.forget(cmd.command_id);
      // POST replays may return old acknowledgements without live details.
      if (!signal.aborted) setReplies(old => ({...old,[cmd.task_id]:result}));
    } catch (e) {
      if (e instanceof ApiError && e.status >= 400 && e.status < 500) {
        journal.forget(cmd.command_id);
        if (e.status === 409) throw new Error('任务已改变，请核对最新状态后再操作。');
      }
      throw e;
    } finally {
      if (!signal.aborted) {
        setPending(journal.list());
        await refresh();
      }
    }
  }
  const nudge = useCallback(() => wake.current(), []);
  return {
    items:items.map(t => {
      const result = replies[t.task_id];
      return result?.explanation && result.revision === t.revision ? {...t,explanation:result.explanation} : t;
    }),
    refresh,nudge,send,pending,forget,error,recipient,recipientVerified,
  };
}
