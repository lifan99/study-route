import { useId, useRef, useState, type MouseEvent, type ReactElement } from 'react';
import { createPortal } from 'react-dom';
import { ApiError, message, request, workspaceFileUrl } from '../api/client';
import type { components } from '../api/generated';
import { SourceLink } from '../materials/SourceLink';
import { Icon } from '../ui/Icon';
import { isMarkdownFile, MarkdownFile } from './MarkdownFile';
import { respondToTool, type ChatRuntimeStatus, type ToolResponse } from './runProgress';

type Schemas = components['schemas'];
type Preview = Schemas['EffectPreview'];
type Answer = Schemas['ToolAnswer'];
type Choice = NonNullable<ToolResponse['choice']>;
type Reply = {kind: 'decision'; choice: Choice} | {kind: 'answer'; answers: Answer[]};
type ToolProgressProps = {
  guide?: HTMLElement | null;
  base: string;
  runId: string;
  status?: ChatRuntimeStatus | null;
  ready: boolean;
  refresh: () => void | Promise<void>;
};

const stepLabels: Record<Schemas['ProgressStep']['status'], string> = {
  pending:'待处理', running:'进行中', completed:'已完成', failed:'未完成', unknown:'结果待核对',
};
const areas = {file:'工作区文件', workspace_memory:'工作区记忆', personal_memory:'个人记忆'};
const operations = {create:'新建', append:'追加', overwrite:'覆盖', delete:'删除'};

export function Plan({plan, stopped, suspended}: {plan: Schemas['PlanProgress']; stopped: boolean; suspended?: boolean}) {
  const done = plan.steps.filter(step => step.status === 'completed').length;
  return <details className="tool-plan" open>
    <summary>{suspended === undefined ? '本轮计划' : '任务计划'} <span aria-live="polite">已完成 {done}/{plan.steps.length} 项</span></summary>
    {plan.reason && <p>调整原因 · {plan.reason}</p>}
    <ol>
      {plan.steps.map(({status, text}, index) => <li key={index} data-state={status}
        aria-current={!suspended && status === 'running' ? 'step' : undefined}>
        <span>{suspended && status === 'running' ? '上次进度'
          : stopped && status === 'pending' ? '未完成' : stepLabels[status]}</span>
        {text}
      </li>)}
    </ol>
  </details>;
}

function Questions({questions, submit}: {questions: Schemas['WaitQuestion'][]; submit: (body: Reply) => void}) {
  const group = useId();
  const [answers, setAnswers] = useState<Answer[]>(() =>
    questions.map(q => ({question_id:q.question_id, option_ids:[], text:''})));
  function update(index: number, patch: Partial<Answer>) {
    setAnswers(previous => previous.map((a, i) => i === index ? {...a, ...patch} : a));
  }
  const answered = answers.every(a => a.option_ids?.length || a.text.trim());
  return <>
    {questions.map((q, index) => {
      const selected = answers[index].option_ids ?? [];
      return <fieldset key={q.question_id}>
        <legend>{q.text}{q.multiple && <small> 可多选</small>}</legend>
        {q.options?.map(option => <label className="tool-option" key={option.option_id}>
          <input type={q.multiple ? 'checkbox' : 'radio'} name={group + index}
            checked={selected.includes(option.option_id)}
            onChange={event => update(index, {option_ids: !q.multiple ? [option.option_id] : event.target.checked
              ? [...selected, option.option_id] : selected.filter(id => id !== option.option_id)})} />
          <span>{option.label}{option.recommendation && <small>推荐理由 · {option.recommendation}</small>}</span>
        </label>)}
        {q.allow_text && <label>补充回答
          <textarea rows={2} maxLength={1000} value={answers[index].text}
            onChange={event => update(index, {text:event.target.value})} />
        </label>}
      </fieldset>;
    })}
    <button type="button" className="primary" disabled={!answered}
      onClick={() => submit({kind:'answer', answers:answers.map(a => ({...a, text:a.text.trim()}))})}>提交回答</button>
  </>;
}

