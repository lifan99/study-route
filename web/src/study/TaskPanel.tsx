import { useEffect, useRef, useState } from 'react';
import { message, projectUrl, type ChatRecipientStatus, type TaskCommand, type TaskView } from '../api/client';
import type { components } from '../api/generated';
import { chatLink, studyLink } from '../learning/navigation';
import { isOpenSavedFile, Plan, ToolProgress, type SavedFileReceipt } from './ToolProgress';
import { TaskBudget, TaskOptions } from './TaskOptions';
import { runReasons, taskState } from './runProgress';
import { useRunProgress } from './useRunProgress';

type Step = components['schemas']['ProgressStep'];
export type TaskPanelProps = {
  guide?: HTMLElement | null;
  items:TaskView[];
  completedTurns:ReadonlyMap<string,CompletedTurn>;
  onCommand:(cmd:TaskCommand)=>Promise<void>;
  project:string; session:string; recipient?:ChatRecipientStatus; unverified?:boolean;
  refresh:()=>Promise<void>; pending:TaskCommand[]; forget:(id:string)=>void;
  expanded?:boolean; onExpandedChange?:(value:boolean)=>void;
};

const changes: Record<string,string> = {
  recipient:'接收方', route:'模型线路', selection:'资料库', files:'工作区文件', web:'网页授权',
  vision:'图像授权', private_inputs:'私有内容', limits:'任务限额', budget:'剩余额度', egress:'外发权限',
};
const operations: Record<string,string> = {
  plan:'判断下一步', decide:'判断下一步', answer:'组织答复', verify:'核验依据', read:'读取',
  search:'本地搜索', external:'外部调用', write:'写入', effect:'变更操作', interaction:'等待交互',
};
const states: Record<string,string> = {completed:'已执行', prepared:'待确认', running:'执行中',
  failed:'未完成', canceled:'已取消', unknown:'待核对', reserved:'已预留'};
const commandLabels = {explain:'解释',clarify:'澄清',pause:'暂停',resume:'继续',prioritize:'插队',amend:'修改目标',cancel:'取消'};

function isStep(item:Record<string,unknown>): item is Step {
  return typeof item.text === 'string' && ['pending','running','completed','failed','unknown'].includes(String(item.status));
}

function Results({task,project,session}: {task:TaskView; project:string; session:string}) {
  return task.results.map((r,i) => {
    if (r.can_open !== true || typeof r.turn_id !== 'string') return null;
    if (r.kind === 'answer') return <a key={i} href={chatLink(project,session,r.turn_id)}>查看答复</a>;
    const handoff = r.learning_handoff as {path_id?:string;receipt?:string} | undefined;
    if (r.kind !== 'learning' || !handoff?.path_id || !handoff.receipt) return null;
    const origin = {project,session,message:r.turn_id,receipt:handoff.receipt};
    return <a key={i} href={studyLink(project,'learn',origin,{handoff:true,pathId:handoff.path_id})}>继续待答题</a>;
  });
}

