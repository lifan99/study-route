import {useEffect, useState} from 'react';
import {ApiError, message, projectUrl, request, type ActivityDraft} from '../api/client';
import type {components} from '../api/generated';
import {projectLink, sectionLink} from '../learning/navigation';
import {SectionTabs} from '../shell/SectionTabs';
import {OrganizerBoard} from './OrganizerBoard';
import {OrganizerSources} from './OrganizerSources';
import {repeatablePost, sessionFor, useActivityView} from './activitySession';
import {rememberActivity} from './activitySelection';

export type Memory = components['schemas']['Record'];
export type MemoryChange = components['schemas']['study_route__activities__memory__Edit'];
type Source = {id:string; source:string; text:string; enabled:boolean};
export type Entry = {id:string; title:string; note?:string; day?:string; kind:string; state:string; url?:string; activity_id?:string; revision?:number};
type Settings = {style:string; week_start:number};
export type Board = {references:{id:string;source:string;original_json:string;item:{title:string;DOI?:string}}[];entries:Entry[];memories:Memory[];imports:Source[];settings:Settings};
type Ops = {usage:Record<string,number>;turns:Record<string,number>;modules:string[];version:{source_sha256:string;web_sha256:string|null}};
function jsonBody(method:string, value:unknown) {
  return {method,headers:{'Content-Type':'application/json'},body:JSON.stringify(value)};
}
export type Act = (work:()=>Promise<unknown>)=>Promise<void>;

export function Organizer({projectId, readOnly, tab}:{projectId:string; readOnly?:boolean; tab?:string|null}) {
  const project=projectUrl(projectId), base=project+'/organizer';
  const view = useActivityView();
  const [board,setBoard]=useState<Board|null>(null);
  const [products,setProducts]=useState<{id:string;prompt:string;state:string}[]>([]);
  const [product,setProduct]=useState("");
  const [ops,setOps]=useState<Ops|null>(null);
  const [error,setError]=useState(''),[busy,setBusy]=useState(false);
  const [note,setNote]=useState("");
  const [title,setTitle]=useState(''),[day,setDay]=useState(''),[kind,setKind]=useState('task');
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
  async function continueChat(id:string, prompt:string, memory:boolean) {
    const signal = view.current;
    const body: ActivityDraft = {activity:'chat', prompt, import_id:id, session_id:sessionFor(projectId,null),
      ...(memory ? {} : {memory:false})};
    const run=await repeatablePost<{run_id:string}>(project+'/runs/activity',body);
    if (rememberActivity(projectId, { id: run.run_id }, signal))
      window.location.hash=projectLink(projectId,'activities');
  }
  const here = window.location.hash;
  const orgTab = tab === 'calendar' || tab === 'mem' || tab === 'imports' || tab === 'refs' ? tab : 'board';
  async function setState(id:string, state:string) {
    await act(() => request(base + '/entries/' + id, jsonBody('PATCH', {state})));
  }
  function openEntry(entry: Board['entries'][number]) {
    if (entry.activity_id) {
      rememberActivity(projectId, {id: entry.activity_id, revision: entry.revision});
      window.location.hash = projectLink(projectId, 'activities');
    } else if (entry.url) window.open(entry.url, '_blank', 'noopener,noreferrer');
  }
  return <section className="organizer-desk">
    <header className="organizer-heading"><div><p className="eyebrow">学习组织</p><h2>学习组织</h2></div></header>
    <SectionTabs label="学习组织分区" current={here} items={[
      {label:'学习看板', href:sectionLink(here, '')},
      {label:'日历', href:sectionLink(here, 'calendar')},
      {label:'记忆', href:sectionLink(here, 'mem')},
      {label:'导入对话', href:sectionLink(here, 'imports')},
      {label:'参考文献', href:sectionLink(here, 'refs')},
    ]} />
    {error && <p role="alert">{error}</p>}
    {board && orgTab === 'board' && <fieldset disabled={busy || readOnly}>
      <legend>项目看板与交接</legend>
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
      <section className="organizer-board-wrap" aria-label="学习看板与日历">
        <OrganizerBoard board={board} calendar={false} onState={(id,state)=>void setState(id,state)} onOpen={openEntry} readOnly={!!readOnly} busy={busy} />
      </section>
      <h3>项目设置</h3>
      <label>教学风格<select value={board.settings.style} onChange={e=>void act(()=>request(base+'/settings',jsonBody('PUT',{...board.settings,style:e.target.value})))}>
        <option value="standard">标准</option><option value="questions">多提问</option><option value="examples">多举例</option>
      </select></label>
      <label>日历周首日<select value={board.settings.week_start} onChange={e=>void act(()=>request(base+'/settings',jsonBody('PUT',{...board.settings,week_start:Number(e.target.value)})))}>
        <option value="1">星期一</option><option value="7">星期日</option>
      </select></label>
    </fieldset>}
    {board && (orgTab === 'mem' || orgTab === 'imports' || orgTab === 'refs') && <OrganizerSources
      tab={orgTab} board={board} base={base} act={act} readOnly={!!readOnly} busy={busy} continueChat={continueChat} />}
    {board && orgTab === 'calendar' && <section className="organizer-calendar-wrap">
      <OrganizerBoard board={board} calendar onState={(id,state)=>void setState(id,state)} onOpen={openEntry} readOnly={!!readOnly} busy={busy} />
    </section>}
    {ops && <details><summary>本地运行诊断</summary>
      <p>学习回合已报告的用量 {JSON.stringify(ops.usage)}。启用模块 {ops.modules.join('、')}。</p>
      <a href={project+'/operations'} target="_blank" rel="noreferrer">查看诊断与版本摘要</a>
    </details>}
  </section>;
}
