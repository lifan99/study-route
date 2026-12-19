import {useEffect, useRef, useState} from 'react';
import {message, post, request} from '../api/client';
import type {Library} from './libraries';
import {Icon} from '../ui/Icon';
import {SourceLink} from './SourceLink';

type DocumentRow = {id:string;name:string;relative_directory:string;version:string;pages:number;format:string;full_text_available:number};
type Impact = {file_count:number;workspaces:{title:string}[];revision:string};
type Binding = {id:string;path:string};
type Result = {path:string;status:'skipped'|'created'|'replaced'|'failed';detail?:string};
const states={skipped:'内容相同，已跳过',created:'已新增',replaced:'已替换',failed:'未导入'};
const labels=(info:Impact)=>info.workspaces.map(w=>w.title).join('、')||'无';
const directoryPicker={webkitdirectory:''};

function FileName({name, href}:{name:string; href:string}) {
  const [expanded, setExpanded] = useState(false);
  const chars = Array.from(name);
  const long = chars.length > 42;
  const short = chars.slice(0, 24).join('') + '…' + chars.slice(-12).join('');
  return <>
    <SourceLink href={href} title={name}>{long && !expanded
      ? <><span aria-hidden="true">{short}</span><span className="chat-visually-hidden">{name}</span></> : name}
    </SourceLink>
    {long && <button type="button" className="inline-button name-toggle" aria-expanded={expanded}
      onClick={()=>setExpanded(!expanded)}>{expanded ? '收起名称' : '完整名称'}</button>}
  </>;
}

