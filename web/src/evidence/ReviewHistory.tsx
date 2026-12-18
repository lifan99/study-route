import { useCallback, useRef, useState } from 'react';
import { post, message, projectUrl } from '../api/client';
import type { Turn, Snapshot } from '../api/client';
import { DeliveryMark, Sources } from '../study/Feedback';
import { useVisibleReceipt } from '../study/useVisibleReceipt';
import { Icon } from '../ui/Icon';
import { CoverageNote } from './CoverageNote';

export function ReviewRow({
  turn,
  projectId,
  anchor,
  index,
}: {
  turn: Turn;
  projectId: string;
  anchor: string;
  index: number;
}) {
  const container = useRef<HTMLDivElement>(null);
  const [phase, setPhase] = useState<'closed' | 'registering' | 'visible' | 'delivered'>('closed');
  const [error, setError] = useState('');
  const register = useCallback(
    async (delivery: 'uncertain' | 'delivered') => {
      await post(projectUrl(projectId) + '/reviews', {
        source_turn_id: turn.id,
        in_reply_to: anchor,
        delivery,
      });
    },
    [anchor, projectId, turn.id],
  );
  const confirm = useCallback(async () => {
    await register('delivered');
    setPhase('delivered');
  }, [register]);
  const receipt = useVisibleReceipt(container, phase === 'visible', confirm);
  async function reveal() {
    if (phase !== 'closed') return;
    setPhase('registering');
    setError('');
    try {
      await register('uncertain');
      setPhase('visible');
    } catch (e) {
      setPhase('closed');
      setError(message(e));
    }
  }
  const allowed =
    turn.state === 'completed' && (turn.help_kind === 'key_hint' || turn.help_kind === 'uncertain');
  return (
    <li className="protected-row">
      <div className="card-heading">
        <span>
          第 {index + 1} 次作答 · {turn.stage === 'transfer' ? '新情境' : '原情境'}
        </span>
        {allowed && (phase === 'closed' || phase === 'registering') && (
          <button className="quiet" disabled={phase === 'registering'} onClick={reveal}>
            {phase === 'registering' ? '登记中…' : '查看先前提示'}
          </button>
        )}
      </div>
      {turn.state === 'completed' && <CoverageNote coverage={turn.coverage} />}
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {(phase === 'visible' || phase === 'delivered') && (
        <div className="past-hint" ref={container}>
          <p className="verbatim">
            <DeliveryMark />
            {turn.text}
            <DeliveryMark />
          </p>
          <Sources projectId={projectId} sources={turn.citations} />
          {receipt.error && (
            <p role="status">
              回看回执尚未同步。
              <button className="inline-button" onClick={receipt.retry}>
                重新同步
              </button>
            </p>
          )}
        </div>
      )}
    </li>
  );
}

export function ReviewHistory({ snapshot }: { snapshot: Snapshot }) {
  const anchor = snapshot.in_reply_to;
  return (
    <section className="card evidence" aria-label="本轮判定依据">
      <div className="card-heading">
        <h2>
          <Icon name="notes" />
          学习记录
        </h2>
        <button className="quiet" disabled>
          <Icon name="download" size={16} />
          导出
        </button>
      </div>
      <p className="model-note">
        你正在验证一个新情境。查看先前提示会记入本次尝试；目标完成后可回看原话并导出完整记录。
      </p>
      {anchor && (
        <ol className="records">
          {snapshot.turns.map((t, i) => (
            <ReviewRow
              key={anchor + ':' + t.id}
              turn={t}
              projectId={snapshot.project.id}
              anchor={anchor}
              index={i}
            />
          ))}
        </ol>
      )}
    </section>
  );
}
