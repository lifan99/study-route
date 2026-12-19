import { useCallback, useEffect, useState } from 'react';
import { message, post, request } from '../api/client';
import { librariesUrl, putJson, type Library, type LibraryList } from './libraries';
import { SourceFiles } from './SourceFiles';
import { SectionTabs } from '../shell/SectionTabs';
import { sectionLink } from '../learning/navigation';
import { Icon } from '../ui/Icon';
import './source-library.css';

type Access = LibraryList & {home: boolean; library_ids: string[]};
type Personal = Library & {file_count:number};
const change = (values:string[], id:string) => values.includes(id) ? values.filter(k=>k!==id) : [...values,id];

export function LibraryPage({project,localFolders=false,tab=null,readOnly=false}: {
  project:string;localFolders?:boolean;tab?:string|null;readOnly?:boolean;
}) {
  const [all,setAll] = useState<Personal[]>([]);
  const [access,setAccess] = useState<Access>();
  const [active,setActive] = useState('');
  const [name,setName] = useState('');
  const [busy,setBusy] = useState(false);
  const [notice,setNotice] = useState('');
  const [error,setError] = useState('');
  const [revision,refresh] = useState(0);
  const endpoint = librariesUrl(project);
  const reload = useCallback(()=>refresh(n=>n+1),[]);
  useEffect(()=>{
    const controller=new AbortController();
    const options={signal:controller.signal};
    Promise.all([request<Personal[]>('/api/source-libraries',options),request<Access>(endpoint,options)])
      .then(([items,current])=>{
        if(controller.signal.aborted) return;
        setAll(items); setAccess(current); setError('');
      }).catch(e=>{if(!controller.signal.aborted)setError(message(e));});
    return ()=>controller.abort();
  },[endpoint,revision]);
  const current=all.find(item=>item.id===active)??all[0];
  const allow = tab === 'allow';
  const here = window.location.hash;
  const personalHref = sectionLink(here, '');
  const allowHref = sectionLink(here, 'allow');

  async function apply(action:()=>Promise<void>){
    setBusy(true);setNotice('');setError('');
    try {await action();} catch(e){setError(message(e));} finally {setBusy(false);}
  }
  return <section className="library-page source-library">
    <header className="library-heading">
      <h1>资料库</h1>
      {!allow && !readOnly && <form className="source-new" onSubmit={e=>{
        e.preventDefault();
        if(!name.trim()||busy)return;
        void apply(async()=>{
          const created=await post<Library>('/api/source-libraries',{name:name.trim()});
          setName('');setActive(created.id);reload();
        });
      }}>
        <label><input aria-label="新建个人资料库" placeholder="新资料库名称" value={name} onChange={e=>setName(e.target.value)} required maxLength={120}/></label>
        <button className="primary" disabled={busy||!name.trim()}><Icon name="plus" size={16} />创建资料库</button>
      </form>}
    </header>
    <SectionTabs label="资料库分区" current={allow ? allowHref : personalHref} items={[
      {label:'个人资料库', href:personalHref},
      {label:'工作区选库', href:allowHref},
    ]} />
    {error && <p role="alert" className="error">{error} <button onClick={reload}>重试</button></p>}
    {readOnly && <p role="note" className="source-readonly">共享样例 · 只读。这里只展示资料库范围和已有资料，不能创建、上传、改选库或删除。</p>}
    {allow ? (
      access ? (all.length > 0 ? <fieldset className="card source-access" disabled={busy || readOnly}>
        <legend>为当前工作区选择资料库</legend>
        <p className="small muted">{access.home?'默认工作区可以选择全部个人库。':'取消可用会立即撤销本工作区的使用权，其他工作区保留。'} 设为默认后，沿用默认的会话可按需发送文件名、相关片段和单页图像给已配置的模型。</p>
        {all.map(item=>{
          const allowed=access.library_ids.includes(item.id);
          return <div className="source-option" key={item.id}>
            <span className="source-library-glyph"><Icon name="book" size={22} /></span>
            <span className="source-library-meta"><strong>{item.name}</strong><small>{item.file_count} 份资料</small></span>
            <label><input type="checkbox" checked={allowed} disabled={access.home} aria-label={item.name+' 可用'}
              onChange={()=>setAccess({...access,library_ids:change(access.library_ids,item.id),
                default_library_ids:access.default_library_ids.filter(k=>k!==item.id)})}/>可用</label>
            <label><input type="checkbox" disabled={!allowed} checked={access.default_library_ids.includes(item.id)}
              aria-label={item.name+' 默认'} onChange={()=>setAccess({...access,default_library_ids:change(access.default_library_ids,item.id)})}/>默认</label>
          </div>;
        })}
        {!readOnly && <div className="actions"><button className="primary" onClick={()=>void apply(async()=>{
          const saved=await putJson<Access>(endpoint,{library_ids:access.library_ids,default_library_ids:access.default_library_ids});
          setAccess(saved);setNotice('已保存工作区选库');reload();
        })}>保存工作区选库</button>{notice&&<span role="status">{notice}</span>}</div>}
      </fieldset> : <p className="muted">{readOnly ? '共享样例中还没有资料库。' : '还没有个人资料库。请先到「个人资料库」创建或导入。'}</p>)
        : !error && <p role="status">正在读取工作区选库…</p>
    ) : <>
      {all.length > 0 ? <section className="source-library-index" aria-label="个人资料库">
        <ul className="source-library-list">
          {all.map(item=>{
            const selected=current?.id===item.id;
            const content=<>
              <span className="source-library-glyph" aria-hidden="true"><Icon name="book" size={23} /></span>
              <span className="source-library-meta"><strong>{item.name}</strong><small>{item.file_count} 份资料</small></span>
              {selected && <Icon name="check" size={16} />}
            </>;
            return <li key={item.id}>
              {readOnly
                ? <div className={'source-library-tile'+(selected?' active':'')}>{content}</div>
                : <button type="button" className={'source-library-tile'+(selected?' active':'')}
                    aria-pressed={selected} onClick={()=>setActive(item.id)}>{content}</button>}
            </li>;
          })}
        </ul>
      </section> : null}
      {!readOnly && current && <SourceFiles key={current.id} library={current} localFolders={localFolders} reload={reload} revision={revision}/>}
      {access && !current && <p className="muted">{readOnly ? '共享样例中还没有资料库。' : '还没有资料库。创建后可以上传单个文件、多份资料或完整文件夹。'}</p>}
      {!access && !error && <p role="status">正在读取个人资料库…</p>}
      <p className="library-sharing"><Icon name="info" size={15} />同一个库可供多个工作区使用。教材更新后，共用它的工作区一起更新。</p>
    </>}
  </section>;
}
