import { browserStore, pilot } from '../browserSession.ts';
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { FormEvent, ReactNode } from 'react';
import { ApiError, chatHistoryUrl, message, post, projectUrl, request } from '../api/client';
import type { ActivityDraft, Material } from '../api/client';
import { chatLink, projectLink, settingsLink, studyLink, type ChatOrigin } from '../learning/navigation';
import { ChatLibrarySelection, type ChatLibraryScope } from '../materials/ChatLibrarySelection';
import { ChatMessage, type SavedChat } from './ChatMessage';
import { ChatReasoningChoice, reasoningKey, supportedReasoning, type ReasoningEffort } from './ChatReasoningChoice';
import { acceptChatReceipt, chatDrafts, clearChatSubmission, listChatSubmissions, startChatSubmission, type ChatDraft, type ChatSubmission } from './chatSubmission';
import { useActivityView } from './activitySession';
import { completedTaskTurns, TaskPanel } from './TaskPanel';
import { LimitInputs } from './TaskOptions';
import { useTaskQueue } from './useRunProgress';
import type { RunPage } from './runProgress';
import { Icon } from '../ui/Icon';
import { useViewportPopover } from '../ui/useViewportPopover';
import { ChatComposer } from './ChatComposer';
import { useWebAccess, WebAccess } from '../settings/WebAccess';
import { WorkspaceFiles } from './WorkspaceFiles';

type History = {messages: SavedChat[]; before: number | null; modern: boolean; can_send: boolean; send_blocker?: string | null};
type Capability = {name: string; native_tools?: boolean; reasoning_efforts?: ReasoningEffort[]};

const quickPrompts = [
  {icon: 'bulb' as const, text: '解释一个我还没弄懂的概念'},
  {icon: 'note' as const, text: '把这节课整理成复习提纲'},
  {icon: 'route' as const, text: '出几道题帮我检查理解'},
];

function ChatScenery() {
  return <svg className="chat-scenery" viewBox="0 0 300 142" fill="none" aria-hidden="true">
    <defs>
      <linearGradient id="chat-fog" x2="0" y2="1">
        <stop stopColor="#dbe6fd" /><stop offset="1" stopColor="#f7f9ff" />
      </linearGradient>
      <path id="chat-tree" d="M0 0l-4 8h2l-4 7h4l-5 8H7l-5-8h4L2 8h2Z" />
    </defs>
    <circle cx="192" cy="43" r="22" fill="#ffe8b3" />
    <path d="M14 113 65 75l10 4 31-36 27 30 12-9 35 24 42-27 21 20 9-4 36 36" fill="url(#chat-fog)" />
    <path d="M56 81l9-6 10 4 31-36 27 30 12-9 35 24 42-27 21 20" stroke="#9ab2e0" strokeLinejoin="round" />
    <path d="m100 53 6-10 12 14-9-4-3 5-3-6Z" fill="white" />
    <path d="M21 118q34-18 53-15l57-25 46-36 29 27 20 4 36 40Z" fill="#abc3f6" />
    <path d="M150 63l27-21 29 27-19-10-7 3-7-7-8 8-5-3Z" fill="#eff4fd" />
    <path d="M177 42v-25" stroke="#254487" strokeWidth="1.6" />
    <path d="M178 17q6-4 11-1t12 0v13q-7 3-12 0t-11 1Z" fill="#ed9951" />
    <path d="M289 116q-53-29-73-26c-56 7-65 36-143 23l-36 9q134 27 252-6" fill="#7e9fe4" />
    <path d="M11 119Q63 74 125 103t158 17q-140 32-272-1" fill="#d1e0fb" />
    <g fill="#486bad">
      <use href="#chat-tree" transform="translate(58 76) scale(1.16)" />
      <use href="#chat-tree" transform="translate(42 91) scale(.83)" />
      <use href="#chat-tree" transform="translate(244 80) scale(1.15)" />
      <use href="#chat-tree" transform="translate(257 92) scale(.75)" />
    </g>
    <path d="M121 134c8-22 72-15 64-27s-49-9-36-27c5-7 26-9 28-37" stroke="white" strokeWidth="6" />
    <path d="M121 134c8-22 72-15 64-27s-49-9-36-27c5-7 26-9 28-37" stroke="#225be0" strokeDasharray="3 5" strokeWidth="1.4" strokeLinecap="round" />
    <g fill="#2563eb" stroke="white" strokeWidth="2">
      <circle cx="149" cy="80" r="4" /><circle cx="184" cy="106" r="4" /><circle cx="121" cy="134" r="5" />
    </g>
    <path d="M60 46q4 0 6 4 1-4 6-5m-2-11q5 0 7 4 2-4 7-5m137 4q5 0 7 4 2-4 7-5" stroke="#7088b9" strokeWidth="1.4" strokeLinecap="round" />
  </svg>;
}

