import { useEffect, useState, type FormEvent } from 'react';
import type { components } from '../api/generated';
import { projectUrl, request, type ChatRecipientStatus, type TaskView, type TaskCommand } from '../api/client';
import { librariesUrl, type Library, type LibraryList, type LibrarySelection } from '../materials/libraries';

type Limits = components['schemas']['TaskLimits'];
const counters = {max_model_calls:'模型调用', max_searches:'本地搜索', max_external:'外部调用', max_actions:'工具行动'};
const labels = {...counters, stage_output_tokens:'单阶段输出 token', turn_output_tokens:'单回合输出 token', max_microunits:'费用（微单位）'};
const maxima: Limits = {stage_output_tokens:16000, turn_output_tokens:48000, max_microunits:Number.MAX_SAFE_INTEGER};
const limitKeys = Object.keys(labels) as (keyof Limits)[];

function amounts(value: unknown): Limits {
  return value && typeof value === 'object' ? value as Limits : {};
}

export function LimitInputs({current, priced, draft, onChange}: {
  current:Limits; priced?:boolean | null; draft?:Limits; onChange:(limits:Limits | undefined)=>void;
}) {
  return <>
    <div className="task-limits">
      {limitKeys.filter(k => k !== 'max_microunits' || priced || draft?.max_microunits != null).map(k => <label key={k}>
        {labels[k]}上限
        <input name={k} type="number" min={k.endsWith('tokens') ? 1 : 0} max={maxima[k] ?? 65536}
          step={1} placeholder={String(current[k] ?? '未设置')}
          value={draft?.[k] ?? ''} onChange={event => {
            const next = {...draft};
            if (event.target.value) next[k] = Number(event.target.value);
            else delete next[k];
            onChange(Object.keys(next).length ? next : undefined);
          }} />
      </label>)}
    </div>
    <small>留空沿用当前上限。调整只对这项任务生效，已用额度仍会计入。
      {!priced && '当前渠道没有报价，无法设置费用上限。'}</small>
  </>;
}

function cost(value: unknown) {
  return Number.isSafeInteger(value) ? value + ' 微单位' : '未知';
}

export function TaskBudget({budget}: {budget:TaskView['budget']}) {
  const limits = amounts(budget.limits);
  const left = amounts(budget.remaining);
  return <details>
    <summary>用量与费用</summary>
    <div className="task-usage">
      {(Object.keys(counters) as (keyof typeof counters)[]).map(k => {
        const max = limits[k], remaining = left[k];
        if (max == null || remaining == null) return null;
        return <span key={k}>{labels[k]} · 已用 {max-remaining}/{max} 次，剩余 {remaining} 次</span>;
      })}
      {limits.stage_output_tokens != null && <span>单阶段上限 {limits.stage_output_tokens} token</span>}
      {limits.turn_output_tokens != null && <span>单回合上限 {limits.turn_output_tokens} token</span>}
      {budget.max_microunits != null && <span>费用上限 · {cost(budget.max_microunits)}</span>}
      <span>预留上界 · {cost(budget.reserved_microunits)}</span>
      <span>实际费用 · {cost(budget.charged_microunits)}{budget.billing_pending === true && '（仍有待结算请求）'}</span>
    </div>
    <small>100 万微单位等于 1 个计费单位。</small>
  </details>;
}

function useCurrentLibraries(project:string, session:string, enabled:boolean) {
  const [libraries,setLibraries] = useState<Library[]>();
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    const {signal} = controller;
    Promise.all([
      request<LibraryList>(librariesUrl(project), {signal,cache:'no-store'}),
      request<LibrarySelection>(projectUrl(project) + '/chat-library-selection/' + encodeURIComponent(session),
        {signal,cache:'no-store'}),
    ]).then(([list,selection]) => {
      if (signal.aborted) return;
      const ids = selection.mode === 'inherit' ? list.default_library_ids : selection.library_ids;
      setLibraries(list.libraries.filter(l => ids.includes(l.id)));
    }).catch(() => { if (!signal.aborted) setLibraries([]); });
    return () => controller.abort();
  },[project,session,enabled]);
  return libraries;
}

export function TaskOptions({project,session,task,recipient,authorize,busy,limits,onLimits,submit}: {
  limits?:Limits; onLimits:(limits:Limits | undefined)=>void;
  project:string; session:string; task:TaskView; recipient?:ChatRecipientStatus; authorize:boolean; busy:boolean;
  submit:(options:Partial<TaskCommand>)=>void;
}) {
  const libraries = useCurrentLibraries(project,session,authorize);
  const [mode,setMode] = useState<LibrarySelection['mode'] | ''>('');
  const [selected,setSelected] = useState<string[]>([]);
  const approved = !!recipient?.enabled && !!recipient.recipient && recipient.revision === task.recipient_revision;
  const ready = recipient?.revision === task.recipient_revision
    && (limits?.max_microunits == null || recipient.cost_limit_available)
    && (!authorize || (approved && mode && (mode !== 'selected' || selected.length > 0)));
  function apply(e:FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!ready || busy) return;
    const data = new FormData(e.currentTarget);
    submit({
      ...(limits && {limits}),
      ...(authorize && mode && {
        recipient_revision:task.recipient_revision,
        selection:{mode, library_ids:mode === 'selected' ? selected : [], digest:task.scope_digest,
          memory:data.has('memory'),web_requested:data.has('web')},
      }),
    });
  }
  const current = amounts(task.budget.limits);
  return <form className="task-options" onSubmit={apply}>
    {authorize && <>
      <p>仅本任务 · {task.goal || task.task_id}。继续后会将任务目标和下方允许的内容发送给 {recipient?.recipient || '待核对的接收方'}。</p>
      {!approved && <p className="model-note">请先到设置核对并授权工作区接收方。授权后仍需在此确认。</p>}
      <label>本任务资料库
        <select value={mode} onChange={e => { setMode(e.target.value as LibrarySelection['mode']); setSelected([]); }}>
          <option value="">请选择范围</option>
          <option value="none">不用资料库</option>
          {!!libraries?.length && <option value="inherit">使用当前会话资料库</option>}
          {!!libraries?.length && <option value="selected">仅选其中一部分</option>}
        </select>
      </label>
      {mode === 'inherit' && <p>{libraries?.map(l => l.name).join('、')}</p>}
      {mode === 'selected' && libraries?.map(l => <label className="settings-checkbox" key={l.id}>
        <input type="checkbox" checked={selected.includes(l.id)} onChange={e =>
          setSelected(e.target.checked ? [...selected,l.id] : selected.filter(id => id !== l.id))} />{l.name}
      </label>)}
      <label className="settings-checkbox"><input type="checkbox" name="memory" />允许本任务读写记忆</label>
      <label className="settings-checkbox"><input type="checkbox" name="web" />允许本任务按工作区设置查询网页</label>
    </>}
    <LimitInputs current={{...current,max_microunits:typeof task.budget.max_microunits === 'number' ? task.budget.max_microunits : null}}
      priced={recipient?.cost_limit_available} draft={limits} onChange={onLimits} />
    <button className="primary" disabled={busy || !ready}>{authorize ? '确认授权并继续' : '按此额度继续'}</button>
  </form>;
}
