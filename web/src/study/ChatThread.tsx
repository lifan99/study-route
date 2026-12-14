import { useCallback, useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { ApiError, chatHistoryUrl, message, post, projectUrl, request } from '../api/client';
import type { ActivityDraft, Material } from '../api/client';
import { chatLink, studyLink, type ChatOrigin } from '../learning/navigation';
import { ChatLibrarySelection } from '../materials/ChatLibrarySelection';
import { ChatMessage, type SavedChat } from './ChatMessage';
import { ChatReasoningChoice, reasoningKey, supportedReasoning, type ReasoningEffort } from './ChatReasoningChoice';
import { acceptChatReceipt, clearChatSubmission, listChatSubmissions, startChatSubmission, type ChatSubmission } from './chatSubmission';
import { useActivityView } from './activitySession';
import { TaskPanel } from './TaskPanel';
import { LimitInputs, readLimits } from './TaskOptions';
import { useTaskQueue } from './useRunProgress';
import type { RunPage } from './runProgress';

type History = {messages: SavedChat[]; before: number | null; modern: boolean; can_send: boolean; send_blocker?: string | null};
type Capability = {name: string; native_tools?: boolean; reasoning_efforts?: ReasoningEffort[]};

export function ChatThread({project, session, anchor, onSent, onPosition, readOnly}: {
  readOnly?: boolean;
  project: string; session: string; anchor: string; onSent: () => void; onPosition: (value: ChatOrigin) => void;
}) {
  const base = projectUrl(project);
  const endpoint = chatHistoryUrl(project,session);
  const view = useActivityView();
  const [history, setHistory] = useState<History | null>(null);
  const [archivedPage, setArchivedPage] = useState(false);
  const [materials, setMaterials] = useState<Material[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [native, setNative] = useState<boolean>();
  const [options, setOptions] = useState<ReasoningEffort[]>([]);
  const effortKey = reasoningKey(project, session);
  const [choice, setChoice] = useState(() => localStorage.getItem(effortKey));
  const draftKey = 'zhibu.chat.draft.' + JSON.stringify([project, session]);
  const [prompt, setPrompt] = useState(() => sessionStorage.getItem(draftKey) || '');
  const readPending = useCallback(() => listChatSubmissions(sessionStorage, project)
    .filter(sent => sent.sessionId === session), [project, session]);
  const [pending, setPending] = useState(readPending);
  const [memoryChoice, setMemory] = useState<boolean>();
  // Pending messages keep their immutable choices. Until a new draft has a
  // choice of its own, preserve any unacknowledged memory opt-out on reload.
  const memory = memoryChoice ?? !pending.some(sent => !sent.runId && sent.body.memory === false);
  const [error, setError] = useState('');
  const [scopeReady, setScopeReady] = useState(false);
  const [busy, setBusy] = useState(false);
  const sending = useRef<string | undefined>(undefined);
  const [generation, setGeneration] = useState(0);
  const reload = useCallback(() => setGeneration(n => n + 1), []);
  const queue = useTaskQueue(project,session,!!readOnly,reload);
  const refreshes = useRef(new Map<string, symbol>());

  const reconcile = useCallback(async (sent:ChatSubmission, signal:AbortSignal) => {
    const receipt = sent.runId ? {run_id:sent.runId} : await request<{run_id:string}>(
      base + '/runs/activity/receipts/' + encodeURIComponent(sent.id), {signal});
    // Lookup is provisional until the history row also matches the request.
    if (signal.aborted || !receipt.run_id) return;
    const page = await request<History>(chatHistoryUrl(project,session,{through:receipt.run_id}), {signal});
    if (signal.aborted) return;
    const item = page.messages.at(-1);
    if (item?.id !== receipt.run_id || item?.request_id !== sent.id) throw new Error('回执和聊天记录尚未匹配。');
    clearChatSubmission(sessionStorage,project,sent);
    setPending(readPending());
  },[base,project,session,readPending]);

  useEffect(() => {
    const online = () => reload();
    window.addEventListener('online',online);
    return () => window.removeEventListener('online',online);
  },[reload]);

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    async function load() {
      const [latest, caps, docs] = await Promise.all([
        request<History>(endpoint, {signal}), request<Capability[]>(base + '/capabilities', {signal}),
        request<Material[]>(base + '/materials', {signal}),
      ]);
      const older = !!anchor && !latest.messages.some(item => item.id === anchor);
      const page = older ? await request<History>(chatHistoryUrl(project, session, {through:anchor}), {signal}) : latest;
      if (signal.aborted) return;
      refreshes.current.clear();
      setHistory(page);
      setArchivedPage(older);
      setMaterials(docs);
      const chat = caps.find(cap => cap.name === 'chat');
      setOptions(chat?.reasoning_efforts || []);
      setNative(chat?.native_tools);
      setError('');
      if (!readOnly) {
        for (const sent of readPending()) {
          if (sent.id === sending.current) continue;
          if (latest.messages.some(m => m.request_id === sent.id && (!sent.runId || m.id === sent.runId))) {
            clearChatSubmission(sessionStorage,project,sent);
          } else {
            // Lookup is safe on reload. A missing receipt never resubmits the request.
            void reconcile(sent,signal).catch(() => { if (!signal.aborted) setPending(readPending()); });
          }
        }
        setPending(readPending());
      }
    }
    void load().catch(e => { if (!signal.aborted) setError(message(e)); });
    return () => controller.abort();
  }, [anchor, base, endpoint, generation, project, session, readPending, reconcile, readOnly]);

  const location = anchor || history?.messages.at(-1)?.id;
  useEffect(() => {
    onPosition({project, session, message: location});
  }, [project, session, location, onPosition]);

  const anchored = !!anchor && history?.messages.some(item => item.id === anchor);
  useEffect(() => {
    if (anchored) document.getElementById('chat-message-' + anchor)?.focus();
  }, [anchor, anchored]);

  const refresh = useCallback(async (id: string) => {
    const signal = view.current;
    // A late history read must not replace a newer redaction or a resolved decision.
    const ticket = Symbol();
    refreshes.current.set(id, ticket);
    const page = await request<History>(chatHistoryUrl(project,session,{through:id}), {signal});
    if (refreshes.current.get(id) !== ticket) return;
    refreshes.current.delete(id);
    const item = page.messages.at(-1);
    if (item?.id === id && !signal.aborted) setHistory(old => old && ({
      ...old, messages: old.messages.map(m => m.id === id ? item : m),
    }));
  }, [project, session, view]);

  async function earlier() {
    if (!history?.before) return;
    const cursor = history.before;
    try {
      const page = await request<History>(chatHistoryUrl(project,session,{before:String(cursor)}), {signal: view.current});
      setHistory(old => old && old.before === cursor ? {
        ...old, before: page.before, messages: [...page.messages, ...old.messages],
      } : old);
    } catch (e) { if (!view.current.aborted) setError(message(e)); }
  }
  async function recover(sent:ChatSubmission) {
    const signal = view.current;
    try {
      await reconcile(sent,signal);
      if (!signal.aborted) { reload(); onSent(); void queue.refresh(); }
    } catch (e) {
      if (!signal.aborted) setError(e instanceof ApiError && e.status === 404 ? '尚未找到回执，请稍后再查询。' : message(e));
    }
  }
  const {recipient} = queue;
  const active = queue.items.some(t => t.active || t.position !== null || !!t.pause_reason);
  const settled = new Set(queue.items.filter(t => ['completed','failed','partial','canceled'].includes(t.state))
    .map(t => t.current_turn_id));
  const duplicate = pending.some(sent => sent.body.prompt === prompt.trim());
  const previous = history?.messages.filter(item => ['completed', 'partial'].includes(item.state)).at(-1);
  const editions = Object.fromEntries(materials.filter(m => selected.includes(m.id)).map(m => [m.id, m.version]));
  const sameEditions = previous && Object.keys(previous.editions).length === selected.length
    && selected.every(id => previous.editions[id] === editions[id]);
  // The server resolves library membership and checks the prior turn against the current scope.
  const serverScope = history?.modern && selected.length === 0;
  const linked = !serverScope && previous?.can_link && sameEditions && (history?.modern || previous.engine === 1);
  async function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (readOnly || sending.current || !scopeReady || !history?.can_send || !prompt.trim() || duplicate) return;
    const effort = supportedReasoning(options, choice);
    const limits = readLimits(event.currentTarget);
    const body: ActivityDraft = {activity: 'chat', ...(memory ? {} : {memory:false}), session_id: session, prompt: prompt.trim(), tools: ['materials'],
      ...(limits && {limits}),
      ...(recipient?.enabled && recipient.task_limits && {recipient_revision:recipient.revision}),
      material_ids: selected, editions, ...(linked ? {parent_run_id: previous.id} : {}),
      ...(effort === 'auto' ? {} : {reasoning_effort: effort})};
    try {
      const sent = startChatSubmission(sessionStorage, project, body);
      sessionStorage.removeItem(draftKey);
      setPrompt('');
      setMemory(undefined);
      event.currentTarget.reset();
      await dispatch(sent);
    } catch (e) { setError(message(e)); }
  }
  async function dispatch(sent: ChatSubmission) {
    if (sending.current) return;
    const signal = view.current;
    sending.current = sent.id;
    setPending(readPending());
    setBusy(true);
    setError('');
    try {
      let receipt: RunPage;
      try {
        receipt = await post<RunPage>(base + '/runs/activity', {...sent.body, request_id: sent.id});
      } catch (e) {
        if (e instanceof ApiError && [400,403,409,422].includes(e.status)) {
          clearChatSubmission(sessionStorage,project,sent);
          if (!signal.aborted && !sessionStorage.getItem(draftKey) && typeof sent.body.prompt === 'string') {
            sessionStorage.setItem(draftKey,sent.body.prompt);
            setPrompt(sent.body.prompt);
            setMemory(sent.body.memory !== false);
          }
          if (e.status === 409) { reload(); void queue.refresh(); }
        }
        throw e;
      }
      if (!acceptChatReceipt(sessionStorage, project, sent, receipt.run_id)) return;
      if (signal.aborted) return;
      reload();
      void queue.refresh();
      onSent();
    } catch (e) {
      if (!signal.aborted) setError(message(e));
    } finally {
      sending.current = undefined;
      if (!signal.aborted) { setPending(readPending()); setBusy(false); }
    }
  }
  return <>
    {error && <p className="error" role="alert">{error} <button onClick={() => setGeneration(n => n + 1)}>刷新历史</button></p>}
    {queue.error && <p role="alert" className="error">任务状态待核对。{queue.error}
      <button onClick={() => void queue.refresh()}>刷新任务</button></p>}
    {!readOnly && !queue.error && <TaskPanel items={queue.items} project={project} session={session}
      onCommand={queue.send} recipient={recipient} refresh={queue.refresh} pending={queue.pending} forget={queue.forget} />}
    {history?.before && <button onClick={() => void earlier()}>更早的消息</button>}
    {history?.messages.map(item => <ChatMessage key={item.id} project={project} item={item} refresh={refresh}
      taskSettled={!!item.task_id && settled.has(item.id)}
      handoffHref={item.learning_handoff && studyLink(project, 'learn',
        {project, session, message: item.id, receipt: item.learning_handoff.receipt},
        {pathId: item.learning_handoff.path_id, handoff: true})}
      isOrigin={anchor === item.id} learnHref={studyLink(project, 'learn', {project, session, message: item.id})} />)}
    {archivedPage && <a href={chatLink(project, session)}>回到最新消息</a>}
    {!readOnly && pending.map(sent => <div key={sent.id} role="status" className="task-pending">
      {sent.id === sending.current ? '正在确认接收…' : '发送结果待确认。'}
      {typeof sent.body.prompt === 'string' && <p>{sent.body.prompt}</p>}
      {sent.body.memory === false && <small>这条消息不使用记忆。</small>}
      <button disabled={busy} onClick={() => void recover(sent)}>按原编号查询</button>
      {!busy && !sent.runId && <button onClick={() => void dispatch(sent)}>按原编号补交</button>}
      {!busy && <button onClick={() => {
        clearChatSubmission(sessionStorage, project, sent); setPending(readPending());
      }}>放弃本地回执</button>}
    </div>)}
    {!readOnly && history && <form onSubmit={send} className="card chat-composer">
      <label>消息<textarea id="chat-composer" value={prompt} maxLength={2000} onChange={e => {
        if (!prompt) setMemory(memory);
        setPrompt(e.target.value); sessionStorage.setItem(draftKey, e.target.value);
      }} /></label>
      {native === false && <p className="model-note">当前模型仅支持普通聊天，不能调用工具检索资料或修改文件。</p>}
      {recipient?.task_limits && <details className="new-task-options">
        <summary>本次接收方与额度 · {recipient.recipient || '未配置'}</summary>
        <LimitInputs current={recipient.task_limits} priced={recipient.cost_limit_available} />
      </details>}
      <ChatLibrarySelection project={project} session={session} locked={busy} onReady={setScopeReady} />
      <div className="memory-choice">
        <label className="settings-checkbox"><input type="checkbox" disabled={busy}
          checked={memory}
          onChange={event => setMemory(event.target.checked)} />本轮允许使用记忆</label>
        <a href={studyLink(project, 'organizer', {project, session})}>管理记忆</a>
        <small>关闭后，本轮不读写个人和工作区记忆。</small>
      </div>
      {materials.length > 0 && <fieldset><legend>本轮选材</legend>
        {materials.map(m => <label key={m.id}><input type="checkbox" checked={selected.includes(m.id)}
          onChange={e => setSelected(ids => e.target.checked ? [...ids, m.id] : ids.filter(id => id !== m.id))} />{m.name}</label>)}
      </fieldset>}
      {options.length > 0 && <ChatReasoningChoice label="下一轮思考档位" options={options}
        value={supportedReasoning(options, choice)} onChange={value => { localStorage.setItem(effortKey, value); setChoice(value); }} />}
      {!history.can_send && <p>{history.send_blocker || '聊天模型尚未配置或此项目未启用聊天。可查看历史和学习内容。'}</p>}
      {previous && !linked && !(serverScope && previous.can_link) && <p>{history.modern && previous.can_link
        ? '选材已变，续聊只沿用当前授权范围内的历史。' : '上一轮的上下文无法安全续接，请在新消息中重述必要约定。'}</p>}
      {active && <small>新任务会在本会话排队。要修改当前任务，请使用上方的补充或修改按钮。</small>}
      <button className="primary" disabled={!history.can_send || !scopeReady || busy || duplicate || !prompt.trim()}>
        {active ? '发送新任务' : '发送'}
      </button>
    </form>}
  </>;
}
