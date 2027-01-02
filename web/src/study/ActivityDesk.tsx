import { browserStore } from '../browserSession.ts';
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, message, post, projectUrl, request } from '../api/client';
import type { components } from '../api/generated';
import type { ActivityDraft, Citation, Material, Snapshot } from '../api/client';
import { DeliveryMark, Sources, TeachingBody } from './Feedback';
import { Icon } from '../ui/Icon';
import { MarkdownBody } from '../ui/MarkdownBody';
import { ChatRetrieval, type RetrievalTrace } from './ChatRetrieval';
import { ChatFileSources, ChatWebSources, type ChatFileSource, type ChatWebSource } from './ChatWebSources';
import { ChatReasoningChoice, reasoningKey, supportedReasoning, type ReasoningChoice } from './ChatReasoningChoice';
import { useVisibleReceipt } from './useVisibleReceipt';
import { chapterQuiz, repeatablePost, sessionFor, useActivityView } from './activitySession';
import { rememberActivity, selectedActivity, type ActivityLocation } from './activitySelection';
import {
  acceptChatReceipt, clearChatSubmission, listChatSubmissions, startChatSubmission, type ChatSubmission,
} from './chatSubmission';
import type { StudySelection } from './LearningPaths';
import { ActivityCatalog, ActivityGlyph, names, type Capability } from './ActivityCatalog';
import { SectionTabs } from '../shell/SectionTabs';
import { sectionLink } from '../learning/navigation';

import {useRunProgress} from './useRunProgress';
import { ToolProgress } from './ToolProgress';
import {RunStatus} from './RunStatus';
import {runStates,runUrl,type RunPage} from './runProgress';

const emptyParts: Part[] = [];
const states: Record<string, string> = {
  queued: '待继续',
  running: '执行中',
  interrupted: '已中断，可继续',
  awaiting_confirmation: '等待确认',
  awaiting_answer: '等待补充说明',
  completed: '已完成',
  failed: '失败，可重试',
  canceled: '已取消',
};
type Part = {
  title?: string;
  text: string;
  sources: Citation[];
  speaker?: string;
  gap?: string;
  conflict?: string;
  unavailable?: string[];
  external_sources?: { url: string; title: string; quote: string; version: string }[];
};
type Output = {
  title?: string;
  text?: string;
  sources?: Citation[];
  external_sources?: ChatWebSource[];
  file_sources?: ChatFileSource[];
  web_notice?: string;
  plan?: string[];
  unresolved?: string;
  topics?: string[];
  proposal?: {goal:string; materials:{material_id:string;version:string}[]};
  outline?: { title: string; chapters: string[] };
  exploration?: {sources: Citation[]}[];
  steps?: Part[];
  lines?: Part[];
  nodes?: Part[];
  sections?: Part[];
  chapters?: Part[];
  file_type?: string;
  kind?: 'answer' | 'clarification' | 'insufficient_evidence';
};
type Job = {
  can_undo?: boolean;
  revision?: number;
  id: string;
  prompt: string;
  activity: string;
  state: string;
  workflow_state?: RunPage['state'];
  reason?: string | null;
  retrieval?: RetrievalTrace;
  output: Output;
  material_ids: string[];
  editions: Record<string, string>;
  parent_run_id: string | null;
  materials_only?: boolean;
  import_id?: string | null;
  source: components['schemas']['Pointer'] | null;
  error?: string;
  question_id: string | null;
  objective_id: string | null;
  session_id: string | null;
  attachment_ids: string[];
  tools: string[];
};

function ChatChoice({ label, checked, onChange }: {
  label: string; checked: boolean; onChange: (selected: boolean) => void;
}) {
  return <label><input type="checkbox" checked={checked} onChange={e => onChange(e.target.checked)} />{label}</label>;
}

function ClarificationInput({onAnswer}: {onAnswer: (answer: string) => void}) {
  const [answer, setAnswer] = useState('');
  return (
    <>
      <label>
        补充说明
        <input value={answer} onChange={e => setAnswer(e.target.value)} maxLength={2000} />
      </label>
      <button disabled={!answer.trim()} onClick={() => onAnswer(answer.trim())}>
        继续本次问答
      </button>
    </>
  );
}

function EditArtifact({job,base,update,run,chapter}:{job:Job;base:string;chapter:number;update:()=>Promise<void>;run:(action:()=>Promise<void>)=>Promise<void>}) {
  const parts=job.output.chapters || job.output.nodes || [];
  const [index,setIndex]=useState(chapter);
  const [text,setText]=useState(parts[chapter]?.text || '');
  const [preview,setPreview]=useState<{revision:number;token:string;edit:{text:string}}|null>(null);
  return <fieldset><legend>编辑第 {job.revision || 1} 版</legend>
    {!job.output.chapters && <select aria-label="修改位置" value={index} onChange={e=>{const i=Number(e.target.value);setIndex(i);setText(parts[i].text);setPreview(null);}}>
      {parts.map((p,i)=><option key={i} value={i}>{p.title || p.text.slice(0,48)}</option>)}
    </select>}
    <textarea aria-label="修改正文" value={text} onChange={e=>{setText(e.target.value);setPreview(null);}}/>
    <button disabled={!text.trim()} onClick={()=>void run(async()=>{
      setPreview(await post(base+'/edits/preview?revision='+(job.revision||1),{[job.activity==='book'?'chapter':'node']:index,text}));
    })}>预览修改</button>
    {preview && <><p>预览 · {preview.edit.text}</p><button onClick={()=>void run(async()=>{
      await post(base+'/edits/apply',preview); await update();
    })}>应用此预览</button></>}
    {(job.can_undo ?? ((job.revision || 1)>1)) && <button onClick={()=>void run(async()=>{
      await post(base+'/edits/undo?revision='+job.revision,{}); await update();
    })}>撤销上次修改</button>}
  </fieldset>;
}

