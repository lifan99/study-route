import {useEffect, useState} from 'react';
import {message, projectUrl, request} from '../api/client';
import {projectLink} from '../learning/navigation';
import {repeatablePost, sessionFor, useActivityView} from './activitySession';
import {rememberActivity} from './activitySelection';

type Source = {id:string; source:string; text:string; enabled:boolean};
type Entry = {id:string; title:string; note?:string; day?:string; kind:string; state:string; url?:string; activity_id?:string; revision?:number};
type Settings = {style:string; week_start:number};
type Board = {references:{id:string;source:string;original_json:string;item:{title:string;DOI?:string}}[];entries:Entry[];memories:Source[];imports:Source[];settings:Settings};
type Ops = {usage:Record<string,number>;turns:Record<string,number>;modules:string[];version:{source_sha256:string;web_sha256:string|null}};
function jsonBody(method:string, value:unknown) {
  return {method,headers:{'Content-Type':'application/json'},body:JSON.stringify(value)};
}
export function Organizer({projectId}:{projectId:string}) {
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
  const [month,setMonth]=useState(()=>new Date().toISOString().slice(0,7));
  useEffect(()=>{
    let live=true;
    Promise.all([request<Board>(base),request<Ops>(project+'/operations'),request<typeof products>(project+'/activities')]).then(([b,o,items])=>{
      if(live){setBoard(b);setOps(o);setProducts(items.filter(item=>item.state==="completed"));}
    }).catch(e=>{if(live)setError(message(e));});
    return ()=>{live=false};
  },[base,project]);
  async function act(work:()=>Promise<unknown>) {
    setBusy(true);setError('');
    try {await work();setBoard(await request<Board>(base));}
    catch(e){setError(message(e));}finally{setBusy(false);}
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
    const run=await repeatablePost<{run_id:string}>(project+'/runs/activity',{activity:'chat',prompt,import_id:id,session_id:sessionFor(projectId,null)});
    if (rememberActivity(projectId, { id: run.run_id }, signal))
      window.location.hash=projectLink(projectId,'activities');
  }
  const first=new Date(month+'-01T12:00:00');
  const days=new Date(first.getFullYear(),first.getMonth()+1,0).getDate();
  const offset=(first.getDay()-(board?.settings.week_start||1)+7)%7;
  return <section><h2>学习组织</h2>{error && <p role="alert">{error}</p>}
    {board && <fieldset disabled={busy}>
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
      <h3>外部对话与项目记忆</h3>
      <label>来源<input value={source} maxLength={160} onChange={e=>setSource(e.target.value)}/></label>
      <label>内容<textarea value={text} maxLength={4000} onChange={e=>setText(e.target.value)}/></label>
      <button disabled={!text.trim()||!source.trim()} onClick={()=>void act(()=>repeatablePost(base+'/imports',{source,text}))}>导入对话</button>
      <button disabled={!text.trim()||!source.trim()} onClick={()=>void act(()=>repeatablePost(base+'/memories',{source,text,enabled:false}))}>保存为待启用记忆</button>
      <label>续聊问题<input value={prompt} onChange={e=>setPrompt(e.target.value)}/></label>
      {board.imports.map(i=><details key={i.id}><summary>{i.source}</summary><p>{i.text}</p><button disabled={!prompt.trim()} onClick={()=>void act(()=>continueChat(i.id))}>用这份对话续聊</button></details>)}
      {board.memories.map(m=><div key={m.id}><label><input type="checkbox" checked={m.enabled} onChange={e=>void act(()=>request(base+'/memories/'+m.id,jsonBody('PATCH',{enabled:e.target.checked})))}/>{m.source} · {m.text}</label>
        <button onClick={()=>void act(()=>request(base+'/memories/'+m.id,{method:'DELETE'}))}>清除这条记忆</button></div>)}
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
