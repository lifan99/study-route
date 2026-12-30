import { useState } from 'react';
import type { Snapshot, Turn } from '../api/client';
import { Icon } from '../ui/Icon';
import { MarkdownBody } from '../ui/MarkdownBody';
import { CoverageNote } from './CoverageNote';
import { ReviewHistory } from './ReviewHistory';
import { goalComplete, visibleRecord } from './visibleRecord';
import { Sources } from '../study/Feedback';

const statuses: Record<string, string> = {
  independent: '独立解释',
  assisted: '提示后解释',
  unconfirmed: '待确认',
};
const reasons: Record<string, string> = {
  no_key_help: '答前没有记录到关键帮助',
  key_hint_delivered: '答前展示了关键提示',
  hint_delivery_uncertain: '关键提示的展示状态不确定',
  insufficient_explanation: '现有解释还不足以判定',
  unknown: '解释仍待判读',
  situation_delivery_uncertain: '换情境要求是否在回答前展示仍不确定',
  assessment_uncertain: '材料或解释依据不足，保留原话待确认',
};
const actions: Record<string, string> = {
  complete_goal: '本目标完成',
  verify_in_new_situation: '换个情境验证',
  ask_for_explanation: '继续解释',
};
export function EvidencePane({ snapshot }: { snapshot: Snapshot }) {
  const [expanded, setExpanded] = useState<string | null>(null);

  const selected = snapshot.turns.find(turn => turn.id === expanded);
  const complete = goalComplete(snapshot);
  if (snapshot.stage === 'transfer' && !complete) return <ReviewHistory snapshot={snapshot} />;
  function download() {
    const url = URL.createObjectURL(
      new Blob([JSON.stringify(visibleRecord(snapshot), null, 2)], { type: 'application/json' }),
    );
    const a = document.createElement('a');
    a.href = url;
    a.download = snapshot.project.title + '-学习记录.json';
    a.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function help(turn: Turn) {
    return (turn.key_hint_ids || []).map((id) => {
      const from = snapshot.turns.find((t) => t.id === id);
      return (
        from ? (
          <div className="past-hint" key={id}>
            <MarkdownBody text={from.text} />
            <Sources projectId={snapshot.project.id} sources={from.citations || []} />
          </div>
        ) : <p key={id}>学习活动帮助 · 记录 {id}</p>
      );
    });
  }
  return (
    <section className="card evidence" aria-label="本轮判定依据">
      <div className="card-heading">
        <h2>
          <Icon name="notes" />
          学习记录
        </h2>
        <button className="quiet" onClick={download} disabled={!snapshot.turns.length}>
          <Icon name="download" size={16} />
          导出
        </button>
      </div>
      {snapshot.turns.length === 0 && (
        <p className="empty">完成一次辅导后，可在这里核对自己的原话、答前提示和判定依据。</p>
      )}
      <div className="record-browser">
        <ol className="records">
          {snapshot.turns.map((t, i) => (
            <li key={t.id}>
              <button
                className="record-toggle"
                aria-expanded={expanded === t.id}
                onClick={() => setExpanded(expanded === t.id ? null : t.id)}
              >
                <span className="record-summary">
                  <small>
                    第 {i + 1} 次 · {t.stage === 'transfer' ? '新情境' : '原情境'}
                  </small>
                  <strong>{t.answer}</strong>
                </span>
                <span className={'chip ' + (t.status || '')}>
                  {t.state === 'failed'
                    ? '回复失败'
                    : t.state === 'running'
                      ? '处理中'
                      : statuses[t.status || ''] || '待判读'}
                </span>
              </button>
            </li>
          ))}
        </ol>
        {selected && (
          <div className="record-detail">
            <h3>当时的问题</h3>
            <p>{selected.prompt}</p>
            <h3>我的原话</h3>
            <p className="verbatim">{selected.answer}</p>
            {selected.state === 'completed' ? (
              <>
                <h3>作答前的关键提示</h3>
                {selected.key_hint_ids?.length ? help(selected) : <p>本次尝试没有记录到答前关键提示。</p>}
                {selected.score&&<p>本题结果 · {{correct:'答对',incorrect:'答错',unconfirmed:'待确认'}[selected.score]}</p>}
                <h3>判定依据</h3>
                <CoverageNote coverage={selected.coverage} />
                {selected.evidence_quote && <blockquote>{selected.evidence_quote}</blockquote>}
                <p>{reasons[selected.reason || ''] || '系统保留本次解释供回看。'}</p>
                {complete && selected.support?.length > 0 && (
                  <>
                    <h3>判读参考材料</h3>
                    <Sources projectId={snapshot.project.id} sources={selected.support} />
                  </>
                )}
                <h3>作答后的回复</h3>
                <MarkdownBody text={selected.text} />
                <Sources projectId={snapshot.project.id} sources={selected.citations || []} />
                {selected.next_action && (
                  <p className="next-action">
                    下一步 · {actions[selected.next_action] || selected.next_action}
                  </p>
                )}
              </>
            ) : (
              <p className="model-note">
                {selected.state === 'failed'
                  ? '已保留这次作答，助教回复未完成。'
                  : '这次作答正在处理中。'}
              </p>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