export function SourceFiles({library,localFolders,reload,revision}:{
  library:Library;localFolders:boolean;reload:()=>void;revision:number;
}){
  const root='/api/source-libraries/'+encodeURIComponent(library.id);
  const [files,setFiles]=useState<DocumentRow[]>([]);
  const [impact,setImpact]=useState<Impact>();
  const [folders,setFolders]=useState<Binding[]>([]);
  const [folder,setFolder]=useState('');
  const [notice,setNotice]=useState('');
  const [error,setError]=useState('');
  const [results,setResults]=useState<Result[]>([]);
  const [busy,setBusy]=useState(false);
  const [pending,setPending]=useState<{info:Impact;file?:DocumentRow}>();
  const removing=useRef(false);
  const confirmation=useRef<HTMLDivElement>(null);
  useEffect(()=>{
    if(pending) confirmation.current?.scrollIntoView({block:'nearest'});
  },[pending]);
  useEffect(()=>{
    const controller=new AbortController();
    const options={signal:controller.signal};
    Promise.all([request<DocumentRow[]>(root+'/files',options),request<Impact>(root+'/impact',options),
      localFolders?request<Binding[]>(root+'/folders',options):Promise.resolve([])])
      .then(([docs,info,bindings])=>{
        if(controller.signal.aborted) return;
        setFiles(docs);setImpact(info);setFolders(bindings);
      }).catch(e=>{if(!controller.signal.aborted)setError(message(e));});
    return ()=>controller.abort();
  },[root,localFolders,revision]);

  async function run(action:()=>Promise<void>){
    setBusy(true);setError('');setNotice('');setResults([]);
    try {await action();}catch(e){setError(message(e));}finally{setBusy(false);}
  }
  function upload(input:HTMLInputElement){
    const batch=Array.from(input.files??[]);input.value='';
    if (!batch.length) return;
    const data=new FormData();
    for(const file of batch){
      data.append('files',file);
      data.append('paths',file.webkitRelativePath||file.name);
    }
    void run(async()=>{
      setResults(await request<Result[]>(root+'/files',{method:'POST',body:data}));
      reload();
    });
  }
  function confirm(file?:DocumentRow){
    void run(async()=>{
      const info=await request<Impact>(root+'/impact'+(file?'?mid='+encodeURIComponent(file.id):''));
      setPending({info,file});
    });
  }
  useEffect(()=>{ setPending(undefined); },[revision]);
  async function remove(){
    if(!pending||removing.current)return;
    removing.current=true;
    const target=pending;
    const path=target.file?root+'/files/'+encodeURIComponent(target.file.id):root;
    setPending(undefined);
    try {
      const res=await request<{status:string}>(path,{method:'DELETE',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({confirmed:target.info.revision})});
      setNotice(res.status==='deleted'?'已永久删除':'已停止访问，磁盘清理将在重启时重试。');
      if(res.status==='cleanup_pending')window.alert('已停止访问，磁盘清理将在重启时重试。');
      reload();
    } finally { removing.current=false; }
  }
  return <section className="source-files">
    <h2>{library.name}</h2>
    {impact&&<p className="muted small">共用工作区 · {labels(impact)}</p>}
    <p className="small muted">同目录下同名文件的内容有变化时自动替换，共用此库的工作区都会更新。若导入失败，原版本继续可用。</p>
    <fieldset disabled={busy||!impact||!!pending} className="source-controls">
      <div className="actions">
        <label className="upload-control"><Icon name="upload" size={16}/>上传文件<input type="file" aria-label="上传文件" multiple onChange={e=>upload(e.currentTarget)}/></label>
        <label className="upload-control"><Icon name="folder" size={16}/>上传文件夹<input type="file" aria-label="上传文件夹" {...directoryPicker} multiple onChange={e=>upload(e.currentTarget)}/></label>
        <button onClick={()=>void run(async()=>{await post(root+'/rebuild',{});setNotice('已重建本库索引');})}>重建索引</button>
      </div>
      {localFolders&&<details><summary>关联本机文件夹</summary>
        <p className="small">手动同步会读取新增和修改的文件。原目录中的文件移走后，库内副本仍保留。</p>
        <label>已获准的目录路径<input value={folder} onChange={e=>setFolder(e.target.value)}/></label>
        <button disabled={!folder.trim()} onClick={()=>void run(async()=>{
          await post(root+'/folders',{path:folder.trim()});setFolder('');reload();
        })}>关联目录</button>
        {folders.map(dir=><div key={dir.id} className="actions">
          <span>{dir.path}</span>
          <button onClick={()=>void run(async()=>{
            setResults(await post<Result[]>(root+'/folders/'+dir.id+'/sync',{}));reload();
          })}>手动同步</button>
          <button onClick={()=>void run(async()=>{
            await request(root+'/folders/'+dir.id,{method:'DELETE'});reload();
          })}>解除关联</button>
        </div>)}
      </details>}
      {files.map(file=>{
        const name=[file.relative_directory,file.name].filter(Boolean).join('/');
        const edition=root+'/files/'+file.id+'/versions/'+file.version;
        return <div key={file.id} className="source-row">
          <span className="source-file-icon"><Icon name="file" size={19}/></span>
          <div><FileName href={edition+'/units/1/view'} name={name} />
            <small>{file.pages} 页 · 版本 {file.version.slice(0,8)}</small></div>
          <span className="source-file-status">{file.full_text_available?'可检索':'仅可按页查看'}</span>
          <button className="quiet" onClick={()=>confirm(file)}>删除文件</button>
        </div>;
      })}
      {!files.length&&impact&&<p className="muted">库里还没有文件。</p>}
      <button className="quiet source-danger" onClick={()=>confirm()}>删除资料库</button>
    </fieldset>
    {pending&&<div ref={confirmation} className="source-confirm" role="alertdialog" aria-label="确认删除">
      <strong>永久删除「{pending.file?[pending.file.relative_directory,pending.file.name].filter(Boolean).join('/'):library.name}」？</strong>
      <p>涉及 {pending.info.file_count} 份文件。受影响的工作区有{labels(pending.info)}。</p>
      <p>所有受管版本和索引都会删除，没有回收站。外部原件和其他库的副本会保留。再次同步可能重新导入。</p>
      <div className="actions"><button onClick={()=>setPending(undefined)}>取消</button>
        <button className="quiet source-danger" onClick={()=>void run(remove)}>确认永久删除</button></div>
    </div>}
    {busy&&<p role="status">正在处理…</p>}
    {notice&&<p role="status">{notice}</p>}
    {error&&<p role="alert" className="error">{error} <button onClick={reload}>刷新</button></p>}
    {!!results.length&&<ul role="status">{results.map((r,i)=><li key={i}>{r.path} · {states[r.status]} {r.detail}</li>)}</ul>}
  </section>;
}
