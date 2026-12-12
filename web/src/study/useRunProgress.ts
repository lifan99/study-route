import { useCallback, useEffect, useState } from 'react';
import { ApiError, request } from '../api/client';
import { consumeEvents, readRunUpdates, restorePosition, runUrl, type RunKind, type RunPage } from './runProgress';

export function useRunProgress(project: string, kind: RunKind, id: string | null) {
  const key = id ? 'zhibu.run.cursor.' + runUrl(project, kind, id) : '';
  const [observed, setObserved] = useState<{key: string; generation: number; page: RunPage; events: RunPage['events']} | null>(null);
  const [failure, setFailure] = useState<{key: string; text: string} | null>(null);
  const [generation, setGeneration] = useState(0);
  const reconnect = useCallback(() => setGeneration(n => n + 1), []);
  useEffect(() => {
    if (!id) return;
    const controller = new AbortController();
    const {signal} = controller;
    let timer: ReturnType<typeof setTimeout>;
    let position = restorePosition(sessionStorage.getItem(key));

    async function observe(runId: string) {
      try {
        const page = await readRunUpdates(project, kind, runId, position.cursor, signal, next => {
          position = consumeEvents(position, next.events);
          sessionStorage.setItem(key, JSON.stringify(position));
          setObserved({key, generation, page: next, events: position.events});
          setFailure(null);
        }, (url, s) => request<RunPage>(url, {signal: s}));
        if (['completed', 'partial', 'canceled'].includes(page.state)) return;
      } catch (e) {
        if (signal.aborted) return;
        if (e instanceof ApiError && e.status === 409 && position.cursor > 0) {
          position = restorePosition(null);
          sessionStorage.removeItem(key);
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
