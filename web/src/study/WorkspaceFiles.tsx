import { createContext, useContext, useEffect, useRef, useState, type FormEvent, type ReactElement, type ReactNode } from 'react';
import { ApiError, checkedResponse, message, projectUrl, request, workspaceFileUrl } from '../api/client';
import type { components } from '../api/generated';
import { ChatRecipient } from '../settings/Settings';
import { Icon } from '../ui/Icon';
import { MarkdownBody } from '../ui/MarkdownBody';
import { isMarkdownFile } from './MarkdownFile';
import { useActivityView } from './activitySession';

type Schemas = components['schemas'];
type Entry = Schemas['FileEntry'];
type Page = Schemas['Files'];
type Review = {file:Entry} & ({text:string} | {approval:string});
type Directory = {folder:string; cursors:string[]};
const root: Directory = {folder:'', cursors:[]};

// The header and the full-page file manager live in different parts of the tree.
// Only keep the user's unfinished upload in memory within the current workspace.
function useFileDraft() {
  const [directory, setDirectory] = useState(root);
  const [filter, setFilter] = useState('');
  const [path, setPath] = useState('');
  const [file, setFile] = useState<File>();
  return {directory, setDirectory, filter, setFilter, path, setPath, file, setFile};
}

const FileDraft = createContext<ReturnType<typeof useFileDraft> | null>(null);

export function WorkspaceFileDraft({children}: {children:ReactNode}) {
  const value = useFileDraft();
  return <FileDraft.Provider value={value}>{children}</FileDraft.Provider>;
}

function checkAccess(value: Schemas['FileAccess']) {
  if (typeof value?.enabled !== 'boolean' || typeof value.available !== 'boolean' ||
      !Number.isSafeInteger(value.revision) || value.revision < 0) {
    throw new Error('无法识别文件访问设置。');
  }
}

export function WorkspaceFiles({project, expanded = false, onExpandedChange}: {
  project:string; expanded?:boolean; onExpandedChange?:(value:boolean)=>void;
}): ReactElement {
  const [open, setOpen] = useState(false);
  useEffect(() => { if (expanded) setOpen(false); }, [expanded]);
  if (expanded) {
    return <section className="workspace-files-page" aria-label="工作区文件">
      <header className="workspace-files-page-head">
        <div>
          <h1>工作区文件</h1>
        </div>
        {onExpandedChange && <button type="button" className="quiet"
          onClick={() => onExpandedChange(false)}><Icon name="back" size={16} /><span>返回对话</span></button>}
      </header>
      <FileManager key={project} project={project} expanded />
    </section>;
  }
  return <details className="workspace-files" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary><Icon name="folder" size={18} /> 工作区文件</summary>
    {open && <FileManager key={project} project={project}
      onExpand={onExpandedChange ? () => onExpandedChange(true) : undefined} />}
  </details>;
}

const fileScope = '放入这里的文件可由当前工作区的 Agent 按需读取。必要的文件名和片段会交给当前聊天模型。这里的文件与资料库原件和临时附件分开保存。';