function TaskRow({task, owner, project, session, onCommand, refresh, recipient, pending, forget, unverified, guide, expanded = false}:
  Omit<TaskPanelProps,'items'|'onExpandedChange'|'completedTurns'> & {task:TaskView; owner?:TaskView}) {
  const base = projectUrl(project);
  const run = task.current_turn_id;
  const allowed = (kind:string) => task.allowed.includes(kind);
  const [edit,setEdit] = useState<{kind:'add'|'replace'; revision:number}>();
  const [text,setText] = useState('');
  const [options,setOptions] = useState<'authorize'|'limits'>();
  const [limits,setLimits] = useState<NonNullable<TaskCommand['limits']>>();
  const [problem,setProblem] = useState('');
  const [busy,setBusy] = useState(false);
  const sending = useRef(false);
  const {page,error,reconnect} = useRunProgress(base,'activity',task.active && !unverified ? run : null);
  const runtime = page?.chat_runtime;
  const stale = !!page && !page.has_more && (page.current_turn_id !== run || page.task_id !== task.task_id
    || page.reason === 'continued' || (task.state === 'waiting_input' && page.state !== 'waiting'));
  useEffect(() => {
    if (stale) void refresh();
  },[stale,refresh]);
  // This row is keyed by task inside the keyed session. Keep its draft and
  // original revision mounted, but expose no stale fields or controls.
  if (unverified) return null;
  const card = task.pending;
  const verified = card && !error && !stale && task.active && !task.pause_reason && !task.scope_diff.length
    && allowed('tool-response') && task.state === 'waiting_input' && page && !page.has_more
    && runtime?.allowed_actions.includes('tool-response') && runtime.pending?.wait_id === card.wait_id
    && runtime.pending.expected_revision === card.expected_revision;
  const plan = task.plan.filter(isStep);
  const effects = task.results.filter(r => r.area && r.applied !== false);
  const authChanged = task.scope_diff.some(diff => diff !== 'budget');
  const viewOptions = authChanged ? 'authorize' : options;
  const needsConsent = authChanged || task.pause_reason === 'authorization' || task.pause_reason === 'waiting_model';
  const replace = edit?.kind === 'replace';
  const changed = edit?.revision !== task.revision;
  const target = replace ? text.trim() : (task.goal + '\n' + text.trim());
  const canEdit = allowed('amend') && !!task.goal;
  const waiting = pending.filter(c => c.task_id === task.task_id);

  async function submit(cmd:TaskCommand) {
    if (sending.current) return;
    sending.current = true;
    setProblem('');
    setBusy(true);
    try {
      await onCommand(cmd);
      if (cmd.kind === 'amend') { setEdit(undefined); setText(''); }
      if (cmd.kind === 'resume') { setOptions(undefined); setLimits(undefined); }
    } catch (e) { setProblem(message(e)); }
    finally { sending.current = false; setBusy(false); }
  }
  function send(kind:TaskCommand['kind'], extra:Partial<TaskCommand> = {}, subject = task) {
    if (!subject.allowed.includes(kind)) return;
    void submit({task_id:subject.task_id,expected_revision:subject.revision,command_id:crypto.randomUUID(),kind,...extra});
  }

  return <article className="task-row" data-active={task.active} data-question={verified && card?.kind === 'answer'}>
    <header>
      <strong>{taskState(task)}</strong>
      <h3>{task.goal || '任务 ' + task.task_id}</h3>
      {task.position != null && <small>第 {task.position} 位</small>}
    </header>
    {task.reason && runReasons[task.reason] && <p>{runReasons[task.reason]}</p>}
    {!!task.scope_diff.length && <p className="model-note">
      已变化 · {task.scope_diff.map(key => changes[key] || '授权范围').join('、')}
    </p>}
    {expanded && plan.length > 0 && <Plan plan={{revision:task.goal_revision,steps:plan}} stopped={['partial','failed','completed','canceled'].includes(task.state)}
      suspended={task.state !== 'running' || !!task.pause_reason} />}
    {expanded && task.progress.length > 0 && <details>
      <summary>实际操作 · {task.progress.length} 步</summary>
      <ol>{task.progress.map(({turn_id,step,state},i) => <li key={i}>
        {operations[String(step).split('.')[0]] || String(step)} · {states[String(state)] || '待核对'}
        {turn_id !== run && '（先前回合）'}
      </li>)}</ol>
    </details>}
    {task.results.length > 0 && <h4>已有成果</h4>}
    <ToolProgress base={base} runId={run} ready={!busy} guide={guide}
      status={{phase:'waiting_input',allowed_actions:verified ? ['tool-response'] : [],
        pending:verified ? card : null,effects}} refresh={async () => { reconnect(); await refresh(); }} />
    <Results task={task} project={project} session={session} />
    {task.missing.length > 0 && <div className="task-missing"><h4>尚缺</h4>
      <ul>{task.missing.map((goal,i) => <li key={i}>{goal}</li>)}</ul></div>}
    {task.state === 'partial' && !task.missing.length && <p>仍有部分要求未能核实。</p>}
    {expanded && <TaskBudget budget={task.budget} />}
    {task.explanation && <p role="status">{task.explanation}</p>}
    {error && <p role="alert">{error}</p>}
    {problem && <p className="error" role="alert">{problem}</p>}
    {waiting.map(cmd => <p key={cmd.command_id}>
      {commandLabels[cmd.kind]}命令的回执尚未确认。
      {cmd.expected_revision === task.revision && allowed(cmd.kind)
        && (!cmd.selection || (cmd.selection.digest === task.scope_digest && cmd.recipient_revision === task.recipient_revision)) &&
        <button className="quiet" disabled={busy} onClick={() => void submit(cmd)}>重试原命令</button>}
      <button className="quiet" disabled={busy} onClick={() => forget(cmd.command_id)}>放弃本地记录</button>
    </p>)}
    {!expanded && needsConsent && allowed('resume') && <button type="button" className="quiet" disabled={busy}
      onClick={() => setOptions(options === 'authorize' ? undefined : 'authorize')}>核对本任务授权</button>}
    {expanded && <fieldset disabled={busy} className="task-controls">
      {allowed('explain') && <button onClick={() => send('explain')}>解释这一步</button>}
      {allowed('clarify') && <button onClick={() => send('clarify')}>暂停并澄清</button>}
      {canEdit && <>
        <button onClick={() => { setEdit({kind:'add',revision:task.revision}); setText(''); }}>补充要求</button>
        <button onClick={() => { setEdit({kind:'replace',revision:task.revision}); setText(task.goal!); }}>修改目标</button>
      </>}
      {task.position != null && owner?.allowed.includes('prioritize') && !task.scope_diff.length &&
        <button onClick={() => send('prioritize',{other_task_id:task.task_id},owner)}>先做这项</button>}
      {allowed('pause') && <button onClick={() => send('pause')}>暂停</button>}
      {allowed('resume') && <>
        {!needsConsent && !limits && <button onClick={() => send('resume')}>继续任务</button>}
        <button onClick={() => setOptions(options === 'authorize' ? undefined : 'authorize')}>核对本任务授权</button>
        {!needsConsent && <button onClick={() => setOptions(options === 'limits' ? undefined : 'limits')}>调整额度</button>}
      </>}
      {allowed('cancel') && <button onClick={() => send('cancel')}>取消任务</button>}
    </fieldset>}
    {expanded && edit && canEdit && <form onSubmit={e => {
      e.preventDefault();
      if (!changed && text.trim() && target.length <= 2000) send('amend',{text:target});
    }}>
      <label>{replace ? '完整目标' : '补充内容'}
        <textarea value={text} maxLength={2000} onChange={e => setText(e.target.value)} />
      </label>
      {target.length > 2000 && <p>完整目标最多 2,000 字，请精简后再提交。</p>}
      <div className="actions">
        {changed && <button type="button" className="quiet"
          onClick={() => setEdit({...edit,revision:task.revision})}>已核对最新目标</button>}
        <button className="primary" disabled={busy || changed || !text.trim() || target.length > 2000}>{replace ? '提交新目标' : '提交补充'}</button>
        <button type="button" className="quiet" onClick={() => setEdit(undefined)}>收起</button>
      </div>
    </form>}
    {(expanded || needsConsent) && allowed('resume') && options && <TaskOptions key={task.scope_digest + viewOptions} project={project}
      session={session} task={task} recipient={recipient} authorize={viewOptions === 'authorize'}
      busy={busy} limits={limits} onLimits={setLimits} submit={input => send('resume',input)} />}
  </article>;
}

