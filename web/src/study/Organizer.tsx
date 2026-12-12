import {useEffect, useState} from 'react';
import {ApiError, message, projectUrl, request, type ActivityDraft} from '../api/client';
import type {components} from '../api/generated';
import {projectLink} from '../learning/navigation';
import {repeatablePost, sessionFor, useActivityView} from './activitySession';
import {rememberActivity} from './activitySelection';

type Memory = components['schemas']['Record'];
type MemoryChange = components['schemas']['study_route__activities__memory__Edit'];
type Source = {id:string; source:string; text:string; enabled:boolean};
type Entry = {id:string; title:string; note?:string; day?:string; kind:string; state:string; url?:string; activity_id?:string; revision?:number};
type Settings = {style:string; week_start:number};
type Board = {references:{id:string;source:string;original_json:string;item:{title:string;DOI?:string}}[];entries:Entry[];memories:Memory[];imports:Source[];settings:Settings};
type Ops = {usage:Record<string,number>;turns:Record<string,number>;modules:string[];version:{source_sha256:string;web_sha256:string|null}};
function jsonBody(method:string, value:unknown) {
  return {method,headers:{'Content-Type':'application/json'},body:JSON.stringify(value)};
}
function MemoryScope({scope, change, creating}: {
  scope:Memory['scope']; change:(value:Memory['scope']) => void; creating?:boolean;
}) {
  return <label>{creating ? '新增记忆范围' : '调整记忆范围'}
    <select value={scope} onChange={e => change(e.target.value === 'personal' ? 'personal' : 'workspace')}>
      <option value="workspace">本工作区</option>
      <option value="personal">个人记忆</option>
    </select>
    {scope === 'personal' && <small>所有工作区将共享这条偏好。请勿包含私有资料或对话。</small>}
  </label>;
}

function MemoryRow({record, base, act}: {
  record:Memory; base:string; act:(work:()=>Promise<unknown>)=>Promise<void>;
}) {
  const [mode, setMode] = useState<'view'|'edit'|'delete'>('view');
  const [text, setText] = useState(record.text);
  const [scope, setScope] = useState(record.scope);
  const endpoint = base + '/memories/' + encodeURIComponent(record.id);
  const owner = record.scope === 'personal' ? '个人记忆' : '本工作区';
  const version = record.version;
  function patch(change:MemoryChange) {
    setMode('view');
    void act(() => request<Memory>(endpoint, jsonBody('PATCH', change)));
  }
  return <li>
    <div className="memory-row">
      <div>
        <small>{owner} · {record.source} · 版本 {version}</small>
        <label className="settings-checkbox">
          <input type="checkbox" disabled={mode !== 'view'} checked={record.enabled}
            onChange={e => patch({version, enabled:e.target.checked})} />
          <span>{record.text}</span>
        </label>
      </div>
      {mode === 'view' && <div className="actions">
        <button className="quiet" onClick={() => {
          setText(record.text);
          setScope(record.scope);
          setMode('edit');
        }}>编辑记忆</button>
        <button className="quiet danger" onClick={() => setMode('delete')}>清除这条记忆</button>
      </div>}
    </div>
    {mode === 'edit' && <div className="memory-edit">
      <label>编辑记忆内容<textarea value={text} onChange={e => setText(e.target.value)} maxLength={4000} /></label>
      <MemoryScope scope={scope} change={setScope} />
      <div className="actions">
        <button className="quiet" onClick={() => setMode('view')}>取消</button>
        <button className="primary" disabled={!text.trim() || (text.trim() === record.text && scope === record.scope)}
          onClick={() => patch({version, text:text.trim(), scope})}>保存更改</button>
      </div>
    </div>}
    {mode === 'delete' && <div className="remove-preview" role="group" aria-label="核对要删除的记忆">
      <p>确认删除这条{owner}记录？{record.scope === 'personal' && '所有工作区都将停止使用它。'}</p>
      <div className="actions">
        <button className="quiet" onClick={() => setMode('view')}>取消</button>
        <button className="quiet danger" onClick={e => {
          if (e.detail > 1) return;
          setMode('view');
          void act(() => request(endpoint + '?version=' + version, {method:'DELETE'}));
        }}>确认删除</button>
      </div>
    </div>}
  </li>;
}

