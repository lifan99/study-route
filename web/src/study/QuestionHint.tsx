import { useCallback, useRef, useState } from 'react';
import { message, post, projectUrl } from '../api/client';
import type { Citation, Material } from '../api/client';
import { DeliveryMark, Sources } from './Feedback';
import { useVisibleReceipt } from './useVisibleReceipt';

export function QuestionHint({project, objective, question, session, path, materials}: {
  project: string; objective: string; question: string; session: string; path: string; materials: Material[];
}) {
  const [hint, setHint] = useState<{id: string; text: string; sources: Citation[]} | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const base = projectUrl(project);
  const id = hint?.id;
  const confirm = useCallback(async () => {
    if (id) await post(base + '/lessons/' + id + '/display', {delivery: 'delivered'});
  }, [base, id]);
  const receipt = useVisibleReceipt(ref, !!hint, confirm);
  async function reveal() {
    setBusy(true);
    setError('');
    try {
      setHint(await post(base + '/question-hints', {
        objective_id: objective, question_id: question, session_id: session, path_id: path,
        material_ids: materials.map(m => m.id), editions: Object.fromEntries(materials.map(m => [m.id, m.version])),
      }));
    } catch (e) { setError(message(e)); }
    finally { setBusy(false); }
  }
  return <aside aria-label="原题提示">
    {hint ? <div ref={ref}><p><DeliveryMark />{hint.text}<DeliveryMark /></p>
      <Sources projectId={project} sources={hint.sources} />
      {receipt.error && <button type="button" onClick={receipt.retry}>重试提示送达回执</button>}
    </div> : <button type="button" disabled={busy} onClick={() => void reveal()}>
      {busy ? '正在读取提示…' : '查看原题提示'}</button>}
    {error && <p role="alert">{error}</p>}
  </aside>;
}
