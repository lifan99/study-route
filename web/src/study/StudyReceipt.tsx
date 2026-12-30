import {useEffect, useState} from 'react';
import { MarkdownBody } from '../ui/MarkdownBody';
import {message, post, request} from '../api/client';
import type {components} from '../api/generated';
import {RunStatus} from './RunStatus';
import {runUrl, type RunPage} from './runProgress';
import {useRunProgress} from './useRunProgress';

type Identity = {objective_id: string; question_id: string; path_id?: string | null;
  session_id?: string | null; in_reply_to?: string | null; submission_id?: string | null};

export function currentStudy(endpoint: string, identity: Identity) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(identity)) if (value != null) query.set(key, value);
  return request<RunPage | null>(endpoint + '/runs/study?' + query);
}

export function StudyReceipt({endpoint, id, onAgain, continueLabel = '再答一次'}: {endpoint: string; id: string; onAgain?: () => void; continueLabel?: string}) {
  const {page, events, error, reconnect} = useRunProgress(endpoint, 'study', id);
  const [record, setRecord] = useState<components['schemas']['AttemptReview'] | null>(null);
  const [failure, setFailure] = useState('');
  const [busy, setBusy] = useState(false);
  const url = runUrl(endpoint, 'study', id);
  useEffect(() => {
    const controller = new AbortController();
    request<components['schemas']['AttemptReview']>(url + '/attempt', {signal: controller.signal})
      .then(r => {if (!controller.signal.aborted) setRecord(r);})
      .catch(e => {if (!controller.signal.aborted) setFailure(message(e));});
    return () => controller.abort();
  }, [url, page?.last_seq]);
  async function command(action: 'retry' | 'cancel') {
    if (busy || !page?.allowed_actions?.includes(action)) return;
    setBusy(true);
    try { await post(url + '/' + action + (action === 'retry' ? '?after=' + page.last_seq : ''), {}); reconnect(); }
    catch (e) { setFailure(message(e)); }
    finally { setBusy(false); }
  }
  return <section className="card" aria-label="原作答和反馈">
    {record && <><h3>{record.prompt}</h3>
      {Object.entries(record.options).map(([key, value]) => <p key={key}>{key} · {value}</p>)}
      <p>我的作答</p><p className="verbatim">{record.answer}</p>
      {record.feedback && <MarkdownBody text={record.feedback} />}
      {record.feedback_protected && <p>这条回复可能含关键提示，请在答题页按需查看。</p>}</>}
    <RunStatus page={page} events={events} error={failure || error} />
    {page?.allowed_actions?.includes('cancel') && <button disabled={busy} onClick={() => void command('cancel')}>停止本轮</button>}
    {page?.allowed_actions?.includes('retry') && <button disabled={busy} onClick={() => void command('retry')}>恢复原回合</button>}
    {onAgain && (page?.state === 'completed' || page?.state === 'canceled') && <button onClick={onAgain}>{continueLabel}</button>}
  </section>;
}