type CompletedTurn = {turnId:string; files:SavedFileReceipt[]};

// Only move verified files when the corresponding answer is on this page.
// Redacted, revised, unknown and non-file results remain in the task panel.
export function completedTaskTurns(items:TaskView[], answers:ReadonlyMap<string,string | null | undefined>, pending:TaskCommand[]) {
  const turns = new Map<string,CompletedTurn>();
  for (const task of items) {
    if (task.state !== 'completed' || task.active || task.reason || task.pause_reason || task.explanation ||
        task.missing.length || task.pending || task.scope_diff.some(change => change !== 'budget') ||
        pending.some(command => command.task_id === task.task_id)) continue;
    const turnId = task.current_turn_id;
    const hasAnswer = task.results.some(r => r.kind === 'answer' && r.turn_id === turnId && r.can_open === true);
    if (!hasAnswer || !answers.has(turnId)) continue;
    const files = task.results.filter(isOpenSavedFile);
    if (files.length && answers.get(turnId) !== task.task_id) continue;
    if (task.results.every(r => isOpenSavedFile(r) ||
        (r.kind === 'answer' && r.can_open === true && typeof r.turn_id === 'string' && answers.has(r.turn_id)))) {
      turns.set(task.task_id,{turnId,files});
    }
  }
  return turns;
}

export function TaskPanel({items, completedTurns, expanded = false, onExpandedChange, ...props}:TaskPanelProps):React.JSX.Element {
  const owner = items.find(t => t.active);
  const shown = items.filter(t => t.state !== 'completed' || t.plan.length || t.reason || t.explanation
    || t.missing.length || t.scope_diff.length || t.pending || t.results.some(r => r.kind !== 'answer')
    || t.progress.some(p => !/^(plan|answer|verify)\b/.test(String(p.step))) || props.pending.some(c => c.task_id === t.task_id));
  if (!shown.length) {
    if (!expanded) return <></>;
    return <section className="task-panel" aria-label="会话任务" data-expanded="true">
      <div className="task-panel-head">
        <h2>会话任务</h2>
        {onExpandedChange && <button type="button" className="quiet task-panel-collapse"
          onClick={() => onExpandedChange(false)}>收起任务详情</button>}
      </div>
      <p className="task-empty">当前会话还没有任务。</p>
    </section>;
  }
  const rows = expanded || props.unverified || !onExpandedChange ? shown
    : shown.filter(task => !completedTurns.has(task.task_id));
  const completed = shown.length - rows.length;
  const summaryNoun = shown.some(t => completedTurns.get(t.task_id)?.files.length) ? '任务' : '问答';
  return <section className="task-panel" aria-label="会话任务" data-expanded={expanded}>
    {expanded && <div className="task-panel-head">
      <h2>会话任务</h2>
      {onExpandedChange && <button type="button" className="quiet task-panel-collapse"
        onClick={() => onExpandedChange(false)}>收起任务详情</button>}
    </div>}
    {rows.map(task => <TaskRow key={task.task_id} {...props} expanded={expanded} task={task} owner={owner} />)}
    {!expanded && onExpandedChange && <div className="task-summary">
      {completed > 0 && <span>{(completed === 1 ? '' : completed + ' 项') + summaryNoun + '已完成'}</span>}
      <button type="button" className="quiet task-panel-expand"
        onClick={() => onExpandedChange(true)}>查看完整任务</button>
    </div>}
  </section>;
}