function FileManager({project, onExpand, expanded = false}: {project:string; onExpand?:()=>void; expanded?:boolean}) {
  const base = projectUrl(project);
  const endpoint = base + '/workspace-files';
  const view = useActivityView();
  const [page, setPage] = useState<Page>();
  const {directory, setDirectory, filter, setFilter, path, setPath, file, setFile} = useContext(FileDraft)!;
  const [review, setReview] = useState<Review>();
  const activeRow = useRef<HTMLLIElement>(null);
  useEffect(() => {
    if (review) activeRow.current?.scrollIntoView({block: 'nearest'});
  }, [review]);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const chooser = useRef<HTMLInputElement>(null);
  const selected = file?.name;
  useEffect(() => {
    // Both surfaces use the same user-selected File. Restore the native
    // control too, so its accessible value matches the visible upload label.
    const input = chooser.current;
    if (!input || !file || input.files?.length || typeof DataTransfer === 'undefined') return;
    const transfer = new DataTransfer();
    transfer.items.add(file);
    input.files = transfer.files;
  }, [file]);

  useEffect(() => {
    const controller = new AbortController();
    const {signal} = controller;
    const params = new URLSearchParams();
    const cursor = directory.cursors.at(-1);
    if (cursor) params.set('cursor', cursor);
    if (directory.folder) params.set('folder', directory.folder);
    void request<Page>(endpoint + (params.size ? '?' + params : ''), {signal}).then(result => {
      if (signal.aborted) return;
      checkAccess(result);
      setPage(result);
    }).catch(e => {
      if (!signal.aborted) setError('文件访问状态未知。' + message(e));
    });
    return () => controller.abort();
  }, [endpoint, directory]);

  function show(next: Directory) {
    setPage(undefined);
    setReview(undefined);
    setDirectory({...next});
    setFilter(next.folder);
  }

  function navigate(next: Directory) {
    setError('');
    setNotice('');
    show(next);
  }

  async function perform(work: (signal:AbortSignal) => Promise<void>) {
    const signal = view.current;
    if (busy || signal.aborted || !page) return;
    setBusy(true);
    setError('');
    setNotice('');
    setReview(undefined);
    try { await work(signal); }
    catch (error) {
      if (signal.aborted) return;
      setError(message(error));
      if (error instanceof ApiError && [404,409].includes(error.status)) {
        show({folder:directory.folder, cursors:[]});
      }
    } finally { if (!signal.aborted) setBusy(false); }
  }

  function toggle(enabled:boolean) {
    if (!page) return;
    const body: Schemas['AccessChoice'] = {enabled, revision:page.revision};
    void perform(async signal => {
      setPage(undefined);
      try {
        const access = await request<Schemas['FileAccess']>(endpoint + '/access', {
          method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body), signal,
        });
        if (signal.aborted) return;
        checkAccess(access);
        setPage({...page, ...access});
      } catch (error) {
        if (signal.aborted) return;
        // The directory GET also reads access in the same snapshot. Never resend the choice.
        setNotice(error instanceof ApiError && error.status === 409
          ? '文件权限已在别处更改，请核对最新设置。'
          : '未能确认保存结果，请核对重新读取的文件权限。');
        show({folder:directory.folder, cursors:[]});
      }
    });
  }

  function completed(receipt:Schemas['FileReceipt']) {
    if (receipt.status !== 'applied') throw new Error('操作结果待核对，请刷新目录。');
    const deleted = receipt.operation === 'delete';
    setNotice((deleted ? '已删除' : '已上传') + ' · ' + receipt.path + ' · 版本 ' + receipt.version);
    const folder = deleted ? directory.folder : receipt.path.split('/').slice(0,-1).join('/');
    show({folder, cursors:[]});
  }

  function upload(event:FormEvent) {
    event.preventDefault();
    if (!file) return;
    const uploadFile = file;
    void perform(async signal => {
      if (uploadFile.size > 1024 * 1024) throw new Error('请选择不超过 1 MiB 的文本文件。');
      const body = new FormData();
      body.append('file', uploadFile);
      if (path.trim()) body.append('path', path.trim());
      const receipt = await request<Schemas['FileReceipt']>(endpoint, {method:'POST', body, signal});
      if (signal.aborted) return;
      completed(receipt);
      if (chooser.current) chooser.current.value = '';
      setFile(undefined);
      setPath('');
    });
  }

  function open(file:Entry) {
    void perform(async signal => {
      const response = await checkedResponse(workspaceFileUrl(base, file.file_id, file.version), {signal});
      const text = await response.text();
      if (!signal.aborted) setReview({file, text});
    });
  }

  function deletion(file:Entry) {
    void perform(async signal => {
      const preview = await request<Schemas['EffectPreview']>(
        endpoint + '/' + encodeURIComponent(file.file_id) + '/delete-preview', {
          signal, method:'POST', headers:{'Content-Type':'application/json'},
          body:JSON.stringify({version:file.version} satisfies Schemas['FileVersion']),
        });
      if (signal.aborted) return;
      if (preview.area !== 'file' || preview.operation !== 'delete' || preview.target !== file.path ||
          preview.expected_version !== file.file_id + ':' + file.version) {
        throw new Error('文件与预览不一致，请刷新后核对。');
      }
      setReview({file, approval:preview.effect_id});
    });
  }

  function remove() {
    if (!review || !('approval' in review)) return;
    const {file, approval} = review;
    void perform(async signal => {
      const query = new URLSearchParams({version:String(file.version), approval});
      const receipt = await request<Schemas['FileReceipt']>(
        endpoint + '/' + encodeURIComponent(file.file_id) + '?' + query, {method:'DELETE', signal});
      if (!signal.aborted) completed(receipt);
    });
  }

  const uploadForm = <>
    <form onSubmit={upload} className="file-upload">
      <label>本地文件<span className="upload-control">
        <Icon name="upload" size={16} /><span>{selected || '选择文本文件'}</span>
        <input aria-label="选择文本文件" type="file" ref={chooser} accept=".txt,.md,.csv,.json"
          disabled={page?.available === false} onChange={e => {
            const file = e.target.files?.[0];
            setFile(file);
            setPath(file ? (directory.folder ? directory.folder + '/' : '') + file.name : '');
          }} /></span></label>
      <label>保存路径<input value={path} disabled={!selected}
        onChange={e => setPath(e.target.value)} placeholder="例如 课堂/笔记.md" /></label>
      <button type="submit" className="primary" disabled={!selected || !path.trim() || !page?.available}>上传</button>
    </form>
    <small>仅新建，不覆盖同名文件。支持 UTF-8 编码的 TXT、Markdown、CSV、JSON，每份不超过 1 MiB。</small>
  </>;
  const allowSummary = expanded && page?.enabled && page.available && !page.notice && !error;
  return <section className="file-manager" aria-label="管理工作区文件" aria-busy={busy}>
    {onExpand && <div className="workspace-files-expand-row">
      <button type="button" className="quiet workspace-files-expand" disabled={busy} onClick={onExpand}>
        展开文件管理 <Icon name="arrow" size={14} />
      </button>
    </div>}
    {!allowSummary && <p>{fileScope}</p>}
    <ChatRecipient project={project} fileScope={allowSummary ? fileScope : undefined} />
    {notice && <p role="status">{notice}</p>}
    {error && <p className="error" role="alert">{error} {!page && <button type="button" className="quiet"
      disabled={busy} onClick={() => navigate({folder:directory.folder, cursors:[]})}>刷新目录</button>}</p>}
    {!page && !error && <p role="status">正在读取文件目录…</p>}
    {page?.notice && <p role="note">{page.notice}</p>}
    <fieldset className="file-controls" disabled={!page || busy}>
      <legend className={expanded ? "chat-visually-hidden" : undefined}>访问与上传</legend>
      {page && <label className="settings-checkbox"><input type="checkbox" disabled={!page.available && !page.enabled}
        checked={page.enabled} onChange={e => toggle(e.target.checked)} />允许 Agent 使用本区文件</label>}
      {page && !page.enabled && <p>已停用 Agent 文件访问。你仍可手动管理本区文件。</p>}
      {expanded ? <details className="file-add">
        <summary>上传文件</summary>
        {uploadForm}
      </details> : uploadForm}
    </fieldset>
    <form className="file-filter" onSubmit={e => {
      e.preventDefault();
      if (!busy) navigate({folder:filter.trim(), cursors:[]});
    }}>
      <label>筛选目录<input placeholder="留空查看全部文件" value={filter} disabled={busy}
        onChange={e => setFilter(e.target.value)} /></label>
      <button className="quiet" disabled={busy}>查看目录</button>
    </form>
    {page && <>
      <div className="file-location">
        <strong>{directory.folder || '全部文件'}</strong>
        <button type="button" className="quiet" disabled={busy} onClick={() => navigate(directory)}>刷新目录</button>
      </div>
      {!page.files.length && <p className="muted">此目录下还没有文件。</p>}
      <ul className="workspace-list">
        {page.files.map(file => {
          const focused = review?.file.file_id === file.file_id && review.file.version === file.version;
          const href = workspaceFileUrl(base, file.file_id, file.version);
          return <li ref={focused ? activeRow : undefined} key={file.file_id}>
            <div className="file-line">
              <strong><Icon name="file" size={17} /> {file.path}</strong><small>版本 {file.version}</small>
              <div className="actions">
                <button type="button" className="quiet" disabled={busy || !page.available}
                  onClick={() => open(file)}>打开</button>
                {page.available && <a href={href + '?download=true'} download>下载</a>}
                <button type="button" className="quiet danger" disabled={busy || !page.available}
                  onClick={() => deletion(file)}>删除</button>
              </div>
            </div>
            {focused && ('text' in review ? <div className="file-preview">
              {isMarkdownFile(file.path)
                ? <MarkdownBody className="file-article" text={review.text} />
                : <pre className="verbatim" tabIndex={0}>{review.text}</pre>}
              <button type="button" className="quiet" onClick={() => setReview(undefined)}>关闭预览</button>
            </div> : <div className="remove-preview" role="group" aria-label="核对删除目标">
              <p>确认删除「{file.path}」版本 {file.version}？删除后，原文件链接将失效。</p>
              <div className="actions">
                <button type="button" className="quiet" onClick={() => setReview(undefined)}>取消</button>
                <button type="button" className="quiet danger" disabled={busy}
                  onClick={e => { if (e.detail < 2) remove(); }}>确认删除</button>
              </div>
            </div>)}
          </li>;
        })}
      </ul>
      {(directory.cursors.length > 0 || page.next_cursor) && <nav aria-label="文件分页" className="actions">
        <button className="quiet" disabled={busy || !directory.cursors.length} onClick={() =>
          navigate({...directory, cursors:directory.cursors.slice(0,-1)})}>上一页</button>
        <span>第 {directory.cursors.length + 1} 页</span>
        <button className="quiet" disabled={busy || !page.next_cursor} onClick={() => page.next_cursor &&
          navigate({...directory, cursors:[...directory.cursors, page.next_cursor]})}>下一页</button>
      </nav>}
    </>}
  </section>;
}
