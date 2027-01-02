import { useCallback, useEffect, useState } from 'react';
import { ApiError, checkedResponse, message, post, request } from '../api/client';
import { librariesUrl, type Library, type LibraryList } from './libraries';
import { SourceFiles } from './SourceFiles';
import { SectionTabs } from '../shell/SectionTabs';
import { sectionLink } from '../learning/navigation';
import { Icon } from '../ui/Icon';
import './source-library.css';

type Access = LibraryList & {home: boolean; library_ids: string[]; tag: string | null};
type Personal = Library & {file_count:number};
const change = (values:string[], id:string) => values.includes(id) ? values.filter(k=>k!==id) : [...values,id];

async function workspaceAccess(url: string, options: RequestInit): Promise<Access> {
  const response = await checkedResponse(url, {...options, cache:'no-store'});
  return {...await response.json(), tag:response.headers.get('ETag')};
}

function selectionProblem(access: Access, books: Personal[]) {
  if (!access.tag) return '无法确认选库版本，请重新读取后再保存。';
  const visible = new Set(books.map(book => book.id));
  if (access.library_ids.some(id => !visible.has(id))) {
    return '资料库列表已变更，请重新读取后核对全部选择。';
  }
  return '';
}

export function LibraryPage({project,localFolders=false,tab=null,readOnly=false}: {
  project:string;localFolders?:boolean;tab?:string|null;readOnly?:boolean;
}) {
  const [all,setAll] = useState<Personal[]>([]);
  // Only an empty form awaits a read. A failed save stays closed until reload.
  const [access,setAccess] = useState<Access | null>();
  const [active,setActive] = useState('');
  const [name,setName] = useState('');
  const [busy,setBusy] = useState(false);
  const [notice,setNotice] = useState('');
  const [error,setError] = useState('');
  const [revision,refresh] = useState(0);
  const endpoint = librariesUrl(project);
  const reload = useCallback(()=>{
    setAccess(undefined);
    setError('');
    setNotice('');
    refresh(n=>n+1);
  },[]);
  useEffect(()=>{
    const controller=new AbortController();
    const options={signal:controller.signal};
    Promise.all([request<Personal[]>('/api/source-libraries',options),workspaceAccess(endpoint,options)])
      .then(([items,current])=>{
        if(controller.signal.aborted) return;
        setAll(items);
        // A file upload can trigger this read before a pending save commits.
        setAccess(form => form === undefined ? current : form);
      }).catch(e=>{if(!controller.signal.aborted)setError(previous => previous || message(e));});
    return ()=>controller.abort();
  },[endpoint,revision]);
  const current=all.find(item=>item.id===active)??all[0];
  const allow = tab === 'allow';
  const problem = error || (allow && !readOnly && access ? selectionProblem(access, all) : '');
  const here = window.location.hash;
  const personalHref = sectionLink(here, '');
  const allowHref = sectionLink(here, 'allow');

  function edit(next: Access) {
    setNotice('');
    setAccess(next);
  }

  async function saveAccess({tag, library_ids, default_library_ids}: Access) {
    if (!tag || problem) return;
    try {
      const saved = await workspaceAccess(endpoint, {
        method:'PUT', headers:{'Content-Type':'application/json', 'If-Match':tag},
        body:JSON.stringify({library_ids, default_library_ids}),
      });
      setAccess(saved);
      if (saved.tag) setNotice('已保存工作区选库');
    } catch (err) {
      // A fresh version must always come with a fresh form.
      setAccess(null);
      if (err instanceof ApiError && err.status === 412) {
        throw new Error('工作区选库已变更，本次未保存。请重新读取并选择。');
      }
      if (err instanceof ApiError && err.status < 500) throw err;
      throw new Error('无法确认是否已保存，请重新读取并核对选库。');
    }
  }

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
    {problem && <p role="alert" className="error">{problem} <button onClick={reload}>{allow ? '读取最新范围' : '重试'}</button></p>}
    {readOnly && <p role="note" className="source-readonly">共享样例 · 只读。这里只展示资料库范围和已有资料，不能创建、上传、改选库或删除。</p>}
    {allow ? (
      access ? (all.length > 0 ? <fieldset className="card source-access" disabled={busy || readOnly || !!problem}>
        <legend>为当前工作区选择资料库</legend>
        <p className="small muted">{access.home?'默认工作区可以选择全部个人库。':'取消可用并保存后，本工作区将无法使用该库，其他工作区不受影响。'} 设为默认后，沿用默认的会话可按需发送文件名、相关片段和单页图像给已配置的模型。</p>
        {all.map(item=>{
          const allowed=access.library_ids.includes(item.id);
          return <div className="source-option" key={item.id}>
            <span className="source-library-glyph"><Icon name="book" size={22} /></span>
            <span className="source-library-meta"><strong>{item.name}</strong><small>{item.file_count} 份资料</small></span>
            <label><input type="checkbox" checked={allowed} disabled={access.home} aria-label={item.name+' 可用'}
              onChange={()=>edit({...access,library_ids:change(access.library_ids,item.id),
                default_library_ids:access.default_library_ids.filter(k=>k!==item.id)})}/>可用</label>
            <label><input type="checkbox" disabled={!allowed} checked={access.default_library_ids.includes(item.id)}
              aria-label={item.name+' 默认'} onChange={()=>edit({...access,default_library_ids:change(access.default_library_ids,item.id)})}/>默认</label>
          </div>;
        })}
        {!readOnly && <div className="actions">
          <button className="primary" onClick={()=>void apply(()=>saveAccess(access))}>保存工作区选库</button>
          {notice&&<span role="status">{notice}</span>}
        </div>}
      </fieldset> : !problem && <p className="muted">{readOnly ? '共享样例中还没有资料库。' : '还没有个人资料库。请先到「个人资料库」创建或导入。'}</p>)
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
