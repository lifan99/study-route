import { useState } from 'react';
import { projectUrl, workspaceFileUrl, type Citation } from '../api/client';
import { SourceLink } from '../materials/SourceLink';
import { ChatWebSources, type ChatFileSource, type ChatWebSource } from './ChatWebSources';
import { Sources } from './Feedback';
import type { RunState } from './runProgress';

type Step = {
  kind: 'initial' | 'followup' | 'reused' | 'read';
  status: 'reused' | 'found' | 'empty' | 'repeated' | 'running' | 'failed' | 'unfinished';
  attempts: number;
  sources: Citation[];
};

export type RetrievalTrace = {
  status: 'recorded' | 'unrecorded' | 'unavailable' | 'version_changed';
  steps: Step[];
  web_sources?: ChatWebSource[];
  file_sources?: Omit<ChatFileSource, 'quote' | 'citation_index'>[];
};

const stepLabels: Record<Step['kind'], string> = {
  initial: '首查', followup: '补查', reused: '复用已有出处', read: '直接读取',
};
const stepStates: Record<Step['status'], string> = {
  reused: '未重新检索', found: '找到资料', empty: '没有找到资料', repeated: '没有新增出处',
  running: '正在检索', failed: '检索失败', unfinished: '未完成',
};

function answerNotice(reason?: string | null) {
  if (reason === 'missing_evidence') return '未取得足够依据作答。';
  if (reason === 'uncited_answer') return '回答的引句或结论未通过原文核对。';
  if (reason === 'model_output_invalid' || reason === 'verification_incomplete') {
    return '模型返回无效或核对未完成；这不等于没找到资料。';
  }
  return '';
}

export function ChatRetrieval({project, trace, state, reason, editions, onOpen, turnId}: {
  turnId?: string;
  project: string; trace?: RetrievalTrace; state: RunState; reason?: string | null;
  editions: Record<string, string>; onOpen: () => Promise<boolean | undefined>;
}) {
  const [check, setCheck] = useState<{phase: 'pending' | 'failed' | 'ready'}>();
  async function toggle() {
    if (check) {
      setCheck(undefined);
      return;
    }
    // A close or a newer open invalidates this request, including a late success.
    const pending = {phase: 'pending'} as const;
    setCheck(pending);
    const fresh = await onOpen().catch(() => false);
    setCheck(current => current === pending ? {phase: fresh ? 'ready' : 'failed'} : current);
  }
  const status = trace?.status ?? 'unrecorded';
  const steps = trace?.steps ?? [];
  const files = trace?.file_sources ?? [];
  const found = steps.some(step => step.sources.length > 0) || files.length > 0 || !!trace?.web_sources?.length;
  const hasRecord = steps.length > 0 || found;
  const pending = state === 'queued' || state === 'running' || state === 'waiting';
  const note = answerNotice(reason);
  return <details className="chat-retrieval" open={!!check}>
    <summary onClick={event => { event.preventDefault(); void toggle(); }}>查证过程</summary>
    {check?.phase === 'pending' && <p role="status">正在核对出处…</p>}
    {check?.phase === 'failed' && <p role="alert">暂时无法核对出处，请重新展开后再试。</p>}
    {check?.phase === 'ready' && <>
      {status === 'unrecorded' && <p>无过程记录，无法判断是否检索。</p>}
      {status === 'unavailable' && <p>原出处当前不可查看。</p>}
      {status === 'version_changed' && <>
        <p>原版本已更换，不用新版代替。</p>
        <ul>{Object.values(editions).map((version, i) =>
          <li key={i}>原资料版本：<code>{version}</code></li>)}</ul>
      </>}
      {status === 'recorded' && !hasRecord &&
        <p>{pending ? '截至目前还未检索资料。' : '本轮没有检索资料。'}</p>}
      {status === 'recorded' && hasRecord && <>
        {found && <p>{reason === 'unverified_evidence' ? '已查到以下资料。可打开原文自行核对。'
          : '这里显示检索找到的出处。回答采用的引用列在正文下方。'}</p>}
        {steps.length > 0 && <ol>
          {steps.map((step, index) => <li key={index}>
            <strong>{stepLabels[step.kind]}</strong> · {stepStates[step.status]}
            {step.attempts > 1 && <small>（执行 {step.attempts} 次）</small>}
            <Sources projectId={project} turnId={turnId} sources={step.sources} returnLabel="返回对话" />
          </li>)}
        </ol>}
        <ChatWebSources sources={trace?.web_sources} />
        {files.length > 0 && <ul className="sources" aria-label="已读工作区文件">
          {files.map(file => <li key={[file.file_id, file.version, file.offset].join('-')}>
            <SourceLink returnLabel="返回对话" title={file.path} href={workspaceFileUrl(projectUrl(project), file.file_id, file.version)}>
              {file.path} · 版本 {file.version} · 字符 {file.offset}
            </SourceLink>
          </li>)}
        </ul>}
      </>}
      {status === 'recorded' && note && <p>{note}</p>}
    </>}
  </details>;
}