export function Organizer({projectId, readOnly}:{projectId:string; readOnly?:boolean}) {
  const project=projectUrl(projectId), base=project+'/organizer';
  const view = useActivityView();
  const [board,setBoard]=useState<Board|null>(null);
  const [products,setProducts]=useState<{id:string;prompt:string;state:string}[]>([]);
  const [referenceSource,setReferenceSource]=useState('');
  const [product,setProduct]=useState("");
  const [ops,setOps]=useState<Ops|null>(null);
  const [error,setError]=useState(''),[busy,setBusy]=useState(false);
  const [note,setNote]=useState("");
  const [title,setTitle]=useState(''),[day,setDay]=useState(''),[kind,setKind]=useState('task');
  const [source,setSource]=useState(''),[text,setText]=useState(''),[prompt,setPrompt]=useState('');
  const [scope,setScope]=useState<Memory['scope']>('workspace');
  const [memory,setMemory]=useState(true);
  const [month,setMonth]=useState(()=>new Date().toISOString().slice(0,7));
  useEffect(()=>{
    const signal=view.current;
    Promise.all([request<Board>(base,{signal}),request<Ops>(project+'/operations',{signal}),request<typeof products>(project+'/activities',{signal})]).then(([b,o,items])=>{
      if(!signal.aborted){setBoard(b);setOps(o);setProducts(items.filter(item=>item.state==="completed"));}
    }).catch(e=>{if(!signal.aborted)setError(message(e));});
  },[base,project,view]);
  async function act(work:()=>Promise<unknown>) {
    const signal=view.current;
    if (readOnly || busy || signal.aborted) return;
    setBusy(true);
    setError('');
    try {
      try { await work(); }
      catch (e) {
        if (!(e instanceof ApiError) || ![404,409].includes(e.status)) throw e;
        if (!signal.aborted) setError(message(e) + ' 请核对当前记录。');
      }
      if (signal.aborted) return;
      const next = await request<Board>(base, {signal});
      if (!signal.aborted) setBoard(next);
    } catch (e) {
      if (!signal.aborted) setError(message(e));
    } finally {
      if (!signal.aborted) setBusy(false);
    }
  }
  async function remember() {
    const body:components['schemas']['Memory'] = {
      source:scope === 'personal' ? '本人' : source.trim() || '本人', text:text.trim(), enabled:false, scope,
    };
    await repeatablePost(base+'/memories',body);
    setScope('workspace');
    setText('');
  }
  async function addEntry() {
    if(product) {
      await repeatablePost(base+'/entries',{title,kind,note:note||null,day:day||null,activity_id:product});
      setTitle('');
      return;
    }
    const pointer=await request<object|null>(project+'/reading');
    if(kind!=='task' && !pointer) throw new Error('请先在阅读页打开要交接的原文。');
    await repeatablePost(base+'/entries',{title,kind,note:note||null,day:day||null,source:pointer});
    setTitle('');
  }
  async function continueChat(id:string) {
    const signal = view.current;
    const body: ActivityDraft = {activity:'chat', prompt, import_id:id, session_id:sessionFor(projectId,null),
      ...(memory ? {} : {memory:false})};
    const run=await repeatablePost<{run_id:string}>(project+'/runs/activity',body);
    setMemory(true);
    if (rememberActivity(projectId, { id: run.run_id }, signal))
      window.location.hash=projectLink(projectId,'activities');
  }
  const first=new Date(month+'-01T12:00:00');
  const days=new Date(first.getFullYear(),first.getMonth()+1,0).getDate();
  const offset=(first.getDay()-(board?.settings.week_start||1)+7)%7;
  return <section><h2>学习组织</h2>{error && <p role="alert">{error}</p>}
    {board && <fieldset disabled={busy || readOnly}>
      <legend>项目看板与交接</legend>
      <section className="memory-manager" aria-label="记忆管理">
        <h3>个人与工作区记忆</h3>
        <p>勾选后，聊天模型可按需使用这条记忆。个人记忆在此实例的所有工作区共享，本工作区的记忆仅在这里生效。</p>
        <ul className="workspace-list">
          {board.memories.map(record => <MemoryRow key={record.id + ':' + record.version}
            record={record} base={base} act={act} />)}
        </ul>
        <h3>添加记忆或导入对话</h3>
        <label>来源<input value={source} maxLength={160} placeholder="记忆默认为本人，导入对话时必填"
          onChange={e=>setSource(e.target.value)}/></label>
        <label>内容<textarea value={text} maxLength={4000} onChange={e=>setText(e.target.value)}/></label>
        <MemoryScope scope={scope} change={setScope} creating />
        <div className="actions">
          <button className="primary" disabled={!text.trim()} onClick={()=>void act(remember)}>保存为待启用记忆</button>
          <button className="quiet" disabled={!text.trim()||!source.trim()}
            onClick={()=>void act(()=>repeatablePost(base+'/imports',{source,text}))}>导入对话</button>
        </div>
        <label>续聊问题<input value={prompt} onChange={e=>setPrompt(e.target.value)}/></label>
        {!!board.imports.length && <label className="settings-checkbox">
          <input type="checkbox" checked={memory} onChange={e=>setMemory(e.target.checked)}/>续聊时允许使用记忆
        </label>}
        {board.imports.map(i=><details key={i.id}><summary>{i.source}</summary><p>{i.text}</p>
          <button disabled={!prompt.trim()} onClick={()=>void act(()=>continueChat(i.id))}>用这份对话续聊</button>
        </details>)}
      </section>
      <label>类别<select value={kind} onChange={e=>setKind(e.target.value)}>
        <option value="task">任务</option><option value="favorite">收藏</option><option value="log">学习交接</option>
      </select></label>
      <label>关联对象<select value={product} onChange={e=>setProduct(e.target.value)}>
        <option value="">当前阅读位置</option>
        {products.map(item=><option key={item.id} value={item.id}>{item.prompt}</option>)}
      </select></label>
      <label>标题<input value={title} maxLength={500} onChange={e=>setTitle(e.target.value)}/></label>
      <label>备注<textarea value={note} maxLength={2000} onChange={e=>setNote(e.target.value)}/></label>
      <label>日期<input type="date" value={day} onChange={e=>setDay(e.target.value)}/></label>
      <button disabled={!title.trim()} onClick={()=>void act(addEntry)}>保存</button>
      {(['todo','active','done','archived'] as const).map((state,i)=><section key={state}><h3>{['待办','进行中','已完成','已归档'][i]}</h3>
        {board.entries.filter(e=>e.state===state).map(e=><p key={e.id}>{e.title} {e.day} {e.note}
          {e.activity_id && <button onClick={()=>{
            rememberActivity(projectId, { id: e.activity_id!, revision: e.revision });
            window.location.hash=projectLink(projectId,'activities');
          }}>打开第 {e.revision} 版产物</button>}
          {!e.activity_id && e.url && <a href={e.url} target="_blank" rel="noreferrer">打开原版本</a>}
          <select aria-label={'状态 '+e.title} value={state} onChange={v=>void act(()=>request(base+'/entries/'+e.id,jsonBody('PATCH',{state:v.target.value})))}>
            <option value="todo">待办</option><option value="active">进行中</option><option value="done">已完成</option><option value="archived">已归档</option>
          </select></p>)}</section>)}
      <label>学习日历<input type="month" value={month} onChange={e=>{if(e.target.value)setMonth(e.target.value);}}/></label>
      <div className="study-calendar">
        {Array.from({length:7},(_,i)=><strong key={'weekday'+i}>{'日一二三四五六'[(board.settings.week_start+i)%7]}</strong>)}
        {Array.from({length:offset},(_,i)=><span key={'space'+i}/>)}
        {Array.from({length:days},(_,i)=>{const date=month+'-'+String(i+1).padStart(2,'0');return <button key={date} onClick={()=>setDay(date)}>{i+1} {board.entries.filter(e=>e.day===date && e.state!=='archived').map(e=>e.title).join('、')}</button>;})}
      </div>
      <h3>参考资料</h3>
      <label>来源库名称<input value={referenceSource} onChange={e=>setReferenceSource(e.target.value)} maxLength={160}/></label>
      <label>导入 CSL-JSON 文件<input type="file" accept=".json,application/json" disabled={!referenceSource.trim()} onChange={e=>{
        const file=e.target.files?.[0];
        e.target.value='';
        if(file) void act(async()=>{
          if(file.size>512*1024) throw new Error('文件超过 512 KiB');
          const form=new FormData();
          form.append('file',file);
          await request(base+'/references?source='+encodeURIComponent(referenceSource),{method:'POST',body:form});
        });
      }}/></label>
      {board.references.map(r=><details key={r.id}><summary>{r.item.title}</summary><p>来源库 {r.source}</p><pre>{r.original_json}</pre></details>)}
      <h3>项目设置</h3>
      <label>教学风格<select value={board.settings.style} onChange={e=>void act(()=>request(base+'/settings',jsonBody('PUT',{...board.settings,style:e.target.value})))}>
        <option value="standard">标准</option><option value="questions">多提问</option><option value="examples">多举例</option>
      </select></label>
      <label>日历周首日<select value={board.settings.week_start} onChange={e=>void act(()=>request(base+'/settings',jsonBody('PUT',{...board.settings,week_start:Number(e.target.value)})))}>
        <option value="1">星期一</option><option value="7">星期日</option>
      </select></label>
    </fieldset>}
    {ops && <details><summary>本地运行诊断</summary>
      <p>学习回合已报告的用量 {JSON.stringify(ops.usage)}。启用模块 {ops.modules.join('、')}。</p>
      <a href={project+'/operations'} target="_blank" rel="noreferrer">查看诊断与版本摘要</a>
    </details>}
  </section>;
}