function JobOutput({
  job,
  projectId,
  objective,
  session,
  run,
  update,
  latestRevision,
  versionState,
  onRecheckLatest,
  openOnLoad,
  onOpenLatest,
}: {
  job: Job;
  projectId: string;
  objective: string;
  session: string;
  update:()=>Promise<void>;
  run: (f: () => Promise<void>) => Promise<void>;
  latestRevision?: number | null;
  versionState?: 'checking' | 'ready' | 'failed';
  onRecheckLatest?: () => void;
  openOnLoad?: boolean;
  onOpenLatest?: () => void;
}) {
  const quizView = useActivityView(window.location.hash);
  const endpoint = projectUrl(projectId) + '/activities/' + job.id,
    o = job.output;
  const chatTurn = job.activity === 'chat' && o.sources?.some(source => source.citation_index !== undefined)
    ? job.id : undefined;
  const parts = o.steps || o.lines || o.nodes || o.chapters || o.sections || emptyParts;
  const chatAnswer = job.activity === 'chat' && o.kind === 'answer';
  const chatHelp = chatAnswer && !!job.objective_id;
  const track = chatHelp || (!!job.objective_id && ['solve', 'audio', 'diagram', 'book'].includes(job.activity));
  const [opened, setOpened] = useState(false);
  const [opening, setOpening] = useState(!!openOnLoad && track);
  const registration = useRef<Promise<void> | null>(null);
  const [openId, setOpenId] = useState(() => crypto.randomUUID());
  const visible = !track || opened;
  const [chapter, setChapter] = useState(0),
    [placeReady, setPlaceReady] = useState(!o.chapters),
    [placeError, setPlaceError] = useState('');
  useEffect(() => {
    let live = true;
    if (o.chapters) {
      request<{ chapter: number }>(endpoint + '/place')
        .then((p) => {
          if (live) {
            setChapter(p.chapter);
            setPlaceReady(true);
          }
        })
        .catch((e) => {
          if (live) setPlaceError(message(e));
        });
    }
    return () => {
      live = false;
    };
  }, [endpoint, o.chapters]);
  async function turnPage(index: number) {
    await request(endpoint + '/place', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chapter: index }),
    });
    setOpened(false);
    setOpenId(crypto.randomUUID());
    setChapter(index);
  }
  const chapterGap = o.chapters?.[chapter]?.gap;
  const ref = useRef<HTMLElement>(null);
  const display = useCallback(
    async (delivery: string) => {
      if (track)
        await Promise.all(
          (chatHelp ? [o] : parts).flatMap((_, index) =>
            !o.chapters || index === chapter
              ? [post(endpoint + '/display', { index, delivery, session_id: session,revision:job.revision,open_id:openId })]
              : [],
          ),
        );
    },
    [endpoint, parts, track, o, chatHelp, chapter, session,job.revision,openId],
  );
  // Each edition has its own open ID. Do not show the new edition until
  // its first display has been registered, including the restored book chapter.
  useEffect(() => {
    if (!opening || !placeReady || chapterGap) return;
    let live = true;
    registration.current ??= display('uncertain');
    void registration.current.then(
      () => { if (live) { setOpened(true); setOpening(false); } },
      error => { if (live) { setPlaceError(message(error)); setOpening(false); } },
    );
    return () => { live = false; };
  }, [opening, placeReady, chapterGap, display]);
  const delivered = useCallback(() => display('delivered'), [display]);
  const receipt = useVisibleReceipt(ref, track && visible && !chapterGap, delivered);
  const plan = o.plan || o.topics || o.outline?.chapters;
  return (
    <>
      <h3>{o.title || o.outline?.title || job.prompt}</h3>
      {plan && (
        <ol>
          {plan.map((t, i) => (
            <li key={i}>{t}</li>
          ))}
        </ol>
      )}
      {!!o.exploration?.length && (
        <details>
          <summary>选材探索与原文样本</summary>
          {o.exploration.map(({sources}, i) => <Sources key={i} projectId={projectId} sources={sources} />)}
        </details>
      )}
      {job.activity === 'solve' && o.unresolved && <p>未解决的条件：{o.unresolved}</p>}
      {o.text && !chatHelp && (
        <>
          {chatAnswer ? <MarkdownBody className="chat-answer" text={o.text} /> : <p>{o.text}</p>}
          <Sources projectId={projectId} sources={o.sources || []} turnId={chatTurn} />
        </>
      )}
      {placeError && <p role="alert">{placeError}</p>}
      {o.chapters && o.chapters.length > 0 && placeReady && (
        <label>
          当前教材章节
          <select
            disabled={opening && !chapterGap}
            value={chapter}
            onChange={(e) => {
              const index = Number(e.target.value);
              void run(() => turnPage(index));
            }}
          >
            {o.chapters.map((p, i) => (
              <option key={i} value={i}>
                第 {i + 1} 章 · {p.title}{p.gap ? '（未完成）' : ''}
              </option>
            ))}
          </select>
        </label>
      )}
      {chapterGap && <p role="alert">{chapterGap}</p>}
      {opening && placeReady && !chapterGap && <p role="status">正在打开最新版…</p>}
      {(parts.length > 0 || chatHelp) && placeReady && !chapterGap && !visible && !opening && (
        <button
          onClick={() =>
            void run(async () => {
              await display('uncertain');
              setPlaceError('');
              setOpened(true);
            })
          }
        >
          打开{names[job.activity]}内容
        </button>
      )}
      {visible && placeReady && !chapterGap && (
        <article ref={ref}>
          {job.state==='completed' && (job.workflow_state==='completed' || (job.activity==='research' && job.workflow_state==='partial')) &&
            ['book','research'].includes(job.activity) &&
            <button onClick={()=>void run(async()=>{
              const downloadId = crypto.randomUUID();
              if(track && o.chapters) for(const index of o.chapters.keys()){
                await post(endpoint+'/display',{index,revision:job.revision,delivery:'uncertain',session_id:session,open_id:downloadId});
              }
              const link=document.createElement('a');
              link.href=endpoint+'/download?revision='+(job.revision||1);
              link.download='';link.click();
            })}>下载此版成稿</button>}
          {job.state==='completed' && job.workflow_state==='completed' && ['book','diagram'].includes(job.activity) && (
            versionState !== 'ready' || latestRevision == null
              ? <section className="version-note" role="note">
                  {versionState === 'failed'
                    ? <><p>无法确认最新版本，暂不能修改。</p>
                        {onRecheckLatest && <button type="button" onClick={() => onRecheckLatest()}>重新核对最新版</button>}</>
                    : <p>正在确认最新版本，确认前不能修改。</p>}
                </section>
              : latestRevision > (job.revision || 1)
                ? <section className="version-note" role="note">
                    <p><strong>历史版本</strong> · 正在查看第 {job.revision || 1} 版，最新为第 {latestRevision} 版。修改只会在最新版上进行。</p>
                    <button type="button" onClick={() => onOpenLatest ? onOpenLatest() : void run(update)}>去最新版修改</button>
                  </section>
                : <EditArtifact key={chapter+'.'+job.revision} job={job} base={endpoint} chapter={chapter} update={update} run={run}/>
          )}

          {chatHelp && (
            <>
              <TeachingBody text={o.text ?? ''} />
              <Sources projectId={projectId} sources={o.sources || []} turnId={chatTurn} />
            </>
          )}
          {job.activity === 'chat' && o.web_notice && <p>{o.web_notice}</p>}
          {job.activity === 'chat' && <>
            <ChatWebSources sources={o.external_sources} />
            <ChatFileSources base={projectUrl(projectId)} sources={o.file_sources} />
          </>}
          {o.file_type === 'image/png' && (
            <>
              <DeliveryMark />
              <img
                className="teaching-diagram"
                src={endpoint + '/file?revision=' + (job.revision || 1)}
                alt={o.title || '教学图示'}
              />
              <DeliveryMark />
            </>
          )}
          {o.file_type === 'audio/wav' && (
            <audio
              controls
              src={endpoint + '/file'}
              onEnded={() => {
                if (track) void run(delivered);
              }}
            />
          )}
          {parts.map(
            (p, i) =>
              (!o.chapters || chapter === i) && (
                <section key={i}>
                  <DeliveryMark />
                  {p.title && <h4>{p.title}</h4>}
                  {p.speaker && <b>{p.speaker === 'host' ? '主持人' : '讲解者'}</b>}
                  <p className="verbatim">{p.text}</p>
                  {p.gap && <p>资料缺口 {p.gap}</p>}
                  {p.conflict && <p>来源冲突：{p.conflict}</p>}
                  <Sources projectId={projectId} sources={p.sources || []} />
                  {p.external_sources?.map((s, k) => (
                    <blockquote key={k}>
                      <a href={s.url} target="_blank" rel="noreferrer">
                        {s.title}
                      </a>{' '}
                      {s.quote}
                    </blockquote>
                  ))}
                  <DeliveryMark />
                  {o.chapters && (
                    <button
                      onClick={() =>
                        void run(() =>
                          chapterQuiz(
                            quizView.current,
                            projectId,
                            endpoint + '/chapters/' + i + '/quizzes' + (job.revision ? '?revision='+job.revision : ''),
                            job.objective_id || objective,
                            job.material_ids,
                          ),
                        )
                      }
                    >
                      本章检查题
                    </button>
                  )}
                </section>
              ),
          )}
          {receipt.error && <button onClick={receipt.retry}>重试展示回执</button>}
        </article>
      )}
    </>
  );
}
export function ActivityDesk({
  readOnly = false,
  projectId,
  materials,
  selected,
  explicitSelection,
  snapshot,
  selection,
  tab,
}: {
  projectId: string;
  materials: Material[];
  selected: string[];
  explicitSelection: boolean;
  readOnly?: boolean;
  snapshot: Snapshot;
  selection: StudySelection | null;
  tab?: string | null;
}) {
  const endpoint = projectUrl(projectId),
    session = sessionFor(projectId, selection);
  const [caps, setCaps] = useState<Capability[]>([]),
    [jobs, setJobs] = useState<Job[]>([]),
    [job, setJob] = useState<Job | null>(null);
  const [followup, setFollowup] = useState('');
  const [questionForFollowup, setQuestionForFollowup] = useState<string | null>(null);
  const [memory, setMemory] = useState(true);
  const [followupMemory, setFollowupMemory] = useState(true);
  const [regenerateMemory, setRegenerateMemory] = useState(true);
  const [followupWeb, setFollowupWeb] = useState(false);
  const [regenerateWeb, setRegenerateWeb] = useState(false);
  const [reasoning, setReasoning] = useState<Record<string, ReasoningChoice>>({});
  const chat = caps.find(c => c.name === 'chat');
  const chatWebAvailable = !!chat?.enabled && chat.tools.includes('web');
  const reasoningEfforts = chat?.reasoning_efforts ?? [];
  function sessionReasoning(sessionId: string) {
    const key = reasoningKey(projectId, sessionId);
    return supportedReasoning(reasoningEfforts, reasoning[key] ?? browserStore.local.getItem(key));
  }
  function rememberReasoning(sessionId: string, choice: ReasoningChoice) {
    const key = reasoningKey(projectId, sessionId);
    if (choice === 'auto') browserStore.local.removeItem(key);
    else browserStore.local.setItem(key, choice);
    setReasoning(previous => ({ ...previous, [key]: choice }));
  }
  const [kind, setKind] = useState('chat'),
    [prompt, setPrompt] = useState(''),
    [activityIds, setActivityIds] = useState(selected),
    [chatIds, setChatIds] = useState(explicitSelection ? selected : []),
    [extra, setExtra] = useState<string[]>([]);
  const [attachments, setAttachments] = useState<{ id: string; name: string }[]>([]),
    [linked, setLinked] = useState(false);
  const [busy, setBusy] = useState(false),
    [error, setError] = useState('');
  const [openAfterLatest, setOpenAfterLatest] = useState<string | null>(null);
  const [latestCheck, setLatestCheck] = useState<{id:string; revision:number; latest:number|null; state:'checking'|'ready'|'failed'} | null>(null);
  const latestCheckRef = useRef(latestCheck);
  latestCheckRef.current = latestCheck;
  const jobRevisionRef = useRef(0);
  jobRevisionRef.current = job?.revision || 1;
  const [hash, setHash] = useState(() => window.location.hash);
  const requestedRun = new URLSearchParams(hash.split('?')[1] ?? '').get('run');
  const lastRun = useRef<string | null>(requestedRun);
  const view = useActivityView();
  const selectionRef=useRef<ActivityLocation|null>(null);
  const openGeneration=useRef(0);
  const navigation = useRef(0);
  const ids = kind === 'chat' ? chatIds : activityIds;
  const setIds = kind === 'chat' ? setChatIds : setActivityIds;
  const doing = useRef(false);
  const readPending = useCallback(() => listChatSubmissions(browserStore.tab, projectId, 'activity'), [projectId]);
  const [pending, setPending] = useState(readPending);
  const syncPending = useCallback(() => setPending(readPending()), [readPending]);
  const {page:progress,events,error:progressError,reconnect}=useRunProgress(endpoint,'activity',job?.id??null);
  const reload = useCallback(async () => {
    const signal = view.current;
    const [c, j] = await Promise.all([
      request<Capability[]>(endpoint + '/capabilities', { signal }),
      request<Job[]>(endpoint + '/activities', { signal }),
    ]);
    if (!signal.aborted) { setCaps(c); setJobs(j); }
    return j;
  }, [endpoint, view]);
  const open = useCallback(
    async (id: string, revision?:number) => {
      const signal = view.current;
      if (signal.aborted) return;
      const ticket=++openGeneration.current;
      if (selectionRef.current?.id !== id || selectionRef.current.revision !== revision) navigation.current++;
      if (selectionRef.current?.id !== id) {
        setJob(null);
        setFollowup('');
        setQuestionForFollowup(null);
        setFollowupWeb(false);
        setRegenerateWeb(false);
        setFollowupMemory(true);
        setRegenerateMemory(true);
      }
      selectionRef.current={id,revision};
      setLatestCheck({id, revision: revision ?? 0, latest: null, state: 'checking'});
      const base = endpoint + '/activities/' + id;
      const latestRequest = revision !== undefined
        ? request<Job>(base, {signal, cache:'no-store'}).catch(() => null)
        : Promise.resolve(null);
      const found = await request<Job>(revision ? base+'?revision='+revision : base, {signal, cache:'no-store'});
      if (ticket !== openGeneration.current || found.id !== id || signal.aborted) return;
      if (!rememberActivity(projectId, {id, revision}, signal)) return;
      const foundRevision = typeof found.revision === 'number' && found.revision > 0 ? found.revision : 1;
      setJob(found);
      if (revision === undefined) {
        const latestRevision = typeof found.revision === 'number' && found.revision > 0 ? found.revision : null;
        setLatestCheck({id, revision: foundRevision, latest: latestRevision, state: latestRevision === null ? 'failed' : 'ready'});
        setJobs(previous => previous.map(item => item.id === found.id
          ? { ...item, state: found.state, workflow_state: found.workflow_state }
          : item));
        return true;
      }
      setLatestCheck({id, revision: foundRevision, latest: null, state: 'checking'});
      const latest = await latestRequest;
      if (ticket !== openGeneration.current || signal.aborted) return;
      const latestRevision = latest && latest.id === id && typeof latest.revision === 'number' && latest.revision > 0
        ? latest.revision : null;
      setLatestCheck({id, revision: foundRevision, latest: latestRevision, state: latestRevision === null ? 'failed' : 'ready'});
      return true;
    },
    [endpoint, projectId, view],
  );
  const lookupChat = useCallback(async (sent: ChatSubmission, signal: AbortSignal) => {
    if (sent.runId) return sent;
    try {
      const receipt = await request<components['schemas']['ChatReceipt']>(
        endpoint + '/runs/activity/receipts/' + encodeURIComponent(sent.id), {signal},
      );
      if (signal.aborted) return null;
      const accepted = acceptChatReceipt(browserStore.tab, projectId, sent, receipt.run_id);
      syncPending();
      return accepted;
    } catch (error) {
      if (signal.aborted || (error instanceof ApiError && error.status === 404)) return null;
      throw error;
    }
  }, [endpoint, projectId, syncPending]);

  const openChat = useCallback(async (sent: ChatSubmission) => {
    if (!sent.runId || !await open(sent.runId)) return false;
    clearChatSubmission(browserStore.tab, projectId, sent);
    syncPending();
    return true;
  }, [open, projectId, syncPending]);

  useEffect(() => {
    const requested = new URLSearchParams(window.location.hash.split('?')[1]).get('run');
    const restored = requested ? {id: requested, revision: undefined} : selectedActivity(projectId);
    const signal = view.current;
    let active = true;
    const lookupError = (error: unknown) => {
      if (active && !signal.aborted) setError(message(error));
    };
    const list = reload().catch(error => { lookupError(error); return []; });
    async function recover(initial: boolean) {
      const ticket = navigation.current;
      const found = (await Promise.all(readPending()
        .map(sent => lookupChat(sent, signal).catch(error => { lookupError(error); return null; }))))
        .filter((sent): sent is ChatSubmission => sent !== null);
      if (!active || signal.aborted || navigation.current !== ticket || selectionRef.current) return;
      if (!requested && found.length === 1 && await openChat(found[0]).catch(error => { lookupError(error); return false; })) return;
      const jobs = initial ? await list : [];
      if (active && !signal.aborted && navigation.current === ticket && !selectionRef.current
        && restored && jobs.some(job => job.id === restored.id)) {
        await open(restored.id, restored.revision).catch(lookupError);
      }
    }
    const online = () => { void recover(false); };
    window.addEventListener('online', online);
    void recover(true);
    return () => { active = false; window.removeEventListener('online', online); };
  }, [reload, lookupChat, openChat, open, projectId, view, readPending]);
  useEffect(() => {
    const onHash = () => setHash(window.location.hash);
    window.addEventListener('hashchange', onHash);
    return () => window.removeEventListener('hashchange', onHash);
  }, []);
  useEffect(() => {
    if (lastRun.current === requestedRun) return;
    lastRun.current = requestedRun;
    if (!requestedRun || selectionRef.current?.id === requestedRun) return;
    const signal = view.current;
    setError('');
    void open(requestedRun).catch(error => { if (!signal.aborted) setError(message(error)); });
  }, [requestedRun, open, view]);
  const observedRevision=progress && !progress.has_more ? progress.run_id+'.'+progress.last_seq+'.'+progress.state : '';
  useEffect(()=>{
    const selected=selectionRef.current;
    if(!observedRevision || !selected || selected.id!==job?.id)return;
    const checking=latestCheckRef.current;
    if(checking?.id===selected.id && checking.revision===jobRevisionRef.current && checking.state==='checking')return;
    void open(selected.id,selected.revision).catch(e=>setError(message(e)));
  },[observedRevision,job?.id,open]);
  async function run(f: () => Promise<void>) {
    if (doing.current) return;
    const signal = view.current;
    doing.current = true;
    setBusy(true);
    setError('');
    try {
      await f();
    } catch (e) {
      if (!signal.aborted) setError(message(e));
    } finally {
      doing.current = false;
      if (!signal.aborted) setBusy(false);
    }
  }

  async function sendChat(sent: ChatSubmission) {
    const signal = view.current;
    const ticket = navigation.current;
    let created: RunPage;
    try {
      created = await post<RunPage>(endpoint + '/runs/activity', {...sent.body, request_id: sent.id});
    } catch (error) {
      // Only errors which reject admission outright may drop the receipt. A timeout is ambiguous.
      if (error instanceof ApiError && [400, 403, 422].includes(error.status)) {
        clearChatSubmission(browserStore.tab, projectId, sent);
        if (!signal.aborted) syncPending();
      }
      throw error;
    }
    const accepted = acceptChatReceipt(browserStore.tab, projectId, sent, created.run_id);
    if (!accepted || signal.aborted) return;
    syncPending();
    await reload();
    if (!signal.aborted && navigation.current === ticket) await openChat(accepted);
  }

  async function checkChat(sent: ChatSubmission) {
    const signal = view.current;
    const ticket = navigation.current;
    const accepted = await lookupChat(sent, signal);
    if (accepted && !signal.aborted && navigation.current === ticket) await openChat(accepted);
  }

  async function start(original?: Job, nextPrompt?: string) {
    const signal = view.current;
    const localTools = original ? original.tools.filter(tool => tool !== 'web') : ['materials'];
    const materialsOnly = original?.activity === 'chat' && original.materials_only;
    const chatTools = (web: boolean) =>
      web && chatWebAvailable && !materialsOnly ? [...localTools, 'web'] : localTools;
    const spec = original
      ? {
          activity: original.activity,
          prompt: nextPrompt ?? original.prompt,
          parent_run_id: nextPrompt ? original.id : original.parent_run_id,
          source: original.source,
          editions: original.activity === 'chat'
            ? Object.fromEntries(original.material_ids.map(id => [id, original.editions[id]]))
            : original.editions,
          material_ids: original.material_ids,
          tools: original.activity === 'chat'
            ? chatTools(!original.source && (nextPrompt ? followupWeb : regenerateWeb))
            : original.tools,
          attachment_ids: original.attachment_ids,
          objective_id: original.objective_id,
          question_id: original.question_id,
          session_id: original.session_id,
          import_id: original.import_id,
        }
      : {
          activity: kind,
          prompt,
          material_ids: ids,
          editions: Object.fromEntries(materials.filter(m => ids.includes(m.id)).map(m => [m.id, m.version])),
          attachment_ids: attachments.map((a) => a.id),
          tools: kind === 'chat' ? chatTools(extra.includes('web')) : ['materials', ...extra],
          session_id: session,
          objective_id: snapshot.objective.id,
          question_id:
            linked && ['chat', 'solve', 'audio', 'diagram', 'book'].includes(kind)
              ? snapshot.question?.question_id
              : null,
        };
    const effort = spec.activity === 'chat' && spec.session_id && !spec.tools.includes('web')
      && !spec.attachment_ids.length && !('import_id' in spec && spec.import_id)
      && !original?.tools.includes('web')
      ? sessionReasoning(spec.session_id) : 'auto';
    const body: ActivityDraft = effort === 'auto' ? spec : {...spec, reasoning_effort: effort};
    if (spec.activity === 'chat') {
      const useMemory = !original ? memory : nextPrompt ? followupMemory : regenerateMemory;
      const input: ActivityDraft = {...body, activity:'chat', web_requested:spec.tools.includes('web'),
        ...(materialsOnly ? {materials_only:true, memory:false} : useMemory ? {} : {memory:false}),
        ...(materialsOnly && nextPrompt && questionForFollowup === original.id
          ? {include_parent_question:true} : {})};
      const sent = startChatSubmission(browserStore.tab, projectId, input, 'activity', session);
      syncPending();
      if (!original) { setExtra([]); setMemory(true); }
      else if (nextPrompt) { setFollowupWeb(false); setFollowupMemory(true); setQuestionForFollowup(null); }
      else { setRegenerateWeb(false); setRegenerateMemory(true); }
      await sendChat(sent);
    } else {
      const created = await repeatablePost<RunPage>(endpoint + '/runs/activity', body);
      if (signal.aborted) return;
      await reload();
      if (signal.aborted) return;
      await open(created.run_id);
    }
    if (!signal.aborted) setFollowup('');
  }
  const [canceling, setCanceling] = useState(false);
  async function cancel() {
    if (!job || canceling) return;
    setCanceling(true);
    try {
      await command('cancel');
    } catch (e) {
      setError(message(e));
    } finally {
      setCanceling(false);
    }
  }
  async function command(action: string) {
    if (!job || !progress || progress.has_more) return;
    const base=runUrl(endpoint,'activity',job.id);
    try{
      const query = new URLSearchParams();
      if (action !== 'cancel' || progress.engine_version === 2) query.set('after', String(progress.last_seq));
      if (progress.engine_version === 2 && job.revision && action !== 'cancel') {
        query.set('artifact_revision', String(job.revision));
      }
      await post(base+'/'+action+(query.size ? '?'+query : ''),{});
      await reload();
      if(selectionRef.current?.id===job.id) await open(job.id,selectionRef.current.revision);
    } catch (error) {
      if (!(job.activity === 'chat' && error instanceof ApiError && error.status === 409)) throw error;
      if (selectionRef.current?.id === job.id) await open(job.id, selectionRef.current.revision);
    } finally { reconnect(); }
  }
  async function answerClarification(answer: string) {
    if (!job || !progress || progress.has_more || progress.reason !== 'clarification_required') return;
    const body: components['schemas']['ClarificationAnswer'] = {answer, after: progress.last_seq};
    try {
      await post(runUrl(endpoint, 'activity', job.id) + '/answer', body);
      await reload();
      if (selectionRef.current?.id === job.id) await open(job.id, selectionRef.current.revision);
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 409)) throw error;
      if (selectionRef.current?.id === job.id) await open(job.id, selectionRef.current.revision);
    } finally {
      reconnect();
    }
  }
  const allowed = caps.find((c) => c.name === kind);
  const viewedRevision = job?.revision || 1;
  const versionState = job && latestCheck?.id === job.id && latestCheck.revision === viewedRevision
    ? latestCheck.state : 'checking';
  const latestForJob = versionState === 'ready' ? latestCheck?.latest ?? null : null;
  useEffect(() => {
    if (openAfterLatest && job?.id === openAfterLatest && versionState === 'ready'
      && (job.revision || 1) >= (latestForJob ?? 0)) setOpenAfterLatest(null);
  }, [job?.id, job?.revision, latestForJob, openAfterLatest, versionState]);
  const isChat = job?.activity === 'chat';
  const controls = isChat ? progress?.chat_runtime : null;
  const actions = controls?.allowed_actions ?? progress?.allowed_actions;
  const actionsReady = progress && !progress.has_more && !(isChat && progressError);
  const needsReconciliation = (isChat || !!actions) && (controls?.phase === 'reconciliation_required'
    || progress?.reason === 'external_result_unknown' || progress?.reason === 'capability_changed');
  const canRetry = actionsReady && (actions
    ? actions.includes('retry')
    : !needsReconciliation && ['queued','failed','interrupted'].includes(progress.state)
      && !['budget_exhausted','missing_evidence','conditions_unresolved','chapter_gap'].includes(progress.reason ?? ''));
  const oldCanCancel = progress && ['queued','running','waiting','interrupted'].includes(progress.state);
  const canCancel = isChat || actions
    ? actionsReady && (actions ? actions.includes('cancel') : oldCanCancel)
    : oldCanCancel;
  const canAnswer = actionsReady && !controls?.pending && (!controls || controls.allowed_actions.includes('answer'));
  const worksMode = tab === 'works';
  const here = window.location.hash;
  const activitiesHref = sectionLink(here, '');
  const worksHref = sectionLink(here, 'works');
  return (
    <section className={worksMode ? 'activity-desk works-mode' : 'activity-desk'}>
      <h1>学习活动与作品</h1>
      <SectionTabs label="学习活动分区" current={worksMode ? worksHref : activitiesHref} items={[
        {label:'学习活动', href:activitiesHref},
        {label:'我的作品', href:worksHref},
      ]} />
      {error && <p role="alert">{error}</p>}
      {pending.map(sent => <fieldset key={sent.id} disabled={busy}>
        <legend>上一条聊天发送</legend>
        {typeof sent.body.prompt === 'string' && <p>{sent.body.prompt}</p>}
        <p>{sent.runId ? '后端已收到，可以打开原消息。' : '尚未确认后端是否收到，系统不会自动重发。'}</p>
        <button onClick={() => void run(() => checkChat(sent))}>
          {sent.runId ? '打开上一条' : '查找上一条'}
        </button>
        {!sent.runId && <>
          <button onClick={() => void run(() => sendChat(sent))}>按原编号补交</button>
          <button onClick={() => { clearChatSubmission(browserStore.tab, projectId, sent); syncPending(); }}>
            不再从这里找回
          </button>
          <p>不再找回不会取消后端可能已经收到的消息，你仍可从已保存活动中查看。</p>
        </>}
      </fieldset>)}
      {!worksMode && <fieldset className="activity-create" disabled={busy || readOnly}>
        <legend>创建活动</legend>
        <ActivityCatalog items={caps} selected={kind} onSelect={(name) => { setKind(name); setExtra([]); }} />
        <label>
          学习任务
          <textarea value={prompt} onChange={(e) => setPrompt(e.target.value)} />
        </label>
        {kind === 'chat' && reasoningEfforts.length > 0 && !attachments.length
          && !(chatWebAvailable && extra.includes('web')) && (
          <ChatReasoningChoice label="思考档位" options={reasoningEfforts}
            value={sessionReasoning(session)} onChange={choice => rememberReasoning(session, choice)} />
        )}
        <fieldset>
          <legend>本次选材</legend>
          {materials.map((m) => (
            <label key={m.id}>
              <input
                type="checkbox"
                checked={ids.includes(m.id)}
                onChange={(e) =>
                  setIds(e.target.checked ? [...ids, m.id] : ids.filter((id) => id !== m.id))
                }
              />
              {m.name}
            </label>
          ))}
        </fieldset>
        {kind === 'chat' && chat && <ChatChoice label="本轮允许使用记忆" checked={memory} onChange={setMemory} />}
        {kind === 'chat' && chat && (chatWebAvailable ? <>
          <ChatChoice label="本轮允许网页检索" checked={extra.includes('web')}
            onChange={selected => setExtra(selected ? ['web'] : [])} />
          <p>按设置中的联网范围，搜索服务会收到公开搜索词，阅读网页时目标网站会收到访问请求。</p>
        </> : <p>当前未配置网页检索，仍可使用本地材料问答。</p>)}
        {kind !== 'chat' && allowed?.tools
          .filter((t) => t !== 'materials')
          .map((t) => (
            <label key={t}>
              <input
                type="checkbox"
                checked={extra.includes(t)}
                onChange={(e) =>
                  setExtra(e.target.checked ? [...extra, t] : extra.filter((x) => x !== t))
                }
              />
              {t === 'web' ? '允许网页检索' : '允许论文检索'}
            </label>
          ))}
        <label className="upload-control activity-attachment">
          <Icon name="upload" size={16} />本次临时附件
          <input
            type="file"
            onChange={(e) => {
              const file = e.target.files?.[0];
              if (!file || readOnly) return;
              void run(async () => {
                const form = new FormData();
                form.append('file', file);
                const item = await request<{ id: string; name: string }>(
                  endpoint + '/attachments?session_id=' + encodeURIComponent(session),
                  { method: 'POST', body: form },
                );
                setAttachments((prev) => [...prev, item]);
              });
            }}
          />
        </label>
        {attachments.map((a) => (
          <button
            key={a.id}
            onClick={() => setAttachments((prev) => prev.filter((x) => x.id !== a.id))}
          >
            移除 {a.name}
          </button>
        ))}
        {snapshot.question && ['chat', 'solve', 'audio', 'diagram', 'book'].includes(kind) && (
          <label>
            <input type="checkbox" checked={linked} onChange={(e) => setLinked(e.target.checked)} />
            关联当前题目「{snapshot.question.prompt}」
          </label>
        )}
        <button className="primary"
          disabled={!allowed?.enabled || !prompt.trim()}
          onClick={() => void run(() => start())}
        >
          创建活动
        </button>
      </fieldset>}
      <fieldset className="activity-saved" disabled={busy}>
        <legend>继续任务或打开作品</legend>
        {worksMode && !job && jobs.length > 0 && <ul className="works-list">
          {jobs.map(item => <li key={item.id}>
            <button type="button" onClick={() => void run(async () => { await open(item.id); })}>
              <ActivityGlyph kind={item.activity} />
              <span><strong>{item.prompt}</strong>
                <small>{names[item.activity] || item.activity}</small>
              </span>
              <span className="work-status">{item.workflow_state ? runStates[item.workflow_state] : states[item.state]}</span>
              <span className="work-open">打开</span>
            </button>
          </li>)}
        </ul>}
        {worksMode && !job && !jobs.length && <p className="muted">还没有作品。可以在「学习活动」中创建。</p>}
        {(!worksMode || job) && <select
          aria-label="已保存活动"
          value={job?.id || ''}
          onChange={(e) => void run(async () => { await open(e.target.value); })}
        >
          <option value="" disabled>
            选择活动
          </option>
          {jobs.map((j) => (
            <option key={j.id} value={j.id}>
              {names[j.activity]} · {j.prompt} · {j.workflow_state ? runStates[j.workflow_state] : states[j.state]}
            </option>
          ))}
        </select>}
        {job && (
          <>
            <RunStatus page={progress} events={events} error={progressError}
              stateText={needsReconciliation ? '结果待核对' : undefined}
              reasonText={isChat && progress?.reason === 'missing_evidence' ? '当前资料不足以回答这个问题'
                : isChat && progress?.reason === 'external_result_unknown' ? '请求可能已被处理，系统不会自动重发'
                : isChat && progress?.reason === 'capability_changed' ? '当前服务无法继续这次执行'
                : undefined} />
            {isChat && <ToolProgress key={job.id} base={endpoint} runId={job.id} status={progress?.has_more ? null : controls}
              ready={!!actionsReady && !busy && !canceling} refresh={reconnect} />}
            {isChat && job.retrieval && <ChatRetrieval key={'retrieval-' + job.id} project={projectId}
              turnId={job.id} trace={job.retrieval} state={job.workflow_state ?? 'completed'} reason={job.reason}
              editions={job.editions} onOpen={async () => {
                if (selectionRef.current?.id !== job.id) return;
                const fresh = await open(job.id, selectionRef.current.revision);
                if (fresh) reconnect();
                return fresh;
              }} />}
            {isChat && progress?.state === 'canceled' && (
              <p>取消后不会显示迟到的回答。已发出的模型请求仍可能产生用量，可刷新进度核对回执。</p>
            )}
            {job.error && <p role="alert">{job.error}</p>}
            {canRetry && (
              <button onClick={() => void run(() => command('retry'))}>从已存步骤恢复</button>
            )}
            {job.activity === 'book' && job.state === 'completed' && progress
              && !progress.has_more && (!actions || actions.includes('retry-partial')) && progress.reason === 'chapter_gap' && (
                <button onClick={() => void run(() => command('retry'))}>仅重试失败章节</button>
            )}
            {job.activity === 'research' && job.state === 'completed' && progress
              && !progress.has_more && (!actions || actions.includes('retry-partial')) && ['partial','failed'].includes(progress.state)
              && job.output.sections?.some((part) => part.unavailable?.length) && (
                <button onClick={() => void run(() => command('retry'))}>仅重试失败子题</button>
            )}
            {progress?.state==='waiting' && !progress.has_more && job.state==='awaiting_confirmation' && (
              <button onClick={() => void run(() => command(job.output.outline ? 'confirm' : 'confirm-proposal'))}>{job.output.outline ? '确认目录' : '确认提案 · '+job.prompt}</button>
            )}

            <button onClick={() => void run(async()=>{reconnect();await open(job.id,selectionRef.current?.revision);})}>刷新进度</button>
            {job.activity === 'chat' && job.materials_only && (
              <p className="muted small">重新生成和追问仍仅依据资料，不联网，不使用记忆。</p>
            )}
            {job.activity === 'chat' && !job.source && !job.materials_only && (
              <ChatChoice label="重新生成时允许使用记忆" checked={regenerateMemory} onChange={setRegenerateMemory} />
            )}
            {job.activity === 'chat' && !job.source && !job.materials_only && chatWebAvailable && (
              <ChatChoice label="重新生成时允许网页检索" checked={regenerateWeb} onChange={setRegenerateWeb} />
            )}
            {needsReconciliation && <p>重新生成会发起新请求，可能再次产生用量。</p>}
            <button onClick={() => void run(() => start(job))}>重新生成一份</button>
            {job.activity === 'chat' && job.state === 'completed' && job.session_id && (
              <>
                {job.materials_only && (
                  <>
                    <ChatChoice label="本次附上原问题作为背景" checked={questionForFollowup === job.id}
                      onChange={checked => setQuestionForFollowup(checked ? job.id : null)} />
                    <p className="muted small">
                      {questionForFollowup === job.id
                        ? <>将附上「{job.prompt}」</>
                        : '请在追问中写明主题，或选择附上原问题。'}
                    </p>
                    {questionForFollowup === job.id && (
                      <p className="muted small">不带上次的回答和引文，本次会重新查证资料。</p>
                    )}
                  </>
                )}
                <label>
                  继续追问
                  <input value={followup} onChange={(e) => setFollowup(e.target.value)} />
                </label>
                {!job.source && !job.materials_only && <ChatChoice label="本次追问允许使用记忆" checked={followupMemory} onChange={setFollowupMemory} />}
                {!job.source && !job.materials_only && chatWebAvailable && (
                  <ChatChoice label="本次追问允许网页检索" checked={followupWeb} onChange={setFollowupWeb} />
                )}
                {reasoningEfforts.length > 0 && !job.attachment_ids.length && !job.import_id
                  && !job.tools.includes('web')
                  && !(chatWebAvailable && followupWeb && !job.materials_only) && (
                  <ChatReasoningChoice label="追问思考档位" options={reasoningEfforts}
                    value={sessionReasoning(job.session_id)}
                    onChange={choice => { if (job.session_id) rememberReasoning(job.session_id, choice); }} />
                )}
                <button disabled={!followup.trim()} onClick={() => void run(() => start(job, followup))}>
                  提交追问
                </button>
              </>
            )}
            <JobOutput
              key={[job.id, job.revision || 1, job.output.kind, job.output.steps?.length,
                job.output.lines?.length, job.output.chapters?.map(part => part.gap ? 'gap' : 'ready').join(','), job.output.nodes?.length].join('.')}
              update={async () => { await open(job.id); }}
              job={job}
              projectId={projectId}
              objective={snapshot.objective.id}
              session={session}
              run={run}
              latestRevision={latestForJob}
              versionState={versionState}
              onRecheckLatest={() => { void run(async () => { await open(job.id, job.revision || 1); }); }}
              openOnLoad={openAfterLatest === job.id && versionState === 'ready' && (job.revision || 1) >= (latestForJob ?? 0)}
              onOpenLatest={() => {
                setOpenAfterLatest(job.id);
                void run(async () => { await open(job.id); });
              }}
            />
            {job.state === 'awaiting_answer' && progress?.reason === 'clarification_required' && canAnswer && (
              <ClarificationInput key={job.id + '.' + progress.last_seq}
                onAnswer={answer => void run(() => answerClarification(answer))} />
            )}
          </>
        )}
      </fieldset>
      {job && canCancel && (
        <button disabled={canceling} onClick={() => void cancel()}>
          取消任务
        </button>
      )}
    </section>
  );
}