export function ChatThread({project, session, anchor, onSent, onPosition, readOnly, topic, onTopicChange, tab, onTabChange}: {
  readOnly?: boolean;
  project: string; session: string; anchor: string; onSent: () => void; onPosition: (value: ChatOrigin) => void;
  topic: string; onTopicChange: (value: string) => void;
  tab?: string | null; onTabChange?: (value: 'jobs' | 'workfiles' | null) => void;
}) {
  const base = projectUrl(project);
  const endpoint = chatHistoryUrl(project,session);
  const view = useActivityView();
  const [history, setHistory] = useState<History | null>(null);
  const hadMessages = useRef(false);
  const [archivedPage, setArchivedPage] = useState(false);
  const [materials, setMaterials] = useState<Material[]>([]);
  const [native, setNative] = useState<boolean>();
  const [options, setOptions] = useState<ReasoningEffort[]>([]);
  const effortKey = reasoningKey(project, session);
  const [choice, setChoice] = useState(() => browserStore.local.getItem(effortKey));
  const drafts = useMemo(() => chatDrafts(browserStore.tab,project,session),[project,session]);
  const [composer,setComposer] = useState(drafts.load);
  const draft = composer.current;
  const {prompt,limits,editions = {},materialsOnly = false} = draft;
  const selected = Object.keys(editions);
  // All pending requests in this session guard against a second send, even
  // when the activity view owns the original request and its recovery.
  const readPending = useCallback(() => listChatSubmissions(browserStore.tab, project)
    .filter(sent => sent.sessionId === session), [project, session]);
  const [pending, setPending] = useState(readPending);
  // Pending messages keep their immutable choices. Until a new draft has a
  // choice of its own, preserve any unacknowledged memory opt-out on reload.
  const memory = draft.memory ?? !pending.some(sent => !sent.runId && sent.body.memory === false);
  const [error, setError] = useState('');
  const [libraryScope, setLibraryScope] = useState<ChatLibraryScope>({ready:false, selection:null, effective:null});
  const scopeReady = libraryScope.ready;
  const [busy, setBusy] = useState(false);
  const sending = useRef<string | undefined>(undefined);

  const preparing = useRef(false);
  const [preparingUi, setPreparingUi] = useState(false);
  const draftVersion = useRef(0);
  const [generation, setGeneration] = useState(0);
  const refreshes = useRef(new Map<string, symbol>());
  const scope = useRef(0);
  const scrollBox = useRef<HTMLDivElement>(null);
  const filesOpen = !readOnly && tab === 'workfiles';
  const returnScroll = useRef<number | null>(null);
  const firstScroll = useRef(false);
  const follow = useRef<string | null>(null);
  const [optionsOpen, setOptionsOpen] = useState(false);
  const optionsWrap = useRef<HTMLDivElement>(null);
  const optionsButton = useRef<HTMLButtonElement>(null);
  const optionsPanel = useRef<HTMLDivElement>(null);
  const optionsPanelId = useId();
  const optionsPlacement = useViewportPopover(optionsOpen, optionsPanel, 'right');
  useEffect(() => {
    const onPopover = (event: Event) => {
      if ((event as CustomEvent<string>).detail !== 'options') setOptionsOpen(false);
    };
    window.addEventListener('studyroute:popover', onPopover);
    return () => window.removeEventListener('studyroute:popover', onPopover);
  }, []);
  useEffect(() => {
    if (!optionsOpen) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      setOptionsOpen(false);
      optionsButton.current?.focus();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [optionsOpen]);
  const [historyError,setHistoryError] = useState('');
  const [docsError,setDocsError] = useState('');
  const [capsError,setCapsError] = useState('');
  const [capsReady,setCapsReady] = useState(false);
  const reload = useCallback((invalidate = false) => {
    if (invalidate) {
      // Do not keep rendering old source links while current history is in flight.
      scope.current++;
      refreshes.current.clear();
      setHistory(old => old && {...old, messages:[], before:null});
      setMaterials([]);
    }
    setGeneration(n => n + 1);
  }, []);
  const queue = useTaskQueue(project,session,!!readOnly,reload);
  const refreshQueue = queue.refresh;
  useEffect(() => drafts.subscribe(() => {
    draftVersion.current += 1;
    setComposer(drafts.load());
    setPending(readPending());
    reload();
    void refreshQueue();
  }),[drafts,readPending,reload,refreshQueue]);

  const reconcile = useCallback(async (sent:ChatSubmission, signal:AbortSignal) => {
    const receipt = sent.runId ? {run_id:sent.runId} : await request<{run_id:string}>(
      base + '/runs/activity/receipts/' + encodeURIComponent(sent.id), {signal});
    // Lookup is provisional until the history row also matches the request.
    if (signal.aborted || !receipt.run_id) return;
    const page = await request<History>(chatHistoryUrl(project,session,{through:receipt.run_id}), {signal});
    if (signal.aborted) return;
    const item = page.messages.at(-1);
    if (item?.id !== receipt.run_id || item?.request_id !== sent.id) throw new Error('回执和聊天记录尚未匹配。');
    clearChatSubmission(browserStore.tab,project,sent);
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
    const epoch = scope.current;
    const current = () => !signal.aborted && epoch === scope.current;
    // Updating the authoritative redaction cannot depend on a second endpoint.
    void request<Capability[]>(base + '/capabilities', {signal}).then(caps => {
      if (!current()) return;
      const chat = caps.find(cap => cap.name === 'chat');
      setOptions(chat?.reasoning_efforts || []);
      setNative(chat?.native_tools);
      setCapsError('');
      setCapsReady(true);
    }).catch(e => {
      if (current()) { setCapsError(message(e)); setCapsReady(false); }
    });
    void request<Material[]>(base + '/materials', {signal}).then(docs => {
      if (current()) { setMaterials(docs); setDocsError(''); }
    }).catch(e => {
      if (current()) { setMaterials([]); setDocsError(message(e)); }
    });
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      const latest = await request<History>(endpoint, {signal, cache:'no-store'});
      const older = !!anchor && !latest.messages.some(item => item.id === anchor);
      const page = older ? await request<History>(chatHistoryUrl(project, session, {through:anchor}), {signal}) : latest;
      if (!current()) return;
      refreshes.current.clear();
      setHistory(page);
      setArchivedPage(older);
      setHistoryError('');
      if (!readOnly) {
        for (const sent of readPending()) {
          if (sent.origin === 'activity' || sent.id === sending.current) continue;
          if (latest.messages.some(m => m.request_id === sent.id && (!sent.runId || m.id === sent.runId))) {
            clearChatSubmission(browserStore.tab,project,sent);
          } else {
            // Lookup is safe on reload. A missing receipt never resubmits the request.
            void reconcile(sent,signal).catch(() => { if (!signal.aborted) setPending(readPending()); });
          }
        }
        setPending(readPending());
      }
    }
    function readHistory() {
      void load().catch(e => {
        if (!current()) return;
        setHistoryError(message(e));
        if (!(e instanceof ApiError) || e.status >= 500) timer = setTimeout(readHistory,1800);
      });
    }
    readHistory();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [anchor, base, endpoint, generation, project, session, readPending, reconcile, readOnly]);

  useEffect(() => {
    if (history?.messages.length) hadMessages.current = true;
  }, [history]);

  const location = anchor || history?.messages.at(-1)?.id;
  useEffect(() => {
    onPosition({project, session, message: location});
  }, [project, session, location, onPosition]);

  const anchored = !!anchor && history?.messages.some(item => item.id === anchor);
  useEffect(() => {
    if (anchored) document.getElementById('chat-message-' + anchor)?.focus();
  }, [anchor, anchored]);

  useLayoutEffect(() => {
    if (!filesOpen && scrollBox.current && returnScroll.current !== null) {
      scrollBox.current.scrollTop = returnScroll.current;
      follow.current = null;
    }
  }, [filesOpen]);

  useLayoutEffect(() => {
    const box = scrollBox.current;
    if (!history || !box || archivedPage || filesOpen) return;
    if (!firstScroll.current && !anchored) {
      firstScroll.current = true;
      box.scrollTop = box.scrollHeight;
    }
    // Queue refreshes may arrive before this submission appears in history.
    // Follow only our accepted run and reveal the beginning of long replies.
    if (!follow.current) return;
    const sent = history.messages.find(item => item.id === follow.current);
    if (!sent) return;
    const article = document.getElementById('chat-message-' + sent.id);
    if (!article || !box.contains(article)) return;
    const bounds = box.getBoundingClientRect();
    const rect = article.getBoundingClientRect();
    if (rect.bottom > bounds.bottom) box.scrollTop += Math.max(0, rect.top - bounds.top);
    if (sent.state !== 'running' && sent.state !== 'queued') follow.current = null;
  }, [history, archivedPage, anchored, filesOpen]);

  const refresh = useCallback(async (id: string) => {
    const signal = view.current;
    // A late history read must not replace a newer redaction or a resolved decision.
    const ticket = Symbol();
    refreshes.current.set(id, ticket);
    const page = await request<History>(chatHistoryUrl(project,session,{through:id}), {signal, cache:'no-store'});
    if (refreshes.current.get(id) !== ticket) return false;
    refreshes.current.delete(id);
    const item = page.messages.at(-1);
    if (item?.id !== id || signal.aborted) return false;
    setHistory(old => old && ({
      ...old, messages: old.messages.map(m => m.id === id ? item : m),
    }));
    return true;
  }, [project, session, view]);

  async function earlier() {
    if (!history?.before) return;
    const cursor = history.before;
    const epoch = scope.current;
    try {
      const page = await request<History>(chatHistoryUrl(project,session,{before:String(cursor)}), {signal: view.current});
      if (epoch !== scope.current) return;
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
  const {recipient,recipientVerified} = queue;
  const [confirming, setConfirming] = useState(false);
  async function confirmRecipient() {
    if (!pilot || confirming || !recipientVerified || !recipient?.recipient || recipient.enabled) return;
    const signal = view.current;
    setConfirming(true);
    try {
      await request(projectUrl(project) + '/chat-recipient', {method:'PUT', signal,
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({enabled:true, revision:recipient.revision})});
      if (!signal.aborted) reload();
    } catch (e) {
      if (!signal.aborted) setError(message(e));
    } finally {
      if (!signal.aborted) { setConfirming(false); void queue.refresh(); }
    }
  }
  function requestStatus(revision:unknown, requested:ChatDraft['limits']) {
    const taskProtocol = native !== undefined || !!recipient?.task_limits || !!revision || !!requested;
    const unverified = taskProtocol && !recipientVerified;
    const recipientChanged = !!revision && revision !== recipient?.revision;
    const missingPrice = requested?.max_microunits != null && !recipient?.cost_limit_available;
    const blocked = readOnly || (!!pilot && !recipient?.enabled) || !history?.can_send || !scopeReady || !capsReady || unverified || recipientChanged || missingPrice;
    return {unverified,recipientChanged,missingPrice,blocked};
  }
  const {unverified,recipientChanged,missingPrice,blocked} = requestStatus(draft.recipientRevision,limits);
  const missingEdition = selected.some(id => !materials.some(m => m.id === id && m.version === editions[id]));
  const libraryNeedsRecipient = libraryScope.effective?.mode === 'selected' && !recipient?.enabled;
  const needsMaterials = materialsOnly && !selected.length && libraryScope.effective?.mode === 'none';
  const canSend = !blocked && !missingEdition && !libraryNeedsRecipient && !needsMaterials;
  function canDispatch(sent:ChatSubmission) {
    const {recipient_revision,limits} = sent.body;
    const status = requestStatus(recipient_revision,limits as ChatDraft['limits']);
    return !status.blocked && (!recipient_revision || !!recipient?.enabled);
  }
  function updateDraft(fields:Partial<ChatDraft>) {
    // Bind what the user actually saw, including the last known recipient
    // during an outage. Verification is still required at dispatch.
    draftVersion.current += 1;
    const revision = draft.recipientRevision ?? (recipient?.task_limits && (!pilot || recipient.enabled) ? recipient.revision : undefined);
    setComposer(drafts.replace({...draft,recipientRevision:revision,...fields}));
  }
  const active = queue.items.some(t => t.active || t.position !== null || !!t.pause_reason);
  const answering = !queue.error && queue.items.some(t =>
    t.active && t.state === 'waiting_input' && t.pending?.kind === 'answer' &&
    !t.pause_reason && !t.scope_diff.length && t.allowed.includes('tool-response'));
  const visibleAnswers = new Map(history?.messages.filter(m =>
    m.state === 'completed' && !!m.text && !m.notice && !m.reason).map(m => [m.id, m.task_id]));
  const completedTurns = completedTaskTurns(queue.items, visibleAnswers, queue.pending);
  const settled = new Set(queue.items.filter(t => ['completed','failed','partial','canceled'].includes(t.state))
    .map(t => t.current_turn_id));
  const duplicate = pending.some(sent => sent.body.prompt === prompt.trim());
  const previous = history?.messages.filter(item => ['completed', 'partial'].includes(item.state)).at(-1);
  const sameEditions = previous && Object.keys(previous.editions).length === selected.length
    && selected.every(id => previous.editions[id] === editions[id]);
  // The modern server binds authorized history for this session. Reselecting
  // the same materials does not make a new message an explicit continuation.
  const serverScope = history?.modern && (selected.length === 0 || sameEditions);
  const linked = !history?.modern && previous?.can_link && sameEditions && previous.engine === 1;
  // Offer a new editable question, never replay a run. Current selections,
  // the current recipient and the ordinary send checks stay authoritative.
  const canPrepare = canSend && !prompt && !active && !busy && !preparingUi
    && !queue.error && !pending.length && !!recipient?.enabled
    && (selected.length > 0 || libraryScope.effective?.mode === 'selected');
  function prepareQuestion(item:SavedChat) {
    if (!canPrepare || preparing.current || sending.current || drafts.load().current.prompt) return;
    updateDraft({prompt:item.prompt, materialsOnly:true});
    document.getElementById('chat-composer')?.focus();
  }
  const web = useWebAccess(!readOnly && !!history && tab !== 'workfiles');
  async function send(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sending.current || preparing.current || !canSend || !prompt.trim() || duplicate) return;
    preparing.current = true;
    setPreparingUi(true);
    const signal = view.current;
    const submittedDraft = draft;
    const submittedVersion = draftVersion.current;
    try {
      const effort = supportedReasoning(options, choice);
      // An ordinary new chat pins the saved library choice in the submission itself.
      // The server still validates it against the session's effective scope, so an
      // old snapshot or a concurrent tab can never silently widen what is read.
      const pinnedLibrary = !linked && selected.length === 0 && recipient?.enabled && recipient.task_limits
        && libraryScope.effective;
      const mode = materialsOnly ? 'off' : await web.check(signal);
      // Navigation or a wider web grant can stop the send before it has a
      // request id. Keep the original if the user edited the draft meanwhile.
      if (signal.aborted || !mode) {
        if (draftVersion.current !== submittedVersion) drafts.keepUnsent(submittedDraft);
        return;
      }
      const autoSummary = mode === 'summary' && selected.length === 0 && (!pinnedLibrary || pinnedLibrary.mode === 'none');
      const allowMemory = memory && !materialsOnly;
      const pinned = pinnedLibrary && libraryScope.effective
        ? {selection: {...libraryScope.effective, memory:allowMemory, web_requested:mode === 'public' || autoSummary}}
        : mode === 'off' || (mode === 'summary' && selected.length > 0)
          ? {web_requested:false} : {};
      const body: ActivityDraft = {activity: 'chat', ...(allowMemory ? {} : {memory:false}), session_id: session, prompt: prompt.trim(), tools: ['materials'],
        ...(materialsOnly && {materials_only:true, web_requested:false}),
        ...(limits && {limits}),
        ...(recipient?.enabled && recipient.task_limits && {recipient_revision:recipient.revision}),
        material_ids: selected, editions, ...(linked ? {parent_run_id: previous.id} : {}), ...pinned,
        ...(autoSummary && {auto_summary:true}),
        ...(effort === 'auto' ? {} : {reasoning_effort: effort})};
      try {
        const sent = startChatSubmission(browserStore.tab, project, body, 'thread');
        // Only clear the exact draft version that was submitted. New text typed
        // while the settings request awaited stays in the composer and storage.
        const unchanged = draftVersion.current === submittedVersion
          && JSON.stringify(drafts.load().current) === JSON.stringify(submittedDraft);
        if (unchanged) {
          draftVersion.current += 1;
          setComposer(drafts.replace({prompt:''}));
        }
        await dispatch(sent);
      } catch (e) { setError(message(e)); }
    } finally {
      preparing.current = false;
      setPreparingUi(false);
    }
  }
  async function dispatch(sent: ChatSubmission) {
    if (sending.current || !canDispatch(sent)) return;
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
          const restored = drafts.restore(sent);
          clearChatSubmission(browserStore.tab,project,sent);
          if (!signal.aborted) setComposer(restored);
          if (!signal.aborted && e.status === 409) { reload(); void queue.refresh(); }
        }
        throw e;
      }
      if (!acceptChatReceipt(browserStore.tab, project, sent, receipt.run_id)) return;
      if (signal.aborted) return;
      follow.current = receipt.run_id;
      if (archivedPage) window.location.replace(chatLink(project, session));
      reload();
      void queue.refresh();
      queue.nudge();
      onSent();
    } catch (e) {
      if (!signal.aborted) setError(message(e));
    } finally {
      sending.current = undefined;
      if (signal.aborted) drafts.notify();
      else { setPending(readPending()); setBusy(false); }
    }
  }
  const tasksExpanded = !readOnly && tab === 'jobs';
  const [taskGuide, setTaskGuide] = useState<HTMLDivElement | null>(null);
  const previousTab = useRef(tab);
  useLayoutEffect(() => {
    // Opening the task list is explicit. Reloads and progress updates stay put.
    if (tasksExpanded && previousTab.current !== tab) {
      follow.current = null;
      scrollBox.current?.querySelector('.task-panel')?.scrollIntoView({block:'start'});
    }
    previousTab.current = tab;
  }, [tab, tasksExpanded]);
  const welcome = !!history && !archivedPage && history.messages.length === 0 && pending.length === 0 &&
    composer.saved.length === 0 && queue.items.length === 0 && !active && !queue.error && !error &&
    !historyError && !capsError && !docsError && !hadMessages.current && !tasksExpanded;
  const previousUnlinked = !!previous && !linked && !(serverScope && previous.can_link);
  const notice: ReactNode = (pilot || web.notice || !history?.can_send || !scopeReady || native === false || unverified ||
    recipientChanged || missingPrice || missingEdition || previousUnlinked || active || libraryNeedsRecipient || materialsOnly) ? <>
      {pilot && recipientVerified && (recipient?.enabled
        ? <p className="recipient-summary">
          <span>{pilot.content === 'offline' ? '本机演练 · 模拟回复，不外发' : recipient.recipient}</span>
          <a href={settingsLink({href:chatLink(project,session,anchor || undefined)}, '')}>查看或撤回授权</a>
        </p>
        : <section className="recipient-confirm">
          <div>
            <strong><Icon name="shield" size={17} />
              {pilot.content === 'offline' ? '本机演练 · 模拟回复，不外发' : '首次提问前，请确认模型接收方'}
            </strong>
            <p>{recipient?.recipient || '接收方未配置'}</p>
            {pilot.content !== 'offline' && <p>确认后，本课程的问题、讨论和获准使用的记忆、所选资料及文件片段可按需提供给此接收方。</p>}
          </div>
          <div className="recipient-action">
            <button type="button" className="primary" disabled={confirming || !recipient?.recipient || readOnly}
              onClick={() => void confirmRecipient()}>{confirming ? '正在确认…' : '确认接收方并允许发送'}</button>
            <span>确认后仍需手动发送</span>
          </div>
        </section>)}
      {materialsOnly && <p role="status" className="chat-composer-note">
        {needsMaterials ? '请选择资料库或在「本轮选项」中选材。' : '本轮仅依据资料，不联网，不使用记忆。'}
        <button type="button" disabled={busy} onClick={() => updateDraft({materialsOnly:false})}>恢复自动</button>
      </p>}
      {!materialsOnly && web.notice && <p role="status" className="chat-composer-note">{web.notice}</p>}
      {!history?.can_send && <p className="chat-composer-note chat-composer-blocker">
        {history?.send_blocker || '聊天模型尚未配置或此项目未启用聊天。可查看历史和学习内容。'}
      </p>}
      {!scopeReady && <p className="chat-composer-note">会话资料库尚未确认，保存或读取完成后才能发送。</p>}
      {native === false && <p className="chat-composer-note">当前模型仅支持普通聊天，不能调用工具检索资料或修改文件。</p>}
      {unverified ? <p className="chat-composer-note">暂时无法核对接收方，草稿和额度已保留。
        <button type="button" onClick={() => void queue.refresh()}>重新核对接收方</button></p>
        : recipientChanged && <p className="chat-composer-note">接收方已变化，请核对 {recipient?.recipient || '当前配置'}。
          {recipient?.enabled ? <button type="button" onClick={() => updateDraft({recipientRevision:recipient.revision})}>
            已核对新接收方</button> : '请先在设置中核对并授权。'}</p>}
      {!unverified && missingPrice && <p className="chat-composer-note">当前接收方没有报价，无法按已填的费用上限发送。</p>}
      {missingEdition && <p className="chat-composer-note">选材已变，请重新确认。
        <button type="button" onClick={() => updateDraft({editions:undefined})}>清除选材</button></p>}
      {!pilot && libraryNeedsRecipient && <p className="chat-composer-note">所选资料库需要先核对并授权聊天接收方。
        <a href={settingsLink({href: chatLink(project, session, anchor || undefined)}, '')}>前往设置</a></p>}
      {previousUnlinked && <p className="chat-composer-note">{history?.modern && previous?.can_link
        ? '选材已变，续聊只沿用当前授权范围内的历史。' : '上一轮的上下文无法安全续接，请在新消息中重述必要约定。'}</p>}
      {active && (!answering || !!prompt) && <p className="chat-composer-note">
        {answering ? '这条新消息将排队。请在上方补充当前回答。' : '新任务会在本会话排队。要修改当前任务，请使用上方的补充或修改按钮。'}
      </p>}
    </> : null;

  if (filesOpen) {
    const pendingFileDecision = !queue.error && queue.items.some(task => task.pending?.preview?.area === 'file');
    return <div className="chat-thread chat-files-view">
      <div className="chat-files-scroll">
        <div className="chat-files-inner">
          {pendingFileDecision && <div className="chat-files-decision" role="note">
            <span>有一项文件变更在会话任务中等待确认。</span>
            <button type="button" className="quiet" onClick={() => onTabChange?.('jobs')}>查看任务等待卡</button>
          </div>}
          <WorkspaceFiles project={project} expanded
            onExpandedChange={value => onTabChange?.(value ? 'workfiles' : null)} />
        </div>
      </div>
    </div>;
  }

  return <div className={'chat-thread' + (welcome ? ' chat-empty' : '')}>
    <div className="chat-scroll" ref={scrollBox}
      onWheel={() => { follow.current = null; }}
      onTouchMove={() => { follow.current = null; }}
      onKeyDown={() => { follow.current = null; }}
      onScroll={event => { returnScroll.current = event.currentTarget.scrollTop; }}>
      {welcome ? <div className="chat-welcome-head">
        <ChatScenery />
        <h1>今天想学点什么？</h1>
      </div> : <div className="chat-feed">
        {(error || historyError || capsError || docsError) && <p className="error" role="alert">
          {error || historyError || capsError || docsError} <button onClick={() => {setError(''); reload();}}>刷新历史</button></p>}
        {queue.error && <p role="alert" className="error">任务状态待核对。{queue.error}
          <button onClick={() => void queue.refresh()}>刷新任务</button></p>}
        {!readOnly && <TaskPanel items={queue.items} completedTurns={completedTurns} unverified={!!queue.error} project={project} session={session}
          guide={taskGuide}
          onCommand={queue.send} recipient={queue.recipientVerified ? recipient : undefined} refresh={queue.refresh} pending={queue.pending} forget={queue.forget}
          expanded={tasksExpanded} onExpandedChange={value => onTabChange?.(value ? 'jobs' : null)} />}
        {history?.before && <button onClick={() => void earlier()}>更早的消息</button>}
        {history?.messages.map(item => queue.error && item.task_id ? null : <ChatMessage key={item.id} project={project} item={item} refresh={refresh}
          materialCheck={history.modern && !readOnly ? {
            prepare:canPrepare && !archivedPage && item === history.messages.at(-1) ? () => prepareQuestion(item) : undefined,
          } : undefined}
          deliveredFiles={!readOnly && !tasksExpanded && item.task_id && completedTurns.get(item.task_id)?.turnId === item.id
            ? completedTurns.get(item.task_id)?.files : undefined}
          taskSettled={!!item.task_id && settled.has(item.id)}
          handoffHref={item.learning_handoff && studyLink(project, 'learn',
            {project, session, message: item.id, receipt: item.learning_handoff.receipt},
            {pathId: item.learning_handoff.path_id, handoff: true})}
          isOrigin={anchor === item.id} learnHref={studyLink(project, 'learn', {project, session, message: item.id})} />)}
        {archivedPage && <a href={chatLink(project, session)}>回到最新消息</a>}
        {!readOnly && pending.some(sent => sent.origin === 'activity') &&
          <div role="status" className="task-pending">
            这段对话还有发送结果待确认，请回到<a href={projectLink(project, 'activities')}>学习活动</a>核对。
          </div>}
        {!readOnly && pending.filter(sent => sent.origin !== 'activity').map(sent => <div key={sent.id} role="status" className="task-pending">
          {sent.id === sending.current ? '正在确认接收…' : '发送结果待确认。'}
          {typeof sent.body.prompt === 'string' && <p>{sent.body.prompt}</p>}
          {sent.body.materials_only === true && <small>这条消息仅依据资料。</small>}
          {sent.body.memory === false && <small>这条消息不使用记忆。</small>}
          <button disabled={busy} onClick={() => void recover(sent)}>按原编号查询</button>
          {!busy && !sent.runId && <button disabled={!canDispatch(sent)}
            onClick={() => void dispatch(sent)}>按原编号补交</button>}
          {!busy && !sent.runId && !canDispatch(sent) && <small>暂不能按原条件补交，仍可查询回执。</small>}
          {!busy && <button onClick={() => {
            clearChatSubmission(browserStore.tab, project, sent); setPending(readPending());
          }}>放弃本地回执</button>}
        </div>)}
        {!readOnly && composer.saved.map((other,index) => <aside key={index} className="task-pending">
          待核对的草稿<p className="verbatim">{other.prompt}</p>
          {other.materialsOnly && <small>这条消息仅依据资料。</small>}
          <button disabled={busy} onClick={() => setComposer(drafts.edit(index))}>编辑这条草稿</button>
          <button disabled={busy} onClick={() => setComposer(drafts.discard(index))}>放弃这条草稿</button>
        </aside>)}
        {!history && !historyError && !(error || capsError || docsError) &&
          <p role="status" className="chat-thread-state">正在读取对话…</p>}
      </div>}
    </div>
    {readOnly && history && <div className="chat-dock">
      <p className="chat-readonly-note">共享样例为只读，当前不能发送消息或保存更改。</p>
    </div>}
    {!readOnly && history && <div className="chat-dock" data-answering={answering}>
      <div ref={setTaskGuide} className="task-guide" />
      <ChatComposer prompt={prompt} onPrompt={text => updateDraft({prompt:text, memory})} onSend={send}
        disabled={!canSend || busy || duplicate || preparingUi} active={active}
        placeholder={welcome ? '让我查资料、讲概念，或整理一份笔记…' : answering ? '另发消息，加入队列…' : '继续提问…'}
        notice={notice}
        tools={<>
          <ChatLibrarySelection project={project} session={session} locked={busy} onChange={setLibraryScope}
            materialsOnly={materialsOnly} onMaterialsOnly={enabled => updateDraft({materialsOnly:enabled})} />
          <WebAccess state={web.state} materialsOnly={materialsOnly} returnHref={chatLink(project, session, anchor || undefined)} />
          <div className="chat-options-wrap" ref={optionsWrap}>
            <button ref={optionsButton} type="button" className="chat-tool" aria-label="本轮选项"
              aria-expanded={optionsOpen} aria-controls={optionsPanelId}
              onClick={() => {
                const next = !optionsOpen;
                setOptionsOpen(next);
                if (next) window.dispatchEvent(new CustomEvent('studyroute:popover', {detail:'options'}));
              }}>
              <Icon name="tune" size={16} /><span>选项</span>
            </button>
            {optionsOpen && <div ref={optionsPanel} style={optionsPlacement.style} id={optionsPanelId} className="chat-popover chat-options-popover"
              role="group" aria-label="本轮选项">
              <div className="chat-popover-head">
                <strong>本轮选项</strong>
                <button type="button" className="chat-popover-close" aria-label="关闭本轮选项"
                  onClick={() => {setOptionsOpen(false); optionsButton.current?.focus();}}>
                  <Icon name="close" size={16} />
                </button>
              </div>
              <label className="chat-field">学习主题
                <input maxLength={120} value={topic} onChange={event => onTopicChange(event.target.value)} />
              </label>
              {(recipient?.task_limits || limits) && <details className="new-task-options">
                <summary>本次接收方与额度 · {recipient?.recipient || '待核对'}</summary>
                <LimitInputs current={recipient?.task_limits ?? {}} priced={recipient?.cost_limit_available}
                  draft={limits} onChange={value => updateDraft({limits:value})} />
              </details>}
              <div className="memory-choice">
                <label className="settings-checkbox"><input type="checkbox" disabled={busy || materialsOnly}
                  checked={memory && !materialsOnly}
                  onChange={event => updateDraft({memory:event.target.checked})} />本轮允许使用记忆</label>
                <a href={studyLink(project, 'organizer', {project, session})}>管理记忆</a>
                <small>{materialsOnly ? '仅依据资料时，本轮关闭记忆。' : '关闭后，本轮不读写个人和工作区记忆。'}</small>
              </div>
              {materials.length > 0 && <fieldset><legend>本轮选材</legend>
                {materials.map(m => <label key={m.id}><input type="checkbox" checked={selected.includes(m.id)}
                  onChange={event => {
                    const next = {...editions};
                    if (event.target.checked) next[m.id] = m.version;
                    else delete next[m.id];
                    updateDraft({editions:next});
                  }} />{m.name}</label>)}
              </fieldset>}
              {options.length > 0 && <ChatReasoningChoice label="下一轮思考档位" options={options}
                value={supportedReasoning(options, choice)} onChange={value => {
                  browserStore.local.setItem(effortKey, value); setChoice(value);
                }} />}
            </div>}
          </div>
        </>} />
      {welcome && !prompt && <div className="chat-quick" aria-label="快捷建议">
        {quickPrompts.map(item => <button key={item.text} type="button" onClick={() => {
          updateDraft({prompt:item.text, memory});
          requestAnimationFrame(() => document.getElementById('chat-composer')?.focus());
        }}><Icon name={item.icon} size={16} /><span>{item.text}</span></button>)}
      </div>}
    </div>}
  </div>;
}
