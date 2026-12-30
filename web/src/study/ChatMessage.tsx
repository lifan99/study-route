import { useEffect, useState } from 'react';
import { SourceLink } from '../materials/SourceLink';
import { editionUrl, message, post, projectUrl } from '../api/client';
import type { Citation } from '../api/client';
import { MarkdownBody } from '../ui/MarkdownBody';
import { ChatRetrieval, type RetrievalTrace } from './ChatRetrieval';
import { ChatFileSources, ChatWebSources, type ChatFileSource, type ChatWebSource } from './ChatWebSources';
import { Sources } from './Feedback';
import { RunStatus } from './RunStatus';
import { SavedFile, ToolProgress, type SavedFileReceipt } from './ToolProgress';
import { runLabel, runUrl, type ChatRuntimeStatus, type RunState } from './runProgress';
import { useRunProgress } from './useRunProgress';

export type SavedChat = {
  task_id?:string | null; current_turn_id?:string | null;
  id: string; request_id: string; prompt: string; state: RunState; text: string | null;
  chat_runtime?: ChatRuntimeStatus | null; file_sources?: ChatFileSource[];
  visual_sources?: {material_id: string; version: string; page: number}[];
  sources: Citation[]; web_sources: ChatWebSource[]; notice: string;
  clarifications: {question: string; answer: string}[];
  editions: Record<string, string>; engine: number; can_link: boolean;
  learning_handoff?: {mode: 'resume' | 'new'; goal: string; path_name: string; path_id: string; receipt?: string};
  retrieval?: RetrievalTrace; reason?: string | null;
};

// No question, file name or answer goes into the persisted event position.
function interactionVersion(status?: ChatRuntimeStatus | null) {
  return JSON.stringify([
    status?.pending?.wait_id, status?.pending?.expected_revision, status?.plan?.revision,
    status?.effects?.map(effect => [effect.effect_id, !!effect.target, effect.can_open]),
  ]);
}

