import type { Citation } from '../api/client';
import { Sources } from './Feedback';
import type { RunState } from './runProgress';

type Step = {
  kind: 'initial' | 'followup' | 'reused';
  status: 'reused' | 'found' | 'empty' | 'repeated' | 'running' | 'failed' | 'unfinished';
  attempts: number;
  sources: Citation[];
};

export type RetrievalTrace = {
  status: 'recorded' | 'unrecorded' | 'unavailable' | 'version_changed';
  steps: Step[];
};

const stepLabels: Record<Step['kind'], string> = {
  initial: '首查', followup: '补查', reused: '复用已有出处',
};
const stepStates: Record<Step['status'], string> = {
  reused: '未重新检索', found: '找到资料', empty: '没有找到资料', repeated: '没有新增出处',
  running: '正在检索', failed: '检索失败', unfinished: '未完成',
};

function answerNotice(reason?: string | null) {
  if (reason === 'missing_evidence') return '未取得足够依据作答。';
  if (reason === 'uncited_answer' || reason === 'unverified_evidence') return '回答的引句或结论未通过原文核对。';
  if (reason === 'model_output_invalid' || reason === 'verification_incomplete') {
    return '模型返回无效或核对未完成；这不等于没找到资料。';
  }
  return '';
}

export function ChatRetrieval({project, trace, state, reason, editions, onOpen, turnId}: {
  turnId?: string;
  project: string; trace?: RetrievalTrace; state: RunState; reason?: string | null;
  editions: Record<string, string>; onOpen: () => void;
}) {
  const status = trace?.status ?? 'unrecorded';
  const steps = trace?.steps ?? [];
  const pending = state === 'queued' || state === 'running' || state === 'waiting';
  const note = answerNotice(reason);
  return <details className="chat-retrieval" onToggle={event => { if (event.currentTarget.open) onOpen(); }}>
    <summary>查证过程</summary>
    {status === 'unrecorded' && <p>无过程记录，无法判断是否检索。</p>}
    {status === 'unavailable' && <p>原出处当前不可查看。</p>}
    {status === 'version_changed' && <>
      <p>原版本已更换，不用新版代替。</p>
      <ul>{Object.values(editions).map((version, i) =>
        <li key={i}>原资料版本：<code>{version}</code></li>)}</ul>
    </>}
    {status === 'recorded' && !steps.length &&
      <p>{pending ? '截至目前还未检索资料。' : '本轮没有检索资料。'}</p>}
    {status === 'recorded' && steps.length > 0 && <>
      <p>这里显示检索找到的出处；回答采用的引用列在正文下方。</p>
      <ol>
        {steps.map((step, index) => <li key={index}>
          <strong>{stepLabels[step.kind]}</strong> · {stepStates[step.status]}
          {step.attempts > 1 && <small>（执行 {step.attempts} 次）</small>}
          <Sources projectId={project} turnId={turnId} sources={step.sources} />
        </li>)}
      </ol>
    </>}
    {status === 'recorded' && note && <p>{note}</p>}
  </details>;
}
