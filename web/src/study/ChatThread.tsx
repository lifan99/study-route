import { useCallback, useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { ApiError, message, post, projectUrl, request } from '../api/client';
import type { ActivityDraft, Material } from '../api/client';
import { chatLink, studyLink, type ChatOrigin } from '../learning/navigation';
import { ChatLibrarySelection } from '../materials/ChatLibrarySelection';
import { ChatMessage, type SavedChat } from './ChatMessage';
import { ChatReasoningChoice, reasoningKey, supportedReasoning, type ReasoningEffort } from './ChatReasoningChoice';
import { acceptChatReceipt, clearChatSubmission, listChatSubmissions, startChatSubmission, type ChatSubmission } from './chatSubmission';
import { useActivityView } from './activitySession';
import type { RunPage } from './runProgress';

type History = {messages: SavedChat[]; before: number | null; modern: boolean; can_send: boolean; send_blocker?: string | null};
type Capability = {name: string; reasoning_efforts?: ReasoningEffort[]};

export function ChatThread({project, session, anchor, onSent, onPosition, readOnly}: {
  readOnly?: boolean;
  project: string; session: string; anchor: string; onSent: () => void; onPosition: (value: ChatOrigin) => void;
}) {
  const base = projectUrl(project);
  const endpoint = base + '/chats/' + encodeURIComponent(session);
  const view = useActivityView();
  const [history, setHistory] = useState<History | null>(null);
  const [archivedPage, setArchivedPage] = useState(false);
  const [materials, setMaterials] = useState<Material[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [options, setOptions] = useState<ReasoningEffort[]>([]);
  const effortKey = reasoningKey(project, session);
  const [choice, setChoice] = useState(() => localStorage.getItem(effortKey));
  const draftKey = 'zhibu.chat.draft.' + JSON.stringify([project, session]);
  const [prompt, setPrompt] = useState(() => sessionStorage.getItem(draftKey) || '');
  const readPending = useCallback(() => listChatSubmissions(sessionStorage, project)
    .find(sent => sent.sessionId === session), [project, session]);
  const [pending, setPending] = useState(readPending);
  const [memory, setMemory] = useState(true);
  const [error, setError] = useState('');
  const [scopeReady, setScopeReady] = useState(false);
  const [busy, setBusy] = useState(false);
  const sending = useRef(false);
  const [generation, setGeneration] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    async function load() {
      const [latest, caps, docs] = await Promise.all([
        request<History>(endpoint, {signal}), request<Capability[]>(base + '/capabilities', {signal}),
        request<Material[]>(base + '/materials', {signal}),
      ]);
      const older = !!anchor && !latest.messages.some(item => item.id === anchor);
      const page = older ? await request<History>(endpoint + '?through=' + encodeURIComponent(anchor), {signal}) : latest;
      if (signal.aborted) return;
      setHistory(page);
      setArchivedPage(older);
      setMaterials(docs);
      setOptions(caps.find(cap => cap.name === 'chat')?.reasoning_efforts || []);
      setError('');
      const sent = readPending();
      if (sent && latest.messages.some(item => item.request_id === sent.id)) {
        clearChatSubmission(sessionStorage, project, sent);
        if (sessionStorage.getItem(draftKey)?.trim() === sent.body.prompt) {
          sessionStorage.removeItem(draftKey); setPrompt('');
        }
        setPending(readPending());
        setMemory(true);
      }
    }
    void load().catch(e => { if (!signal.aborted) setError(message(e)); });
    return () => controller.abort();
  }, [anchor, base, draftKey, endpoint, generation, project, readPending]);

  const location = anchor || history?.messages.at(-1)?.id;
  useEffect(() => {
    onPosition({project, session, message: location});
  }, [project, session, location, onPosition]);

  const anchored = !!anchor && history?.messages.some(item => item.id === anchor);
  useEffect(() => {
    if (anchored) document.getElementById('chat-message-' + anchor)?.focus();
  }, [anchor, anchored]);

  const refreshes = useRef(new Map<string, symbol>());
  const refresh = useCallback(async (id: string) => {
    const signal = view.current;
    // A late history read must not replace a newer redaction or a resolved decision.
    const ticket = Symbol();
    refreshes.current.set(id, ticket);
    const page = await request<History>(endpoint + '?through=' + encodeURIComponent(id), {signal});
    if (refreshes.current.get(id) !== ticket) return;
    refreshes.current.delete(id);
    const item = page.messages.at(-1);
    if (item?.id === id && !signal.aborted) setHistory(old => old && ({
      ...old, messages: old.messages.map(m => m.id === id ? item : m),
    }));
  }, [endpoint, view]);

  async function earlier() {
    if (!history?.before) return;
    const cursor = history.before;
    try {
      const page = await request<History>(endpoint + '?before=' + cursor, {signal: view.current});
      setHistory(old => old && old.before === cursor ? {
        ...old, before: page.before, messages: [...page.messages, ...old.messages],
      } : old);
    } catch (e) { if (!view.current.aborted) setError(message(e)); }
  }
  async function recover() {
    const sent = readPending();
    if (!sent) return;
    const signal = view.current;
    try {
      const receipt = await request<{run_id: string}>(base + '/runs/activity/receipts/' + encodeURIComponent(sent.id), {signal});
      const page = await request<History>(endpoint + '?through=' + encodeURIComponent(receipt.run_id), {signal});
      if (signal.aborted || page.messages.at(-1)?.request_id !== sent.id) return;
      clearChatSubmission(sessionStorage, project, sent);
      if (sessionStorage.getItem(draftKey)?.trim() === sent.body.prompt) {
        sessionStorage.removeItem(draftKey); setPrompt('');
      }
      setPending(readPending());
      setMemory(true);
      setGeneration(n => n + 1);
      onSent();
    } catch (e) {
      if (!signal.aborted) setError(e instanceof ApiError && e.status === 404 ? '尚未找到回执，请稍后再查询。' : message(e));
    }
  }
  const active = history?.messages.some(item => ['queued', 'running', 'waiting'].includes(item.state));
  const previous = history?.messages.filter(item => ['completed', 'partial'].includes(item.state)).at(-1);
  const editions = Object.fromEntries(materials.filter(m => selected.includes(m.id)).map(m => [m.id, m.version]));
  const sameEditions = previous && Object.keys(previous.editions).length === selected.length
    && selected.every(id => previous.editions[id] === editions[id]);
  // The server resolves library membership and checks the prior turn against the current scope.
  const serverScope = history?.modern && selected.length === 0;
  const linked = !serverScope && previous?.can_link && sameEditions && (history?.modern || previous.engine === 1);
  async function send(event: FormEvent) {
    event.preventDefault();
    if (readOnly || sending.current || !scopeReady || active || pending || !history?.can_send || archivedPage || !prompt.trim()) return;
    const effort = supportedReasoning(options, choice);
    const body: ActivityDraft = {activity: 'chat', ...(memory ? {} : {memory:false}), session_id: session, prompt: prompt.trim(), tools: ['materials'],
      material_ids: selected, editions, ...(linked ? {parent_run_id: previous.id} : {}),
      ...(effort === 'auto' ? {} : {reasoning_effort: effort})};
    try {
      await dispatch(startChatSubmission(sessionStorage, project, body));
    } catch (e) { setError(message(e)); }
  }
  async function dispatch(sent: ChatSubmission) {
    if (sending.current) return;
    const signal = view.current;
    sending.current = true;
    setPending(sent);
    setBusy(true);
    setError('');
    try {
      let receipt: RunPage;
      try {
        receipt = await post<RunPage>(base + '/runs/activity', {...sent.body, request_id: sent.id});
      } catch (e) {
        if (e instanceof ApiError && [400, 403, 422].includes(e.status)) clearChatSubmission(sessionStorage, project, sent);
        throw e;
      }
      if (!acceptChatReceipt(sessionStorage, project, sent, receipt.run_id)) return;
      if (sessionStorage.getItem(draftKey)?.trim() === sent.body.prompt) sessionStorage.removeItem(draftKey);
      if (signal.aborted) return;
      setPrompt('');
      setMemory(true);
      const page = await request<History>(endpoint, {signal});
      if (signal.aborted) return;
      setHistory(old => {
        const latest = new Set(page.messages.map(item => item.id));
        const kept = old?.messages.filter(item => !latest.has(item.id)) || [];
        return {...page, before: kept.length ? old!.before : page.before, messages: [...kept, ...page.messages]};
      });
      clearChatSubmission(sessionStorage, project, sent);
      onSent();
    } catch (e) {
      if (!signal.aborted) setError(message(e));
    } finally {
      sending.current = false;
      if (!signal.aborted) { setPending(readPending()); setBusy(false); }
    }
  }
  return <>
    {error && <p className="error" role="alert">{error} <button onClick={() => setGeneration(n => n + 1)}>刷新历史</button></p>}
    {history?.before && <button onClick={() => void earlier()}>更早的消息</button>}
    {history?.messages.map(item => <ChatMessage key={item.id} project={project} item={item} refresh={refresh}
      handoffHref={item.learning_handoff && studyLink(project, 'learn',
        {project, session, message: item.id, receipt: item.learning_handoff.receipt},
        {pathId: item.learning_handoff.path_id, handoff: true})}
      isOrigin={anchor === item.id} learnHref={studyLink(project, 'learn', {project, session, message: item.id})} />)}
    {archivedPage && <a href={chatLink(project, session)}>回到最新消息</a>}
    {!readOnly && pending && <div role="status"> {busy ? '正在确认接收…' : '发送结果待确认。'}
      <button disabled={busy} onClick={() => void recover()}>按原编号查询</button>
      {!busy && !pending.runId && <button onClick={() => void dispatch(pending)}>按原编号补交</button>}
      {!busy && <button onClick={() => {
        clearChatSubmission(sessionStorage, project, pending); setPending(readPending());
      }}>放弃本地回执</button>}
    </div>}
    {!readOnly && !archivedPage && history && <form onSubmit={send} className="card">
      <label>消息<textarea value={prompt} maxLength={2000} disabled={busy || !!pending} onChange={e => {
        setPrompt(e.target.value); sessionStorage.setItem(draftKey, e.target.value);
      }} /></label>
      <ChatLibrarySelection project={project} session={session} locked={busy || !!pending} onReady={setScopeReady} />
      <div className="memory-choice">
        <label className="settings-checkbox"><input type="checkbox" disabled={busy || !!pending}
          checked={pending ? pending.body.memory !== false : memory}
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
      <button className="primary" disabled={!history.can_send || !scopeReady || active || busy || !!pending || !prompt.trim()}>发送</button>
    </form>}
  </>;
}
