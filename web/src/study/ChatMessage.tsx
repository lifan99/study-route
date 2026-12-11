import { useEffect, useState } from 'react';
import { SourceLink } from '../materials/SourceLink';
import { editionUrl, message, post, projectUrl } from '../api/client';
import type { Citation } from '../api/client';
import { ChatRetrieval, type RetrievalTrace } from './ChatRetrieval';
import { ChatWebSources, type ChatWebSource } from './ChatWebSources';
import { Sources } from './Feedback';
import { RunStatus } from './RunStatus';
import { runStates, runUrl, type RunState } from './runProgress';
import { useRunProgress } from './useRunProgress';

export type SavedChat = {
  id: string; request_id: string; prompt: string; state: RunState; text: string | null;
  visual_sources?: {material_id: string; version: string; page: number}[];
  sources: Citation[]; web_sources: ChatWebSource[]; notice: string;
  clarifications: {question: string; answer: string}[];
  editions: Record<string, string>; engine: number; can_link: boolean;
  learning_handoff?: {mode: 'resume' | 'new'; goal: string; path_name: string; path_id: string};
  retrieval?: RetrievalTrace; reason?: string | null;
};

export function ChatMessage({project, item, refresh, learnHref, handoffHref, isOrigin}: {
  handoffHref?: string; isOrigin: boolean; learnHref: string; project: string; item: SavedChat; refresh: (id: string) => Promise<void>;
}) {
  const base = projectUrl(project);
  const terminal = ['completed', 'canceled', 'partial'].includes(item.state);
  const {page, events, error, reconnect} = useRunProgress(base, 'activity', terminal ? null : item.id);
  const [problem, setProblem] = useState('');
  const [busy, setBusy] = useState(false);
  const [answer, setAnswer] = useState('');
  const revision = page && !page.has_more ? page.last_seq : null;
  useEffect(() => {
    if (revision !== null) void refresh(item.id).catch(e => setProblem(message(e)));
  }, [item.id, refresh, revision]);

  const controls = page?.chat_runtime;
  const unknown = controls?.phase === 'reconciliation_required'
    || page?.reason === 'external_result_unknown' || page?.reason === 'capability_changed';
  const ready = !!page && !page.has_more && !error && !busy;
  const waiting = ready && page.state === 'waiting' && page.reason === 'clarification_required'
    && (!controls || controls.allowed_actions.includes('answer'));
  const cancel = ready && (controls ? controls.allowed_actions.includes('cancel')
    : ['running', 'queued', 'waiting', 'interrupted'].includes(page.state));
  const retry = ready && (controls ? controls.allowed_actions.includes('retry')
    : !unknown && ['failed', 'queued', 'interrupted'].includes(page.state)
      && !['budget_exhausted', 'missing_evidence'].includes(page.reason ?? ''));
  async function command(action: 'cancel' | 'answer' | 'retry') {
    if (!ready) return;
    setBusy(true);
    setProblem('');
    try {
      const url = runUrl(base, 'activity', item.id) + '/' + action;
      await post(action === 'retry' ? url + '?after=' + page.last_seq : url,
        action === 'answer' ? {answer: answer.trim(), after: page.last_seq} : {});
      setAnswer('');
    } catch (e) {
      setProblem(message(e));
    } finally {
      reconnect();
      try { await refresh(item.id); } catch (e) { setProblem(message(e)); }
      setBusy(false);
    }
  }
  return <article className="card chat-message" id={'chat-message-' + item.id} tabIndex={-1}>
    {isOrigin && <small>从学习返回的位置</small>}
    <h3 className="verbatim">{item.prompt}</h3>
    {item.clarifications.map((c, i) => <div key={i}>
      {c.question && <p>{c.question}</p>}<p>我的补充 · {c.answer}</p>
    </div>)}
    {item.notice && <p>{item.notice}</p>}
    {item.text && <p className="verbatim">{item.text}</p>}
    {item.learning_handoff && handoffHref && <aside aria-label="学习建议">
      <strong>{item.learning_handoff.mode === 'resume' ? '继续待答会话' : '在已有路径开始新一轮'}</strong>
      <p>{item.learning_handoff.path_name} · {item.learning_handoff.goal}</p>
      <a href={handoffHref}>查看学习建议</a>
    </aside>}
    <Sources projectId={project} turnId={item.id} sources={item.sources} />
    {item.visual_sources?.map((ref, i) => <SourceLink key={i} title={'图像解读 · 第 ' + ref.page + ' 页'}
      href={editionUrl(project, ref) + '/pages/' + ref.page + '/image?turn_id=' + encodeURIComponent(item.id)}>
      图像解读 · 第 {ref.page} 页
    </SourceLink>)}
    <ChatWebSources sources={item.web_sources} />
    <ChatRetrieval turnId={item.id} project={project} trace={item.retrieval} state={item.state} reason={item.reason}
      editions={item.editions} onOpen={() => void refresh(item.id).catch(e => setProblem(message(e)))} />
    {page ? <RunStatus page={page} events={events} error={error}
      stateText={unknown ? '结果待核对，系统不会自动重发' : undefined} />
      : <small>{error || runStates[item.state]}</small>}
    {waiting && !item.notice && <label>补充说明
      <input maxLength={2000} value={answer} onChange={e => setAnswer(e.target.value)} />
      <button disabled={!answer.trim()} onClick={() => void command('answer')}>继续本次问答</button>
    </label>}
    {retry && <button onClick={() => void command('retry')}>从已存步骤恢复</button>}
    {cancel && <button onClick={() => void command('cancel')}>停止本轮</button>}
    <a className="quiet" href={learnHref}>从这条消息去学习</a>
    {problem && <p role="alert">{problem}</p>}
  </article>;
}