function Decision({preview, submit}: {preview: Preview; submit: (body: Reply, event: MouseEvent) => void}) {
  const diffId = useId();
  const {area, operation, target, diff, content, save_as: alternative} = preview;
  const remove = operation === 'delete';
  const overwrite = operation === 'overwrite';
  const previewFirst = area === 'file' && !remove;
  const [showDiff, setShowDiff] = useState(previewFirst && !!diff);
  const version = preview.expected_version?.match(/(?:^|:)(\d+)$/)?.[1];
  const approve = remove ? '确认删除' : overwrite ? '确认覆盖这一版' : operation === 'append' ? '确认追加' : '确认保存';
  const actions = <div className="tool-actions">
    {alternative && <button type="button" className={previewFirst && overwrite ? 'primary' : 'quiet'}
      onClick={e => submit({kind:'decision', choice:'save_as'}, e)}>另存一份</button>}
    <button type="button" className={remove || (previewFirst && overwrite) ? 'quiet danger' : 'primary'}
      aria-describedby={previewFirst ? diffId + '-operation ' + diffId + '-target' : undefined}
      onClick={e => submit({kind:'decision', choice:'approve'}, e)}>{approve}</button>
    <button type="button" className="quiet" onClick={e => submit({kind:'decision', choice:'reject'}, e)}>
      {remove ? '取消删除' : '取消保存'}
    </button>
  </div>;
  return <>
    <p id={diffId + '-operation'}><strong>{areas[area]} · {operations[operation]}</strong>{version && ' · 当前版本 ' + version}</p>
    <p id={diffId + '-target'} className={previewFirst ? 'verbatim file-target' : 'verbatim'}>{target}</p>
    {alternative && <p>另存为 · {alternative}</p>}
    {!previewFirst && actions}
    {diff && <>
      <button type="button" className="quiet" aria-expanded={showDiff} aria-controls={diffId}
        onClick={() => setShowDiff(!showDiff)}>{showDiff ? '收起差异' : '查看差异'}</button>
      <pre className="verbatim" tabIndex={0} id={diffId} hidden={!showDiff}>{diff}</pre>
    </>}
    {!remove && (area === 'file' || content !== target) && <details open={!diff}>
      <summary>待保存内容</summary>
      <pre tabIndex={0} className="verbatim">{content}</pre>
    </details>}
    {previewFirst && actions}
  </>;
}

// Runtime receipts deliberately retain fewer fields than file management responses.
type Receipt = Pick<Schemas['FileReceipt'], 'effect_id' | 'version'> & {
  area: Preview['area']; operation: Preview['operation']; target?: string; needs_revision?: boolean;
  visible?: boolean; can_open?: boolean;
} & ({area:'file'; file_id?:string} | {area:'personal_memory' | 'workspace_memory'; memory_id:string; duplicate:boolean; can_undo?:boolean});

function isReceipt(data: Record<string, unknown>): data is Receipt {
  const id = data.area === 'file' ? data.file_id : data.memory_id;
  const hidden = data.area === 'file' && data.can_open === false && data.applied === true;
  return typeof data.area === 'string' && Object.hasOwn(areas, data.area)
    && typeof data.operation === 'string' && Object.hasOwn(operations, data.operation)
    && typeof data.effect_id === 'string' && !!data.effect_id && (hidden || (typeof id === 'string' && !!id))
    && typeof data.version === 'number' && Number.isSafeInteger(data.version) && data.version > 0
    && (data.target === undefined || typeof data.target === 'string')
    && (data.area === 'file' || typeof data.duplicate === 'boolean');
}

export type SavedFileReceipt = Extract<Receipt, {area:'file'}>;

export function SavedFile({base, receipt}: {base:string; receipt:SavedFileReceipt}) {
  const {operation, version} = receipt;
  const url = receipt.file_id && receipt.can_open !== false && receipt.visible !== false && operation !== 'delete'
    ? workspaceFileUrl(base, receipt.file_id, version) : null;
  const hidden = receipt.visible === false || (receipt.can_open === false && receipt.visible !== true);
  const title = hidden ? areas.file : receipt.target || areas.file;
  return <div className="tool-receipt" data-saved={!!url && !receipt.needs_revision}>
    <Icon name="file" /><span>{!hidden && receipt.target && areas.file + ' · '}{hidden ? '文件操作已生效，当前不可打开'
      : (operation === 'create' ? '已保存' : '已' + operations[operation]) + ' · ' + title} · 版本 {version}
      {receipt.needs_revision && ' · 来源有变，需要修订'}</span>
    {url && <>
      <SourceLink title={title} href={url}
        preview={isMarkdownFile(title) ? <MarkdownFile key={url} url={url} /> : undefined}>打开</SourceLink>
      <a href={url + '?download=true'} download><Icon name="download" size={14} /> 下载</a>
    </>}
  </div>;
}

export function isOpenSavedFile(data:Record<string, unknown>): data is SavedFileReceipt {
  return data.applied === true && isReceipt(data) && data.area === 'file' &&
    data.can_open === true && data.visible !== false && typeof data.file_id === 'string' && !!data.file_id &&
    data.operation !== 'delete' && !data.needs_revision;
}