export function ChatMessage({project, item, refresh, learnHref, handoffHref, isOrigin, taskSettled, deliveredFiles, materialCheck}: {
  materialCheck?: {prepare?: () => void};
  taskSettled?: boolean; deliveredFiles?: SavedFileReceipt[];
  handoffHref?: string; isOrigin: boolean; learnHref: string; project: string; item: SavedChat; refresh: (id: string) => Promise<boolean>;
}) {
  const base = projectUrl(project);
  // Current task controls live only in the session queue, including when the
  // original message is on a different history page or belongs to an old turn.
  const terminal = !!item.task_id || ['completed', 'canceled', 'partial'].includes(item.state);
  const {page, events, error, reconnect} = useRunProgress(base, 'activity', terminal ? null : item.id);
  const [problem, setProblem] = useState('');
  const [historyError, setHistoryError] = useState('');
  const [historyAttempt, setHistoryAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const [answer, setAnswer] = useState('');
  const controls = item.task_id ? null : terminal ? item.chat_runtime : page?.chat_runtime;
  const pending = controls?.pending;
  // Revocation can remove a card without adding an event. Re-read the history projection too.
  const version = interactionVersion(controls);
  // The first history and task reads can straddle completion. Refresh only
  // the affected row, even if the final queue snapshot never changes again.
  const stale = taskSettled && ['running','queued','waiting','interrupted'].includes(item.state);
  const revision = stale ? 'settled' : page && !page.has_more ? page.last_seq + ':' + version : null;
  const synced = terminal || (!historyError && revision !== null && version === interactionVersion(item.chat_runtime));
  useEffect(() => {
    if (revision === null) return;
    // The final page stops polling. Retry only the history GET, even after a decision.
    let current = true;
    void refresh(item.id).then(
      () => { if (current) setHistoryError(''); },
      e => { if (current) setHistoryError(message(e)); },
    );
    return () => { current = false; };
  }, [item.id, refresh, revision, historyAttempt]);

  const unknown = controls?.phase === 'reconciliation_required'
    || page?.reason === 'external_result_unknown' || page?.reason === 'capability_changed';
  const ready = !!page && !page.has_more && !error && !busy;
  const waiting = ready && !pending && page.state === 'waiting' && page.reason === 'clarification_required'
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
  const noCitation = materialCheck && item.state === 'completed' && item.engine === 2
    && item.text && !item.notice && !item.reason && Object.keys(item.editions).length > 0
    && item.sources?.length === 0 && item.web_sources?.length === 0 && !item.file_sources?.length
    && !item.visual_sources?.length && !deliveredFiles?.length && !item.chat_runtime?.effects?.length;
  return <article className="card chat-message" id={'chat-message-' + item.id} tabIndex={-1}>
    {isOrigin && <small>从学习返回的位置</small>}
    <h3 className="verbatim">{item.prompt}</h3>
    {(synced || !item.chat_runtime) && item.clarifications.length > 0 &&
      <details className="chat-supplements" open={!item.text}>
        <summary>本轮补充 · {item.clarifications.length} 次</summary>
        {item.clarifications.map((c, i) => <div key={i}>
          {c.question && <p>{c.question}</p>}<p>我的补充 · {c.answer}</p>
        </div>)}
      </details>}
    {item.notice && <p>{item.notice}</p>}
    {item.text && (item.reason === 'unverified_evidence'
      ? <aside aria-label="核验提示"><p>{item.text}</p></aside>
      : <MarkdownBody className="chat-answer" text={item.text} />)}
    {noCitation && <small className="chat-material-check">
      <span>这条回答未附资料引文。</span>
      {materialCheck.prepare && !item.clarifications.length &&
        <button type="button" className="quiet" onClick={materialCheck.prepare}>填入原问题，按当前资料核对</button>}
    </small>}
    {!!deliveredFiles?.length && <section className="tool-progress" aria-label="已保存文件">
      {deliveredFiles.map(receipt => <SavedFile key={receipt.effect_id} base={base} receipt={receipt} />)}
    </section>}
    {item.learning_handoff && handoffHref && <aside aria-label="学习建议">
      <strong>{item.learning_handoff.mode === 'resume' ? '继续待答会话' : '在已有路径开始新一轮'}</strong>
      <p>{item.learning_handoff.path_name} · {item.learning_handoff.goal}</p>
      <a href={handoffHref}>查看学习建议</a>
    </aside>}
    {historyError && revision !== null && <p className="error" role="alert">
      {historyError} <button type="button" onClick={() => setHistoryAttempt(n => n + 1)}>重试读取本轮</button>
    </p>}
    <ToolProgress base={base} runId={item.id} status={synced ? controls : null} ready={terminal || (ready && synced)}
      refresh={async () => { if (terminal) await refresh(item.id); else reconnect(); }} />
    <Sources projectId={project} turnId={item.id} sources={item.sources} returnLabel="返回对话" showOriginal />
    {item.visual_sources?.map((ref, i) => <SourceLink key={i} returnLabel="返回对话" title={'图像解读 · 第 ' + ref.page + ' 页'}
      href={editionUrl(project, ref) + '/pages/' + ref.page + '/image?turn_id=' + encodeURIComponent(item.id)}>
      图像解读 · 第 {ref.page} 页
    </SourceLink>)}
    <ChatWebSources sources={item.web_sources} />
    <ChatFileSources base={base} sources={item.file_sources} returnLabel="返回对话" />
    <ChatRetrieval turnId={item.id} project={project} trace={item.retrieval} state={item.state} reason={item.reason}
      editions={item.editions} onOpen={() => refresh(item.id)} />
    {page ? <RunStatus page={page} events={events} error={error}
      stateText={unknown ? '结果待核对，系统不会自动重发' : undefined} />
      : !item.task_id && <small>{error || runLabel(item.state,item.reason)}</small>}
    {waiting && !item.notice && <label>补充说明
      <input maxLength={2000} value={answer} onChange={e => setAnswer(e.target.value)} />
      <button disabled={!answer.trim()} onClick={() => void command('answer')}>继续本次问答</button>
    </label>}
    {retry && <button onClick={() => void command('retry')}>从已存步骤恢复</button>}
    {cancel && <button className="quiet" onClick={() => void command('cancel')}>停止本轮</button>}
    <a className="quiet" href={learnHref}>从这条消息去学习</a>
    {problem && <p role="alert">{problem}</p>}
  </article>;
}