function Applied({base, receipt, undo, result, disabled}: {
  base: string; receipt: Receipt; undo: (url: string, id: string) => void; result?: string; disabled: boolean;
}) {
  if (receipt.area === 'file') return <SavedFile base={base} receipt={receipt} />;
  const {area, operation, version, effect_id} = receipt;
  const url = base + '/organizer/memories/' + encodeURIComponent(receipt.memory_id)
    + '?' + new URLSearchParams({version:String(version), effect_id});
  return <div className="tool-receipt">
    <Icon name="notes" /><span>{areas[area]} · {result || (receipt.duplicate
      ? '已记住，无需重复保存' : operation === 'create' ? '已记住' : '已' + operations[operation])}</span>
    {operation === 'create' && !receipt.duplicate && receipt.can_undo !== false && !result &&
      <button type="button" className="quiet" disabled={disabled} onClick={() => undo(url, effect_id)}>撤销</button>}
  </div>;
}

export function ToolProgress({base, runId, status, ready, refresh, guide}: ToolProgressProps): ReactElement | null {
  const heading = useRef<HTMLLegendElement>(null);
  const [problem, setProblem] = useState('');
  const [busy, setBusy] = useState(false);
  const [undone, setUndone] = useState<Record<string,string>>({});
  const sending = useRef(false);
  const lastClick = useRef<{time:number; x:number; y:number} | null>(null);
  const card = status?.phase === 'waiting_input' && status.allowed_actions.includes('tool-response')
    ? status.pending : null;
  const receipts = status?.effects?.filter(isReceipt);
  if (!status?.plan && !card && !receipts?.length && !problem) return null;

  async function perform(send: () => Promise<unknown>) {
    if (sending.current || !ready) return;
    sending.current = true;
    setBusy(true);
    setProblem('');
    try {
      await send();
    } catch (error) {
      setProblem(error instanceof ApiError && error.status === 409
        ? '操作已过期，请核对最新状态。' : message(error));
    } finally {
      // Re-read the live state even on a lost response. Never replay an approval.
      try { await refresh(); } catch (error) { setProblem(message(error)); }
      sending.current = false;
      setBusy(false);
    }
  }
  function submit(response: Reply, event?: MouseEvent) {
    if (!card || response.kind !== card.kind) return;
    if (event?.detail) {
      // Replacing a card can reset the browser's click count. A second click
      // at the same point must not sign the next command. Keyboard detail is 0.
      const previous = lastClick.current;
      const {clientX:x, clientY:y} = event;
      const time = Date.now();
      if (event.detail > 1 || (previous && time - previous.time < 500 &&
        Math.hypot(x - previous.x, y - previous.y) <= 4)) return;
      lastClick.current = {time, x, y};
    }
    void perform(() => respondToTool(base, runId, {
      ...response, command_id:crypto.randomUUID(), wait_id:card.wait_id, expected_revision:card.expected_revision,
    }));
  }
  function undo(url: string, id: string) {
    void perform(async () => {
      try {
        await request<void>(url, {method:'DELETE'});
        setUndone(old => ({...old, [id]:'已撤销'}));
      } catch (error) {
        if (!(error instanceof ApiError) || ![404,409].includes(error.status)) throw error;
        setUndone(old => ({...old, [id]:'记录已变更或移除，无法撤销'}));
      }
    });
  }

  function reveal() {
    heading.current?.focus({preventScroll:true});
    heading.current?.scrollIntoView({block:'start'});
  }
  return <section className="tool-progress" aria-label="任务进度与操作" aria-busy={busy}>
    {status?.plan && <Plan plan={status.plan} stopped={!['queued','running','waiting_input'].includes(status.phase)} />}
    {problem && <p role="alert" className="error">{problem}</p>}
    {card && <fieldset key={card.wait_id + ':' + card.expected_revision} disabled={busy || !ready} className="tool-card">
      <legend ref={heading} tabIndex={-1}>{card.kind === 'answer' ? '请补充信息' : card.preview?.kind === 'confirm' ? '请确认变更' : '保存预览'}</legend>
      {/* Only the verified card owns its jump link. No second copy of the wait or its actions. */}
      {guide && ready && !busy && (card.kind === 'answer' ? card.questions?.length : card.preview) ? createPortal(
        <button type="button" className="task-jump" onClick={reveal}>
          <Icon name={card.kind === 'answer' ? 'chat' : 'file'} size={17} />
          {card.kind === 'answer' ? '需要补充信息' : card.preview?.area === 'file' ? '有文件变更待确认' : '有记忆变更待确认'}
          <strong>{card.kind === 'answer' ? '回答问题' : '查看变更'}<Icon name="up" size={16} /></strong>
        </button>, guide) : null}
      {card.kind === 'answer' && card.questions && <Questions questions={card.questions} submit={submit} />}
      {card.kind === 'decision' && card.preview && <Decision preview={card.preview} submit={submit} />}
    </fieldset>}
    {receipts?.map(receipt => <Applied key={receipt.effect_id} base={base} receipt={receipt}
      undo={undo} result={undone[receipt.effect_id]} disabled={busy || !ready} />)}
  </section>;
}
